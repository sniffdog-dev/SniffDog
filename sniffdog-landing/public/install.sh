#!/bin/sh
# Install Sniffdog on macOS or Linux:
#
#   curl -fsSL https://sniffdog.dev/install.sh | sh
#
# Downloads the compiled build for this machine from the latest release, checks the release's
# signature and the build's SHA-256, and installs it with uv (https://docs.astral.sh/uv/), which also
# brings Python 3.11 if you don't have it. Run it again to update. Set SNIFFDOG_VERSION=v0.2.0 to pin
# a release. The signature check needs openssl; without it nothing is installed.
set -eu

REPO="sniffdog-dev/SniffDog"
VERSION="${SNIFFDOG_VERSION:-latest}"

# The public key every release's SHA256SUMS is signed with (RSA-3072, SHA-256). It is the only thing
# that makes the checksums trustworthy: they come from the same place as the build.
RELEASE_PUBKEY="-----BEGIN PUBLIC KEY-----
MIIBojANBgkqhkiG9w0BAQEFAAOCAY8AMIIBigKCAYEAwxwQTh2o8UN/lVZo1w0+
5aGAKjxtjAXmEM3QQLHdOYjz1fZGmtTgatyl2p93skZhcil60QToJIKD99clo3QT
Yq0eEaJQCwEMp29OXOe1v3mPfjqJ1E3MEBj5X8jR5+aaGvZNnwQeesedfGozG015
dNk94JJQumZ/5Eat628VGDx97pzqE58hDcddAWCnRx3E6nXrAmoQIkl70bc3tfEV
LtEnafnRd+Y1yvZiv7V8lPYrXVj8rIOH7iVe8apqXInBWrhwfZTjpmJ/zCn/GJ1J
5cIEWw6hxbDe4BTKAm9xWtEqp7lmJ1OrELjr1gD7k/kmYJVLEhW0CB4Astms/Uds
X2hN0levwOE+m29BiSd4WtT83DhVNgvK0MHGO4mUFKuec9CxiWdNOFoy3IbkaK8X
SMXKLdiK7e2LqlAMQGmOy64DaNGnpPSLieqqt5R8HcxUF50+Rqa6gbQlezWlSz/A
Cyj18LEq6nXbpSW2Njb1w/iwW/gFuvHCWb0CE3h+oMwzAgMBAAE=
-----END PUBLIC KEY-----"

say() { printf '%s\n' "$*"; }
fail() { printf 'sniffdog install: %s\n' "$*" >&2; exit 1; }

case "$(uname -s)" in
  Darwin) os="macosx" ;;
  Linux) os="linux" ;;
  *) fail "this installer is for macOS and Linux. On Windows run: irm https://sniffdog.dev/install.ps1 | iex" ;;
esac
case "$(uname -m)" in
  x86_64 | amd64) arch="x86_64" ;;
  arm64 | aarch64) arch=$([ "$os" = "macosx" ] && echo "arm64" || echo "aarch64") ;;
  *) fail "unsupported processor: $(uname -m)" ;;
esac

# What the builds run on, said before anything is downloaded. A system that doesn't tell its version is not held up.
older() { [ "$1" -lt "$2" ] 2>/dev/null; }
if [ "$os" = "macosx" ]; then
  mac=$(sw_vers -productVersion 2>/dev/null || true)
  if older "${mac%%.*}" 13; then fail "Sniffdog needs macOS 13 or newer, and this is macOS $mac. Nothing was installed"; fi
else
  glibc=$(getconf GNU_LIBC_VERSION 2>/dev/null | sed -n 's/^glibc 2\.\([0-9]*\).*/\1/p' || true)
  if older "$glibc" 34; then
    fail "Sniffdog needs glibc 2.34 or newer, and this Linux has 2.$glibc. It runs on Ubuntu 22.04, Debian 12, RHEL 9, Amazon Linux 2023 and newer. Nothing was installed"
  elif [ -z "$glibc" ] && ldd --version 2>&1 | grep -qi musl; then
    fail "Sniffdog doesn't run on Alpine or another Linux with musl. It needs one with glibc 2.34 or newer, such as Debian 12 or Ubuntu 22.04. Nothing was installed"
  fi
fi

command -v curl >/dev/null 2>&1 || fail "curl is required"

