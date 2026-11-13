#!/bin/sh
# Dev helper for hosts without Node: run a command in node:22 with the repo mounted (cwd = stdio/).
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
exec docker run --rm -i -v "$ROOT":/w -w /w/stdio -u "$(id -u):$(id -g)" -e npm_config_cache=/tmp/npmc ${SGW_DOCKER_ENV:-} node:22-bookworm-slim "$@"
