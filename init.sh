#!/usr/bin/env bash
set -euo pipefail

# Interactive bootstrap for initializing a new Podman Quadlets repository.
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/Shivelight/quadlets-manager/master/init.sh | bash
#   curl -fsSL https://raw.githubusercontent.com/Shivelight/quadlets-manager/master/init.sh | bash -s -- --version v0.1.0

MANAGER_REPO_SLUG="Shivelight/quadlets-manager"
RELEASES_BASE_URL="https://github.com/${MANAGER_REPO_SLUG}/releases/download"
MANAGER_VERSION=""
REPO_DIR="$PWD"
BIN_INSTALL_DIR="${QUADLETS_BIN_DIR:-$HOME/.local/bin}"

SCRIPT_SOURCE="${BASH_SOURCE[0]:-}"
PIPED_EXEC=0
if [[ -z "$SCRIPT_SOURCE" || ! -e "$SCRIPT_SOURCE" ]]; then
    PIPED_EXEC=1
fi

usage() {
    cat <<'EOF'
Usage: init.sh [options]

Interactive bootstrap for initializing a new Podman Quadlets repository in the
current directory.

Options:
  --version <vX.Y.Z>   Specific quadlets-manager release version (default: latest)
  --help               Show this help
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --version) MANAGER_VERSION="${2:?--version requires a value}"; shift 2 ;;
        --help|-h) usage; exit 0 ;;
        *) echo "ERROR: unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
done

prompt_read() {
    local __var="$1" __prompt="$2" __default="${3:-}" __val=""
    if [[ -n "$__default" ]]; then
        printf "%s [%s]: " "$__prompt" "$__default" >&2
    else
        printf "%s: " "$__prompt" >&2
    fi
    if [[ "$PIPED_EXEC" == "1" && -r /dev/tty ]]; then
        IFS= read -r __val </dev/tty || true
    else
        IFS= read -r __val || true
    fi
    [[ -z "$__val" ]] && __val="$__default"
    printf -v "$__var" '%s' "$__val"
}

prompt_confirm() {
    local __prompt="$1" __default="${2:-y}" __hint="Y/n" __ans=""
    [[ "$__default" == "n" ]] && __hint="y/N"
    printf "%s [%s]: " "$__prompt" "$__hint" >&2
    if [[ "$PIPED_EXEC" == "1" && -r /dev/tty ]]; then
        IFS= read -r __ans </dev/tty || true
    else
        IFS= read -r __ans || true
    fi
    __ans="${__ans:-$__default}"
    [[ "${__ans,,}" == y* ]]
}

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

resolve_latest_manager_version() {
    local url="https://github.com/${MANAGER_REPO_SLUG}/releases/latest"
    local final_url=""
    if command -v curl >/dev/null 2>&1; then
        final_url="$(curl -fsSL -o /dev/null -w '%{url_effective}' --max-time 30 "$url" 2>/dev/null || true)"
    elif command -v python3 >/dev/null 2>&1; then
        final_url="$(python3 -c 'import sys, urllib.request; print(urllib.request.urlopen(sys.argv[1], timeout=30).geturl())' "$url" 2>/dev/null || true)"
    fi
    if [[ "$final_url" =~ /releases/tag/(v?[0-9]+\.[0-9]+\.[0-9]+) ]]; then
        echo "${BASH_REMATCH[1]#v}"
        return 0
    fi
    return 1
}

install_manager_release() {
    local ver="${1#v}"
    local tag="v${ver}"
    local tarball="quadlets-manager-${tag}.tar.gz"
    local base="${RELEASES_BASE_URL%/}/${tag}"
    local tmp
    tmp="$(mktemp -d)"
    trap "rm -rf '${tmp}'" RETURN

    echo "==> Downloading ${tarball} and SHA256SUMS..."
    if ! fetch_url "${base}/${tarball}" > "${tmp}/${tarball}"; then
        echo "ERROR: failed to download ${base}/${tarball}" >&2
        return 1
    fi
    if ! fetch_url "${base}/SHA256SUMS" > "${tmp}/SHA256SUMS"; then
        echo "ERROR: failed to download ${base}/SHA256SUMS" >&2
        return 1
    fi
    if ! ( cd "$tmp" && grep " ${tarball}\$" SHA256SUMS | sha256sum -c --status - ); then
        echo "ERROR: checksum verification failed for ${tarball}" >&2
        return 1
    fi
    echo "    Checksum verified."

    mkdir -p "$REPO_DIR/manager"
    tar -xzf "${tmp}/${tarball}" -C "$REPO_DIR/manager"
    rm -rf "$tmp"
    trap - RETURN
    echo "==> Installed quadlets-manager ${tag} into manager/"
}

ensure_gitignore_entry() {
    local entry="$1"
    local gi="$REPO_DIR/.gitignore"
    if [[ -f "$gi" ]] && grep -qxF "$entry" "$gi"; then
        return 0
    fi
    printf "%s\n" "$entry" >> "$gi"
}