RELEASES="${SNIFFDOG_RELEASES_API:-https://api.github.com/repos/$REPO/releases}"  # override: tests only
if [ "$VERSION" = "latest" ]; then
  api="$RELEASES/latest" which="the latest release"
else
  api="$RELEASES/tags/$VERSION" which="release $VERSION"
fi
# GitHub answers its API 60 times an hour for one address, and a whole office shares one. The pages of a release say the same:
# which one is the latest, what belongs to it, and when it was put there.
from_the_pages() {
  site="${SNIFFDOG_RELEASES_SITE:-https://github.com/$REPO/releases}"  # override: tests only
  tag="$VERSION"
  if [ "$tag" = "latest" ]; then
    tag=$(curl -fsSLI -o /dev/null -w '%{url_effective}' "$site/latest") || return 1
    tag="${tag##*/}"
  fi
  case "$tag" in v[0-9]*) ;; *) return 1 ;; esac
  names=$(curl -fsSL "$site/download/$tag/SHA256SUMS") || return 1
  for name in $(printf '%s\n' "$names" | awk '{ print $2 }') SHA256SUMS SHA256SUMS.sig; do
    printf '"browser_download_url": "%s/download/%s/%s"\n' "$site" "$tag" "$name"
  done
  curl -fsSLI "$site/download/$tag/SHA256SUMS" | tr -d '\r' | awk 'tolower($1) == "last-modified:" {
    m = index("JanFebMarAprMayJunJulAugSepOctNovDec", $4)
    printf "\"published_at\": \"%s-%02d-%02dT%sZ\"\n", $5, (m + 2) / 3, $3, $6 }' | tail -n 1
}
release=$(curl -fsSL "$api" 2>/dev/null) || release=$(from_the_pages 2>/dev/null) \
  || fail "couldn't read $which from GitHub. Either there is none, or this machine can't reach github.com"

# The wheel for this OS and processor, and the checksum file, from the release's assets.
wheel_url=$(printf '%s' "$release" | grep -o '"browser_download_url": *"[^"]*"' | sed 's/.*"\(http[^"]*\)"/\1/' \
  | grep -E "/sniffdog-[^/]*-cp311-cp311-${os}_[^/]*${arch}\.whl$" | head -n 1)
sums_url=$(printf '%s' "$release" | grep -o '"browser_download_url": *"[^"]*SHA256SUMS"' \
  | sed 's/.*"\(http[^"]*\)"/\1/' | head -n 1)
sig_url=$(printf '%s' "$release" | grep -o '"browser_download_url": *"[^"]*SHA256SUMS\.sig"' \
  | sed 's/.*"\(http[^"]*\)"/\1/' | head -n 1)
[ -n "$wheel_url" ] || fail "no build for $os $arch in release $VERSION yet"
[ -n "$sums_url" ] || fail "release $VERSION has no SHA256SUMS"
[ -n "$sig_url" ] || fail "release $VERSION has no SHA256SUMS.sig, so it can't be verified; not installing"
command -v openssl >/dev/null 2>&1 || fail "openssl is needed to verify the release signature and wasn't found; install openssl, then run this again"

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
wheel="$tmp/$(basename "$wheel_url")"
say "Downloading $(basename "$wheel_url")"
curl -fsSL -o "$wheel" "$wheel_url" || fail "download failed"
curl -fsSL -o "$tmp/SHA256SUMS" "$sums_url" || fail "checksum download failed"
curl -fsSL -o "$tmp/SHA256SUMS.sig" "$sig_url" || fail "signature download failed"

# A different key is accepted only when the installer is already pointed at a test server.
pubkey="$tmp/release-key.pub.pem"
if [ -n "${SNIFFDOG_RELEASES_API:-}" ] && [ -n "${SNIFFDOG_RELEASE_PUBKEY:-}" ]; then  # override: tests only
  cp "$SNIFFDOG_RELEASE_PUBKEY" "$pubkey" || fail "can't read the test public key"
else
  printf '%s\n' "$RELEASE_PUBKEY" > "$pubkey"
fi
# The checksums are only trusted once they verify against the release key.
openssl dgst -sha256 -verify "$pubkey" -signature "$tmp/SHA256SUMS.sig" "$tmp/SHA256SUMS" >/dev/null 2>&1 \
  || fail "signature check failed for release $VERSION; not installing"
say "Signature OK"

