#!/usr/bin/env bash
set -euo pipefail

host=ubuntu@203.0.113.10
key="${SWING_SSH_KEY:-$HOME/.ssh/swing-host-key-us-west-2.pem}"
socket="${TMPDIR:-/tmp}/swing-notes-ssh-${UID}.sock"

case "${1:-start}" in
  start)
    if ssh -S "$socket" -O check "$host" 2>/dev/null; then
      echo 'Preview connection is already running: http://127.0.0.1:5175'
      exit 0
    fi
    ssh -i "$key" -M -S "$socket" -fNT \
      -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=10 \
      -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
      -L 127.0.0.1:5175:127.0.0.1:8081 "$host"
    echo 'Lightsail UI: http://127.0.0.1:5175'
    ;;
  status) ssh -S "$socket" -O check "$host" ;;
  stop) ssh -S "$socket" -O exit "$host" ;;
  *) echo 'Usage: bash deploy/ui/ssh-preview.sh [start|status|stop]' >&2; exit 2 ;;
esac
