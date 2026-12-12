#!/bin/sh
set -eu
cd "$(dirname "$0")"
umask 077
work="$PWD/.work"
mkdir -p "$work/no-bind-mounts"
test -x "$work/bin/runsc" || { echo 'Run ./prepare.sh first' >&2; exit 1; }
[ -f "$work/api.key" ] || python3 -c 'import secrets;print(secrets.token_hex(32))' >"$work/api.key"
cat >"$work/podman.conf" <<CONFIG
[engine]
runtime = "runsc"
[engine.runtimes]
runsc = ["$PWD/runsc-wrapper.sh"]
CONFIG
cat >"$work/server.toml" <<CONFIG
[server]
host = "127.0.0.1"
port = 18765
api_key = "$(cat "$work/api.key")"
max_sandbox_timeout_seconds = 3600
[runtime]
type = "docker"
execd_image = "docker.io/opensandbox/execd:v1.1.0"
[store]
type = "sqlite"
path = "$work/sandboxes.sqlite"
[storage]
allowed_host_paths = ["$work/no-bind-mounts"]
[docker]
network_mode = "gigachat-agent-net"
publish_host = "127.0.0.1"
host_ip = "127.0.0.1"
no_new_privileges = true
drop_capabilities = ["ALL"]
[secure_runtime]
type = "gvisor"
docker_runtime = "runsc"
[proxy]
resolve_internal = false
CONFIG
sock="$XDG_RUNTIME_DIR/gigachat-agent-podman.sock"
if ! systemctl --user is-active --quiet gigachat-agent-podman.service; then
    systemd-run --user --unit=gigachat-agent-podman --collect --property=MemoryMax=6G --property=CPUQuota=200% --property=TasksMax=768 \
        --setenv="CONTAINERS_CONF_OVERRIDE=$work/podman.conf" /usr/bin/podman --runtime=runsc --cgroup-manager=cgroupfs system service -t 0 "unix://$sock"
fi
i=0
until [ -S "$sock" ]; do i=$((i+1)); [ "$i" -lt 50 ] || exit 1; sleep 0.2; done
if ! systemctl --user is-active --quiet gigachat-agent-opensandbox.service; then
    systemd-run --user --unit=gigachat-agent-opensandbox --collect --setenv="DOCKER_HOST=unix://$sock" \
        "$work/venv/bin/opensandbox-server" --config "$work/server.toml"
fi
i=0
until curl --noproxy '*' -fsS --max-time 1 http://127.0.0.1:18765/health >/dev/null 2>&1; do
    i=$((i+1))
    [ "$i" -lt 60 ] || { echo 'OpenSandbox health check timed out' >&2; exit 1; }
    sleep 0.5
done
