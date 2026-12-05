#!/bin/sh
# CI only: run one Flathub pull (flatpak install or update) with a bounded retry.
#
#   sh scripts/flathub-retry.sh flatpak update --user -y ...
#
# Flathub's CDN answers the odd pull with a 5xx (HTTP 502 on 2026-12-04, #1993), and one
# transient error used to fail a whole real-slicer leg in setup. The command is retried up to
# FLATHUB_ATTEMPTS times (default 4) with a growing pause. What gets installed is unchanged:
# the callers still pin the ostree commit and prove the deployed commit afterwards, so a retry
# can only repeat the same pinned pull, never accept a different one.
set -eu
attempts="${FLATHUB_ATTEMPTS:-4}"
n=1
while :; do
  if "$@"; then
    exit 0
  fi
  if [ "$n" -ge "$attempts" ]; then
    echo "flathub-retry: giving up after $n attempts: $*" >&2
    exit 1
  fi
  pause=$((n * 20))
  echo "flathub-retry: attempt $n of $attempts failed; retrying in ${pause}s" >&2
  sleep "$pause"
  n=$((n + 1))
done
