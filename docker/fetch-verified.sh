#!/bin/sh
# Invoked ONLY inside Docker build stages: download one pinned file and check
# its SHA256, trying again when the server answers with an error, the transfer
# breaks off or the bytes are not the pinned ones. The file appears at OUTPUT
# only after its checksum matched; every other outcome fails the build.
#   fetch-verified.sh URL SHA256 OUTPUT
# A Dockerfile `ADD --checksum` cannot do this: it has no retry setting, and
# the BuildKit in Docker 28 hashes the body of an HTTP error, so a passing 503
# fails the build as a "digest mismatch".
set -eu
if [ "$#" -ne 3 ]; then
    echo 'usage: fetch-verified.sh URL SHA256 OUTPUT' >&2
    exit 2
fi
url=$1
sha256=$2
output=$3
case "$sha256" in
    *[!0-9a-f]*) valid=false ;;
    *) valid=true ;;
esac
if [ "$valid" != true ] || [ "${#sha256}" -ne 64 ]; then
    echo "fetch-verified: not a SHA256 digest: '$sha256'" >&2
    exit 2
fi
attempts=6
# Seconds before the second attempt; doubled after each one, 60 at most.
# The tests shorten the wait and allow plain http to a local server.
delay=${FETCH_VERIFIED_DELAY:-5}
proto=${FETCH_VERIFIED_PROTO:-https}
part="$output.part"
trap 'rm -f "$part"' EXIT
attempt=1
while :; do
    rm -f "$part"
    status=0
    code=$(curl --proto "=$proto" --tlsv1.2 --fail --location --silent --show-error \
        --connect-timeout 30 --speed-limit 1024 --speed-time 60 \
        --write-out '%{http_code}' --output "$part" "$url") || status=$?
    if [ "$status" -ne 0 ]; then
        problem="curl exit $status, HTTP status $code"
    elif printf '%s  %s\n' "$sha256" "$part" | sha256sum --check --strict --status -; then
        mv "$part" "$output"
        echo "fetch-verified: $url matches its SHA256 (attempt $attempt)"
        exit 0
    else
        problem="wrong SHA256 $(sha256sum "$part" | cut -d ' ' -f 1), HTTP status $code, $(wc -c < "$part") bytes"
    fi
    echo "fetch-verified: attempt $attempt of $attempts for $url failed: $problem" >&2
    [ "$attempt" -lt "$attempts" ] || break
    sleep "$delay"
    attempt=$((attempt + 1))
    delay=$((delay * 2))
    [ "$delay" -le 60 ] || delay=60
done
echo "fetch-verified: giving up on $url, expected SHA256 $sha256." \
    "If every attempt got the same wrong SHA256, the file changed at its source: review it before changing the pin." >&2
exit 1
