"""Create clean gVisor trials and execute commands through OpenSandbox execd."""
import argparse
import asyncio
from datetime import timedelta
import time
import json
import fcntl
import ipaddress
import os
from pathlib import Path
import shlex
import re
import signal
import stat
import subprocess
import sys
from uuid import UUID

import httpx
from opensandbox import Sandbox
from opensandbox.config import ConnectionConfig
from opensandbox.manager import SandboxManager
from opensandbox.adapters.command_adapter import CommandsAdapter
from opensandbox.adapters.filesystem_adapter import FilesystemAdapter
from opensandbox.models.filesystem import WriteEntry
from opensandbox.models.sandboxes import SandboxEndpoint
from opensandbox.models.execd import RunCommandOpts, ExecutionHandlers


HERE = Path(__file__).resolve().parent
if __package__:
    from .lanes import DEFAULT_NETWORK, PARALLEL_LANES, LANE_DOMAINS
else:
    from lanes import DEFAULT_NETWORK, PARALLEL_LANES, LANE_DOMAINS
NETWORK = os.environ.get("STUDIO_SANDBOX_NETWORK", DEFAULT_NETWORK)
DOMAIN = os.environ.get("STUDIO_SANDBOX_DOMAIN", "127.0.0.1:18765")
KEY_FILE = Path(os.environ.get("STUDIO_SANDBOX_KEY_FILE", str(HERE / ".work/api.key")))
FLAGSHIP = HERE.parents[1] / "gigachat-708b"


def validate_lane():
    if LANE_DOMAINS.get(NETWORK) != DOMAIN:
        raise ValueError("Sandbox lane network and loopback server do not match")


def validate_parallel_networks(env):
    if NETWORK not in PARALLEL_LANES:
        return
    existing = subprocess.check_output(["podman", "network", "ls", "--format", "{{.Name}}"],
                                       env=env, text=True).splitlines()
    names = [name for name in PARALLEL_LANES if name in existing]
    if NETWORK not in names or len(names) < 2:
        raise RuntimeError("Parallel sandbox networks are absent")
    networks = json.loads(subprocess.check_output(["podman", "network", "inspect", *names], env=env, text=True))
    by_name = {network["name"]: network for network in networks}
    for name in names:
        network = by_name[name]
        isolated = (network.get("options") or {}).get("isolate")
        if not network.get("internal") or str(isolated).lower() != "true":
            raise RuntimeError("Parallel sandbox networks must be internal and mutually isolated")
    if len({network["id"] for network in by_name.values()}) != len(names):
        raise RuntimeError("Parallel lanes must use distinct Podman networks")


