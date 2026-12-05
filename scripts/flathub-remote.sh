#!/bin/sh
# CI only: add the Flathub remote for the current user without fetching flathub.flatpakrepo.
#
#   sh scripts/flathub-remote.sh
#
# The .flatpakrepo descriptor is one small file that only carries the repo URL and the signing
# key, and when its URL breaks (on 2026-12-04 it answered with a 301 to itself, so every slicer
# leg died in setup) nothing else on Flathub is at fault. The remote is added from the same two
# facts kept here instead: the repo URL and Flathub's public signing key, vendored as
# scripts/flathub.gpg and checked against its pinned fingerprint before it is trusted. Installs
# stay pinned by ostree commit in the callers, and flatpak still verifies every commit against
# the key. The key expires 2027-06-14; refresh scripts/flathub.gpg from
# https://dl.flathub.org/repo/flathub.gpg when Flathub extends or rotates it and update the pin.
set -eu

FLATHUB_URL="https://dl.flathub.org/repo/"
FLATHUB_KEY_FINGERPRINT="6E5C05D979C76DAF93C081354184DD4D907A7CAE"
key="$(dirname "$0")/flathub.gpg"

fingerprint="$(gpg --show-keys --with-colons "$key" | awk -F: '/^fpr:/ {print $10; exit}')"
if [ "$fingerprint" != "$FLATHUB_KEY_FINGERPRINT" ]; then
  echo "scripts/flathub.gpg has fingerprint '$fingerprint', expected $FLATHUB_KEY_FINGERPRINT" >&2
  exit 1
fi

flatpak remote-add --user --if-not-exists --gpg-import="$key" flathub "$FLATHUB_URL"
flatpak remote-list --user --show-details | grep -E '^flathub[[:space:]]'
