#!/bin/sh
# Invoked ONLY inside the Docker build stage. No host installation.
# go2rtc is never built from source: the pinned official upstream release
# binary for the target architecture is downloaded and verified by SHA256
# before installation, following the docker/orca-prebuilt.sh precedent.
# Upstream publishes linux/amd64 and linux/arm64 builds (among others), so it
# fits the #192 multi-arch matrix; any other architecture fails closed.
#   go2rtc-prebuilt.sh amd64|arm64
set -eu
arch=${1:-}
case "$arch" in
    amd64|arm64) ;;
    *) echo "go2rtc prebuilt supports amd64 and arm64 only (got '${arch}')" >&2; exit 2 ;;
esac
version=1.10.0
revision=e220416
sha256_amd64=4446615151954aa0dd107f69f93cbc643058d891c685c02ac93c385c67c5b922
sha256_arm64=60cf1bd3fa7fe6fbcbcba94fc61fc628a7576b14e4b485609b68160c86900b58
asset_amd64=go2rtc_linux_amd64
asset_arm64=go2rtc_linux_arm64
case "$arch" in
    amd64) sha256=$sha256_amd64; asset=$asset_amd64 ;;
    arm64) sha256=$sha256_arm64; asset=$asset_arm64 ;;
esac
mkdir -p /work/go2rtc-prebuilt /out/usr/local/bin
cd /work/go2rtc-prebuilt
curl --fail --location --retry 3 --output "$asset" \
  "https://github.com/AlexxIT/go2rtc/releases/download/v${version}/${asset}"
printf '%s  %s\n' "$sha256" "$asset" | sha256sum --check --strict -
install -m 0755 "$asset" /out/usr/local/bin/go2rtc
chmod -R a+rX /out/usr/local/bin/go2rtc
printf '%s\n' "$revision" > /out/go2rtc-source-revision
printf 'source=prebuilt\nversion=%s\nrevision=%s\narch=%s\nsha256=%s\n' \
  "$version" "$revision" "$arch" "$sha256" > /out/go2rtc-build-info
rm -f "$asset"