expected=$(grep " $(basename "$wheel")\$" "$tmp/SHA256SUMS" | cut -d' ' -f1)
if command -v sha256sum >/dev/null 2>&1; then
  actual=$(sha256sum "$wheel" | cut -d' ' -f1)
else
  actual=$(shasum -a 256 "$wheel" | cut -d' ' -f1)
fi
[ -n "$expected" ] && [ "$expected" = "$actual" ] || fail "checksum mismatch for $(basename "$wheel"); not installing"
say "Checksum OK"

if ! command -v uv >/dev/null 2>&1; then
  say "Installing uv (Python package manager)"
  curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null || fail "couldn't install uv"
  PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
  command -v uv >/dev/null 2>&1 || fail "uv was installed but isn't on PATH; open a new terminal and run this again"
fi

say "Installing Sniffdog (a minute or two: it brings its own Python packages)"
# The packages as they were on the day of the release, which are the ones it was tested with. Compiled now, so that the first
# start is not the slow one.
published=$(printf '%s' "$release" | grep -o '"published_at": *"[^"]*"' | head -n 1 | sed 's/.*"\([^"]*\)"$/\1/')
put() { uv tool install --quiet --force --python 3.11 --compile-bytecode "$@" "$wheel" >/dev/null; }
if [ -z "$published" ] || ! put --exclude-newer "$published" 2>/dev/null; then
  # a company's package mirror may not know the dates, and its proxy signs with a certificate that only this machine knows
  UV_NATIVE_TLS=true UV_SYSTEM_CERTS=true
  export UV_NATIVE_TLS UV_SYSTEM_CERTS
  put || fail "uv couldn't install the wheel"
fi

bin=$(uv tool dir --bin)
case ":$PATH:" in
  *":$bin:"*) ;;
  *) if uv tool update-shell >/dev/null 2>&1; then
       say "Added $bin to your PATH; open a new terminal to use it."
     else
       say "Put $bin into your PATH to start it by its name: export PATH=\"$bin:\$PATH\""
     fi ;;
esac
# one from pip or pipx that comes first in the PATH would be started instead of this one
first=$(command -v sniffdog 2>/dev/null || true)
if [ -n "$first" ] && [ -x "$first" ] && ! [ "$first" -ef "$bin/sniffdog" ]; then
  say "Careful: another Sniffdog comes first in your PATH, $first. Remove it (pip uninstall sniffdog, or pipx uninstall sniffdog), or that one is started."
fi

installed=$("$bin/sniffdog" --version 2>/dev/null | sed 's/^sniffdog //')
# Sniffdog Team (the paid add-on) is per version: update it too when this machine had it or is logged in to a team
home="${SNIFFDOG_HOME:-$HOME/.sniffdog}"
if [ -d "$home/addons" ] || [ -f "$home/credentials.json" ]; then
  say "Updating Sniffdog Team"
  "$bin/sniffdog" team install || say "Sniffdog Team was not updated: run  sniffdog team install"
fi
# count the install (version, OS and processor only); skipped in CI, or with SNIFFDOG_TELEMETRY=off or DO_NOT_TRACK=1
counted=""
if [ "${SNIFFDOG_TELEMETRY:-on}" != "off" ] && [ -z "${DO_NOT_TRACK:-}" ] && [ -z "${CI:-}${GITHUB_ACTIONS:-}" ]; then
  counted=1
  curl -fsS -m 3 -o /dev/null -X POST -H 'content-type: application/json'     -d "{\"source\":\"installer\",\"version\":\"$installed\",\"os\":\"$os\",\"arch\":\"$arch\",\"events\":[{\"name\":\"installer\"}]}"     https://api.sniffdog.dev/v1/events >/dev/null 2>&1 || true
fi

say ""
say "Sniffdog is installed: sniffdog $installed"
say "Next: run  sniffdog"
say "  The first look at your cluster needs no API key."
say "  sniffdog doctor shows what is connected."
say "In Claude Code:"
say "  /plugin marketplace add sniffdog-dev/sniffdog_plugin"
say "  /plugin install sniffdog@sniffdog"
if command -v pgrep >/dev/null 2>&1 && pgrep -f "sniffdog.* mcp" >/dev/null 2>&1; then
  say "Restart Claude Code, Cursor or any other agent that has Sniffdog open."
fi
[ -z "$counted" ] || say "This install was counted: version, system and processor, nothing else. SNIFFDOG_TELEMETRY=off prevents that."
