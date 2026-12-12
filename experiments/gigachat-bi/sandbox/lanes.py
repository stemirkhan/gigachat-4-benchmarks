"""Loopback OpenSandbox listeners and internal networks for the hosted comparison."""

DEFAULT_NETWORK = "gigachat-agent-net"
# Keep the first two ports compatible with the original paired runs.
LANES = tuple((f"{DEFAULT_NETWORK}-{i}", port) for i, port in enumerate(
    (18767, 18766, 18768, 18769, 18770, 18771), start=1))
# These five isolated lanes have no Superset relay. They let file-only work
# finish while an earlier controller retains its own network during handoff.
HANDOFF_LANES = tuple((f"{DEFAULT_NETWORK}-{i}", 18765 + i) for i in range(7, 12))
PARALLEL_LANES = {name: f"127.0.0.1:{port}" for name, port in (*LANES, *HANDOFF_LANES)}
LANE_DOMAINS = {DEFAULT_NETWORK: "127.0.0.1:18765", **PARALLEL_LANES}
