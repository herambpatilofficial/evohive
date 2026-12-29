#!/usr/bin/env bash
# Wrapper around `evohive down`.
set -euo pipefail
cd "$(dirname "$0")/../.."
exec evohive down "$@"