scaffold_base_files() {
    mkdir -p "$REPO_DIR/units/container.d" "$REPO_DIR/backups/repo"

    if [[ ! -f "$REPO_DIR/units/container.d/target.conf" ]]; then
        cat > "$REPO_DIR/units/container.d/target.conf" <<'EOF'
# Global Quadlet drop-in applied to every .container unit under units/.
# Ties all containers to quadlets.target so start/stop/restart and boot manage them together.
[Unit]
PartOf=quadlets.target

[Install]
WantedBy=quadlets.target
EOF
        echo "==> Created units/container.d/target.conf"
    fi

    if [[ ! -f "$REPO_DIR/.gitignore" ]]; then
        cat > "$REPO_DIR/.gitignore" <<'EOF'
# Local Overrides (host-specific, not backed up to secrets/)
*.local
*.local.*
**/*.d/local.conf
**/local.env

# Backups, Volume Archives & Temporary Files
*.bak
*.tmp
*~
*.swp
*.swo
*.tar
*.tar.gz
*.tgz

# OS Artifacts & Python Cache
.DS_Store
Thumbs.db
__pycache__/
*.pyc

# Secrets (keep it as the last section, used by quadlets secrets audit)
/.env
/backups/repo/*.env
EOF
        echo "==> Created .gitignore"
    fi

    if [[ ! -f "$REPO_DIR/.env.example" ]]; then
        cat > "$REPO_DIR/.env.example" <<'EOF'
# Set to 1 once real credentials are configured.
SECRET_CONFIGURED=0

# DOMAIN=example.com
EOF
        echo "==> Created .env.example"
    fi

    if [[ ! -f "$REPO_DIR/backups/repo/repo.env.example" ]]; then
        cat > "$REPO_DIR/backups/repo/repo.env.example" <<'EOF'
# Copy to <name>.env (encrypted in secrets/) or local.env (host-only, gitignored).
# REPO_ENABLED=1
# RESTIC_REPOSITORY=s3:https://s3.example.com/my-bucket
# RESTIC_PASSWORD=change-me
# AWS_ACCESS_KEY_ID=
# AWS_SECRET_ACCESS_KEY=
EOF
        echo "==> Created backups/repo/repo.env.example"
    fi
}

generate_random_password() {
    if command -v openssl >/dev/null 2>&1; then
        openssl rand -hex 24
    elif command -v python3 >/dev/null 2>&1; then
        python3 -c 'import secrets; print(secrets.token_hex(24))'
    else
        head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n'
    fi
}

has_configured_backup_repos() {
    local repo_dir="$REPO_DIR/backups/repo"
    [[ -d "$repo_dir" ]] || return 1
    local f
    for f in "$repo_dir"/*.env "$repo_dir"/*.env.local; do
        [[ -f "$f" ]] && return 0
    done
    return 1
}

setup_local_backup_repo() {
    local default_path="${XDG_DATA_HOME:-$HOME/.local/share}/quadlets-backups/restic-local"
    local repo_path="" repo_pass=""
    prompt_read repo_path "Local restic repository path" "$default_path"
    prompt_read repo_pass "Restic repository password (leave blank to auto-generate)" ""
    if [[ -z "$repo_pass" ]]; then
        repo_pass="$(generate_random_password)"
        echo "    Generated random restic password (saved in backups/repo/local.env)."
    fi
    mkdir -p "$REPO_DIR/backups/repo" "$repo_path"
    cat > "$REPO_DIR/backups/repo/local.env" <<EOF
# Local host-only restic repository (gitignored)
RESTIC_REPOSITORY=${repo_path}
RESTIC_PASSWORD=${repo_pass}
EOF
    chmod 600 "$REPO_DIR/backups/repo/local.env"
    echo "==> Created backups/repo/local.env (chmod 600)."
}

setup_sops_and_age() {
    local age_keygen_bin sops_bin
    age_keygen_bin="$(command -v age-keygen 2>/dev/null || echo "$BIN_INSTALL_DIR/age-keygen")"
    if [[ ! -x "$age_keygen_bin" ]]; then
        if prompt_confirm "age is not installed. Install age and age-keygen now?" "y"; then
            "$REPO_DIR/manager/setup.sh" --install-age || true
            age_keygen_bin="$(command -v age-keygen 2>/dev/null || echo "$BIN_INSTALL_DIR/age-keygen")"
        fi
    fi

    sops_bin="$(command -v sops 2>/dev/null || echo "$BIN_INSTALL_DIR/sops")"
    if [[ ! -x "$sops_bin" ]]; then
        if prompt_confirm "sops is not installed. Install sops now?" "y"; then
            "$REPO_DIR/manager/setup.sh" --install-sops || true
        fi
    fi

    local age_keys="$HOME/.config/sops/age/keys.txt"
    local age_pub=""
    if [[ -f "$age_keys" ]]; then
        age_pub="$(grep -oE 'age1[a-z0-9]+' "$age_keys" | head -n1 || true)"
        [[ -n "$age_pub" ]] && echo "==> Found existing age public key: $age_pub"
    else
        if [[ -x "$age_keygen_bin" ]]; then
            if prompt_confirm "No age key found at $age_keys. Generate one now?" "y"; then
                mkdir -p "$(dirname "$age_keys")"
                "$age_keygen_bin" -o "$age_keys" >/dev/null 2>&1
                chmod 600 "$age_keys"
                age_pub="$(grep -oE 'age1[a-z0-9]+' "$age_keys" | head -n1 || true)"
                echo "==> Generated age key at $age_keys (public key: $age_pub)"
                echo "    IMPORTANT: Back up $age_keys safely (password manager / offline backup)!"
            fi
        else
            echo "Note: age-keygen is not installed and $age_keys does not exist."
            prompt_read age_pub "Paste an existing age1... public key (or leave blank to skip .sops.yaml)" ""
        fi
    fi

    if [[ -d "$REPO_DIR/secrets" && ! -f "$REPO_DIR/secrets/.sops.yaml" && -n "$age_pub" ]]; then
        cat > "$REPO_DIR/secrets/.sops.yaml" <<EOF
creation_rules:
  - age: >-
      ${age_pub}
EOF
        echo "==> Created secrets/.sops.yaml"
    fi
}

echo "==> Initializing Podman Quadlets repository in: $REPO_DIR"

if command -v git >/dev/null 2>&1 && ! git -C "$REPO_DIR" rev-parse --git-dir >/dev/null 2>&1; then
    echo "==> Initializing new git repository..."
    git -C "$REPO_DIR" init
fi

scaffold_base_files

if [[ ! -d "$REPO_DIR/manager" ]]; then
    target_ver="${MANAGER_VERSION#v}"
    if [[ -z "$target_ver" ]]; then
        echo "==> Resolving latest manager release from ${MANAGER_REPO_SLUG}..."
        target_ver="$(resolve_latest_manager_version || true)"
    fi
    if [[ -z "$target_ver" ]]; then
        echo "ERROR: could not resolve latest release for ${MANAGER_REPO_SLUG}. Pass --version vX.Y.Z." >&2
        exit 1
    fi
    install_manager_release "$target_ver"
else
    echo "==> manager/ already present."
fi

# Interactive secrets strategy
echo ""
echo "==> Secrets strategy"
if [[ -e "$REPO_DIR/secrets" || -L "$REPO_DIR/secrets" ]]; then
    echo "    secrets/ already exists."
else
    echo "  1) Committed secrets/ folder in this repo (best for private repos)"
    echo "  2) Symlink secrets -> external private repo/folder"
    echo "  3) Git submodule at secrets/"
    echo "  4) Skip for now"
    sec_choice=""
    prompt_read sec_choice "Choose secrets strategy [1-4]" "1"
    case "$sec_choice" in
        1)
            mkdir -p "$REPO_DIR/secrets"
            echo "==> Created secrets/ directory."
            ;;
        2)
            target_dir=""
            prompt_read target_dir "Path to external private secrets directory (e.g. ../my-secrets)" ""
            if [[ -n "$target_dir" ]]; then
                mkdir -p "$target_dir"
                ln -sfn "$target_dir" "$REPO_DIR/secrets"
                ensure_gitignore_entry "/secrets"
                echo "==> Linked secrets -> $target_dir and added /secrets to .gitignore."
            fi
            ;;
        3)
            sub_url=""
            prompt_read sub_url "Private secrets git repository URL" ""
            if [[ -n "$sub_url" ]]; then
                git -C "$REPO_DIR" submodule add "$sub_url" secrets
                echo "==> Added private secrets submodule at secrets/."
            fi
            ;;
        *)
            echo "    Skipping secrets setup."
            ;;
    esac
fi

if [[ -d "$REPO_DIR/secrets" ]]; then
    setup_sops_and_age
fi

# Interactive backup strategy
echo ""
echo "==> Backup strategy"
restic_bin="$(command -v restic 2>/dev/null || echo "$BIN_INSTALL_DIR/restic")"
if [[ ! -x "$restic_bin" ]]; then
    if prompt_confirm "restic is not installed. Install restic now?" "y"; then
        "$REPO_DIR/manager/setup.sh" --install-restic || true
    fi
fi

if ! has_configured_backup_repos; then
    if prompt_confirm "Set up a local restic backup repo (backups/repo/local.env, gitignored)?" "y"; then
        setup_local_backup_repo
    fi
else
    echo "    Backup repository config already present in backups/repo/."
fi
echo "    Tip: For remote backups, copy backups/repo/repo.env.example to backups/repo/remote.env and run: quadlets secrets add backups/repo/remote.env"

echo ""
echo "==> Initialization complete!"
echo "Next steps:"
echo "  1. Add your quadlet units under units/"
echo "  2. Edit .env (from .env.example) and run: ./manager/setup.sh --install"
echo "  3. Encrypt secrets with: quadlets secrets add .env"
