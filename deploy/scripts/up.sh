#!/usr/bin/env bash
# Wrapper around `evohive up` (kept for users who prefer shell scripts).
set -euo pipefail
cd "$(dirname "$0")/../.."
exec evohive up "$@"
