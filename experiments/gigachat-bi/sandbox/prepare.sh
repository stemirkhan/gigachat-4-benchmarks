#!/bin/sh
# No changes to the machine's system Docker daemon or its runtime configuration.
set -eu
cd "$(dirname "$0")"
umask 077
mkdir -p .work/bin
uv venv --allow-existing --python /usr/bin/python3 .work/venv
uv pip install --python .work/venv/bin/python opensandbox-server==1.2.1 opensandbox==1.2.1
.work/venv/bin/python prepare_execd.py
if ! .work/bin/runsc --version 2>/dev/null | grep -q 'release-20261123.1'; then
    archive=.work/bin/gvisor.tar.zstd
    curl -fL --retry 2 https://storage.googleapis.com/gvisor/releases/release/20261123.1/x86_64/gvisor.tar.zstd -o "$archive"
    echo "e8ed92b5a4287c33b03803cd936a68b094b3206e3f09e5d862d7aba7a9b1404b5511b8da59282d26171fe21e4ed63b5a266182ab03de088b923c467fb56eafdd  $archive" | sha512sum -c -
    tar --zstd -xf "$archive" -C .work/bin
fi
if ! podman network exists gigachat-agent-net; then
    podman network create --internal gigachat-agent-net
fi
podman network inspect --format '{{.Internal}}' gigachat-agent-net | grep -qx true
podman image exists docker.io/opensandbox/execd:v1.1.0 || podman pull docker.io/opensandbox/execd:v1.1.0