def process_identity(pid):
    # Field 2 (comm) can contain spaces or parentheses. Fields 3 onwards
    # follow the last closing parenthesis. Use the process start time to
    # distinguish a PID from a later process that reuses it.
    fields = (Path("/proc") / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
    return int(fields[1]), int(fields[19])


def handoff_before_create():
    """Stop only a matching hosted runner ancestor at an idle creation boundary."""
    invocation = os.environ.get("INVOCATION_ID", "")
    if NETWORK in PARALLEL_LANES and len(invocation) == 32 and all(c in "0123456789abcdef" for c in invocation):
        drain = FLAGSHIP / ".work" / ("drain-" + invocation)
        if drain.is_file():
            raise RuntimeError("Scheduled service handoff before sandbox creation")
    if NETWORK != DEFAULT_NETWORK:
        return
    marker = FLAGSHIP / ".work/parallel-handoff.json"
    if not marker.exists():
        return
    info = marker.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError("Untrusted hosted handoff marker")
    request = json.loads(marker.read_text())
    pid, start = request["pid"], request["start_time_ticks"]
    if type(pid) is not int or pid <= 1 or type(start) is not int:
        raise ValueError("Invalid hosted handoff identity")
    ancestor = os.getppid()
    while ancestor > 1 and ancestor != pid:
        ancestor, _ = process_identity(ancestor)
    if ancestor != pid:
        return
    fd = os.pidfd_open(pid)
    try:
        _, current_start = process_identity(pid)
        if start != current_start:
            raise ValueError("Hosted handoff PID was reused")
        args = (Path("/proc") / str(pid) / "cmdline").read_bytes().split(b"\0")
        cwd = (Path("/proc") / str(pid) / "cwd").resolve()
        runner = (FLAGSHIP / "run_series.py").resolve()
        if not any((cwd / os.fsdecode(arg)).resolve() == runner for arg in args if arg.endswith(b".py")):
            raise ValueError("Hosted handoff does not target run_series.py")
        destination = marker.with_name("parallel-handoff-receipt.json")
        temporary = destination.with_suffix(".partial")
        temporary.write_text(json.dumps({"pid": pid, "start_time_ticks": start, "network": NETWORK,
                                         "state": "idle_before_create", "time": time.time()}) + "\n")
        temporary.replace(destination)
        # The caller holds create.lock and has established that this network
        # has no active sandbox. No workspace has been created at this point.
        signal.pidfd_send_signal(fd, signal.SIGINT)
    finally:
        os.close(fd)
    raise SystemExit(130)


def private_endpoint(container, network):
    networks = container["NetworkSettings"]["Networks"]
    if container["OCIRuntime"] != "runsc" or set(networks) != {network} or container.get("Mounts"):
        raise RuntimeError("Sandbox must use runsc on the isolated network with no mounts")
    state = container.get("State", {})
    if state.get("Running") is not True:
        status = state.get("Status", "unknown")
        exit_code = state.get("ExitCode")
        raise RuntimeError(f"SANDBOX_NOT_RUNNING: status={status}; exit_code={exit_code}; oom={state.get('OOMKilled')}")
    try:
        address = ipaddress.IPv4Address(networks[network].get("IPAddress") or "")
    except (ValueError, TypeError) as error:
        raise RuntimeError("SANDBOX_ENDPOINT_UNAVAILABLE: running sandbox has no IPv4 address") from error
    if not address.is_private or address.is_loopback or address.is_link_local or address.is_unspecified:
        raise RuntimeError("Sandbox requires its private bridge IPv4 address")
    return f"{address}:44772"


def enter_network(sandbox_id, command, headers, *, operation="_execd", timeout_seconds=900):
    # Published localhost ports on rootless Podman forward through a namespace
    # without a listener when gVisor owns the TCP stack. Use the actual bridge
    # IP from Podman's user-mode network namespace so that execd handles calls.
    validate_lane()
    env = dict(os.environ, CONTAINERS_CONF_OVERRIDE=str(HERE / ".work/podman.conf"))
    container = json.loads(subprocess.check_output(
        ["podman", "inspect", "sandbox-" + str(UUID(sandbox_id))], env=env
    ))[0]
    endpoint = private_endpoint(container, NETWORK)
    return subprocess.run(
        ["podman", "unshare", "--rootless-netns", sys.executable, __file__, operation],
        input=json.dumps([endpoint, headers, command, timeout_seconds]), text=True, env=env
    ).returncode


async def execd():
    endpoint, headers, argv, timeout_seconds = json.load(sys.stdin)
    # Ignore host proxy variables. Only the local sandbox IP is contacted.
    transport = httpx.AsyncHTTPTransport()
    config = ConnectionConfig(transport=transport, request_timeout=timedelta(seconds=timeout_seconds + 60))
    commands = CommandsAdapter(config, SandboxEndpoint(endpoint=endpoint, headers=headers))

    async def stdout(message):
        print(message.text, flush=True)

    async def stderr(message):
        print(message.text, file=sys.stderr, flush=True)

    try:
        # OpenSandbox has published the endpoints, but execd may still be
        # starting on the private bridge. Only retry a read-only readiness GET.
        deadline = time.monotonic() + 8
        async with httpx.AsyncClient(trust_env=False, timeout=1) as client:
            while True:
                try:
                    (await client.get("http://" + endpoint + "/ping", headers=headers)).raise_for_status()
                    break
                except httpx.HTTPError:
                    if time.monotonic() >= deadline:
                        raise
                    await asyncio.sleep(0.2)
        result = await commands.run(shlex.join(argv), opts=RunCommandOpts(timeout=timedelta(seconds=timeout_seconds)),
                                    handlers=ExecutionHandlers(on_stdout=stdout, on_stderr=stderr,
                                                              skip_accumulation=True))
        if result.error:
            print(result.error.value, file=sys.stderr)
        return result.exit_code if result.exit_code is not None else int(bool(result.error))
    finally:
        await transport.aclose()


async def upload():
    endpoint, headers, paths, _ = json.load(sys.stdin)
    source, destination = paths
    transport = httpx.AsyncHTTPTransport()
    config = ConnectionConfig(transport=transport, request_timeout=timedelta(minutes=4))
    files = FilesystemAdapter(config, SandboxEndpoint(endpoint=endpoint, headers=headers))
    try:
        with Path(source).open("rb") as stream:
            await files.write_files([WriteEntry(path=destination, data=stream, owner="analyst",
                                                group="analyst", mode=644)])
        return 0
    finally:
        await files._httpx_client.aclose()
        await transport.aclose()


async def main():
    if sys.argv[1:] == ["_execd"]:
        return await execd()
    if sys.argv[1:] == ["_upload"]:
        return await upload()
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    create = actions.add_parser("create")
    create.add_argument("--trial", type=str)
    create.add_argument("--lifetime", type=int, default=1500)
    create.add_argument("--cpu", type=int, choices=(1, 2), default=2)
    create.add_argument("--memory", choices=("3Gi", "4Gi"), default="3Gi")
    create.add_argument("image")
    execute = actions.add_parser("exec")
    execute.add_argument("--timeout-seconds", type=int, default=900)
    execute.add_argument("id", type=lambda s: str(UUID(s)))
    execute.add_argument("command", nargs=argparse.REMAINDER)
    actions.add_parser("delete").add_argument("id", type=lambda s: str(UUID(s)))
    put = actions.add_parser("put")
    put.add_argument("id", type=lambda s: str(UUID(s)))
    put.add_argument("source", type=Path)
    put.add_argument("destination", type=Path)
    args = parser.parse_args()
    if args.action == "create" and not 1 <= args.lifetime <= 3600:
        parser.error("Sandbox lifetime must be between 1 and 3600 seconds")
    if args.action == "create" and args.trial and not re.fullmatch(r"[a-z0-9-]{1,80}", args.trial):
        parser.error("Invalid trial label")
    if args.action == "exec" and not 1 <= args.timeout_seconds <= 3300:
        parser.error("Command timeout must be between 1 and 3300 seconds")
    validate_lane()
    config = ConnectionConfig(domain=DOMAIN, api_key=KEY_FILE.read_text().strip())
    if args.action == "delete":
        manager = await SandboxManager.create(connection_config=config)
        try:
            await manager.kill_sandbox(args.id)
        finally:
            await manager.close()
        return 0
    if args.action == "create":
        # Only one agent may be on each independently isolated MCP/inference
        # segment at once. The Docker execd backend is not authenticated.
        with (HERE / ".work/create.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            env = dict(os.environ, CONTAINERS_CONF_OVERRIDE=str(HERE / ".work/podman.conf"))
            active = subprocess.check_output(
                ["podman", "ps", "--filter", "network=" + NETWORK, "--filter",
                 "name=sandbox-", "--format", "{{.Names}}"], env=env, text=True,
            ).strip()
            if active:
                raise RuntimeError("Finish or delete the current sandbox before creating another: " + active)
            handoff_before_create()
            validate_parallel_networks(env)
            box = await Sandbox.create(
                args.image, entrypoint=["sleep", "infinity"],
                metadata={"experiment": "gigachat-bi", **({"trial": args.trial} if args.trial else {})},
                resource={"cpu": str(args.cpu), "memory": args.memory}, timeout=timedelta(seconds=args.lifetime),
                ready_timeout=timedelta(seconds=45), skip_health_check=True, connection_config=config,
            )
        try:
            endpoint = await box.get_endpoint(44772)
            if enter_network(box.id, ["true"], endpoint.headers):
                raise RuntimeError("OpenSandbox execd failed its command probe")
            print(box.id)
        except BaseException:
            await box.kill()
            raise
        finally:
            await box.close()
        return 0
    if args.action == "put":
        destination = args.destination
        if not destination.is_absolute() or not destination.is_relative_to("/job") or ".." in destination.parts:
            parser.error("Uploads must stay inside the agent workspace /job")
        box = await Sandbox.connect(args.id, connection_config=config, skip_health_check=True)
        try:
            endpoint = await box.get_endpoint(44772)
            return enter_network(box.id, [str(args.source.resolve()), str(destination)], endpoint.headers,
                                 operation="_upload")
        finally:
            await box.close()
    if not args.command:
        parser.error("exec requires a command")
    box = await Sandbox.connect(args.id, connection_config=config, skip_health_check=True)
    try:
        return enter_network(box.id, args.command, (await box.get_endpoint(44772)).headers,
                             timeout_seconds=args.timeout_seconds)
    finally:
        await box.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
