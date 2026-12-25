#!/usr/bin/env bash
set -euo pipefail

# Minimal bootstrap for initializing a new Podman Quadlets repository.
# Downloads and verifies quadlets-manager into ./manager/, then hands off to `quadlets init`.
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/Shivelight/quadlets-manager/master/init.sh | bash
#   curl -fsSL https://raw.githubusercontent.com/Shivelight/quadlets-manager/v0.2.0/init.sh | bash

MANAGER_REPO_SLUG="Shivelight/quadlets-manager"
RELEASES_BASE_URL="https://github.com/${MANAGER_REPO_SLUG}/releases/download"
MANAGER_VERSION="0.5.1"
REPO_DIR="$PWD"

SCRIPT_SOURCE="${BASH_SOURCE[0]:-}"
PIPED_EXEC=0
if [[ -z "$SCRIPT_SOURCE" || ! -e "$SCRIPT_SOURCE" ]]; then
    PIPED_EXEC=1
fi

usage() {
    cat <<'EOF'
Usage: init.sh [--help]

Downloads and verifies quadlets-manager into ./manager/, then runs
`./manager/bin/quadlets init`. To install a specific release, fetch init.sh
from that tag:
  curl -fsSL https://raw.githubusercontent.com/Shivelight/quadlets-manager/<tag>/init.sh | bash
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --help|-h) usage; exit 0 ;;
        *) echo "ERROR: unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
done

fetch_url() {
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL --max-time 120 "$1" 2>/dev/null
    elif command -v wget >/dev/null 2>&1; then
        wget -qO- --timeout=120 "$1" 2>/dev/null
    else
        echo "ERROR: need curl or wget to download $1." >&2
        return 1
    fi
}

if [[ ! -x "$REPO_DIR/manager/bin/quadlets" ]]; then
    tag="v${MANAGER_VERSION#v}"
    tarball="quadlets-manager-${tag}.tar.gz"
    base="${RELEASES_BASE_URL%/}/${tag}"
    tmp="$(mktemp -d)"
    trap 'rm -rf "$tmp"' EXIT

    echo "==> Downloading ${tarball} and SHA256SUMS..."
    fetch_url "${base}/${tarball}" > "${tmp}/${tarball}"
    fetch_url "${base}/SHA256SUMS" > "${tmp}/SHA256SUMS"
    if ! ( cd "$tmp" && grep " ${tarball}\$" SHA256SUMS | sha256sum -c --status - ); then
        echo "ERROR: checksum verification failed for ${tarball}" >&2
        exit 1
    fi
    echo "    Checksum verified."

    mkdir -p "$REPO_DIR/manager"
    tar -xzf "${tmp}/${tarball}" -C "$REPO_DIR/manager"
    rm -rf "$tmp"
    trap - EXIT
    echo "==> Installed quadlets-manager ${tag} into manager/"
else
    echo "==> manager/ already present."
fi

if [[ "$PIPED_EXEC" == "1" && -r /dev/tty ]]; then
    exec "$REPO_DIR/manager/bin/quadlets" init </dev/tty
else
    exec "$REPO_DIR/manager/bin/quadlets" init
fi
