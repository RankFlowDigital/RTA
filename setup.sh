#!/usr/bin/env bash
# Kept for convenience: runs the install/verify part of run.sh and exits.
exec "$(dirname "$0")/run.sh" setup
