"""Launch one of the three stock clients against the supplied experiment endpoint."""

import argparse
import os
from pathlib import Path

import flagship_stock
from flagship_stock import LAB_KEY, config_dsh, config_opencode, config_pi

# The two hosted routes advertise a 1M context window to the client.
flagship_stock.CONTEXT = 1_000_000


def main():
    clients = {"pi": config_pi, "opencode": config_opencode, "dsh": config_dsh}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("agent", choices=clients)
    parser.add_argument("endpoint")
    parser.add_argument("model")
    parser.add_argument("prompt")
    args = parser.parse_args()

    os.chdir(os.environ.get("BI_WORKDIR", "/job"))
    state = Path("/job/state")
    state.mkdir()
    env = os.environ.copy()
    for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
        env[key] = str(state / key.lower())
    env.setdefault("BI_MODEL_KEY", LAB_KEY)
    env["NO_PROXY"] = ",".join(filter(None, (env.get("NO_PROXY"), "inference,superset-mcp,127.0.0.1,localhost")))
    command = clients[args.agent](state, env, args.endpoint, args.model, args.prompt)
    os.execvpe(command[0], command, env)


if __name__ == "__main__":
    main()
