"""Adapt 1.2.1's static image-file copy to Podman + gVisor namespaces.

Podman's Docker-API archive endpoint cannot see /execd through a running
gVisor sentry. All copied files already exist in the image. Podman can export
them from a created, stopped container. The target sandbox starts normally.
"""
from importlib.metadata import version
from pathlib import Path
import inspect

from opensandbox_server.services.docker import runtime

if version("opensandbox-server") != "1.2.1":
    raise RuntimeError("Review execd extraction for this OpenSandbox server version")
path = Path(inspect.getfile(runtime))
original = path.read_text()
needle = '''                with self._docker_operation("execd cache start container", "execd-cache"):
                    container.start()
                    container.reload()'''
replacement = '''                with self._docker_operation("execd cache inspect image container", "execd-cache"):
                    container.reload()'''
if replacement not in original:
    if original.count(needle) != 1:
        raise RuntimeError("Packaged OpenSandbox execd extraction has changed")
    path.write_text(original.replace(needle, replacement))
