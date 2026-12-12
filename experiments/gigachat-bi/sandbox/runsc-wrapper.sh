#!/bin/sh
# Podman has already entered the user's namespace. The parent systemd service
# enforces the common memory and CPU limit for its one active agent.
set -eu
exec "$(dirname "$(realpath "$0")")/.work/bin/runsc" --platform=systrap --ignore-cgroups=true "$@"
