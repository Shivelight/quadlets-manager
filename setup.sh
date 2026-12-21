#!/usr/bin/env bash
set -euo pipefail

# Setup script for Podman Quadlets repositories.
# Reprovisions rootless quadlets by restoring secrets, syncing Podman secrets,
# linking ~/.config/containers/systemd/quadlets, and installing the quadlets CLI + completion.

MANAGER_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
REPO_DIR="$(dirname "$MANAGER_DIR")"

SYSTEMD_QUADLET_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/containers/systemd"
TARGET_LINK="$SYSTEMD_QUADLET_DIR/quadlets"
BIN_INSTALL_DIR="${QUADLETS_BIN_DIR:-$HOME/.local/bin}"
AGE_VERSION="${QUADLETS_AGE_VERSION:-1.4.0}"
SOPS_VERSION="${QUADLETS_SOPS_VERSION:-3.13.3}"
RESTIC_VERSION="${QUADLETS_RESTIC_VERSION:-0.20.0}"

usage() {
    cat <<'EOF'
Usage: ./manager/setup.sh <action> [options]

Actions (one required):
  --install                Provision/reprovision: secrets, templates, symlink, reload
  --start                  Same as --install, then start all containers (quadlets.target)
  --install-tools          Install age, sops, and restic if missing/outdated, then exit
  --install-age            Install age and age-keygen if missing/outdated, then exit
  --install-sops           Install sops if missing/outdated, then exit
  --install-restic         Install restic if missing/outdated, then exit
  --install-completion     Install/update bash completion for the quadlets CLI, then exit

Options:
  --force, -f              Re-download tool binaries even if already at pinned version
  --help                   Show this help

Environment:
  QUADLETS_AGE_VERSION     age version to install (default: 1.4.0)
  QUADLETS_SOPS_VERSION    sops version to install (default: 3.13.3)
  QUADLETS_RESTIC_VERSION  restic version to install (default: 0.20.0)
  QUADLETS_BIN_DIR         install location (default: ~/.local/bin)
EOF
}

prompt_read() {
    local __var="$1" __prompt="$2" __default="${3:-}" __val=""
    if [[ -n "$__default" ]]; then
        printf "%s [%s]: " "$__prompt" "$__default" >&2
    else
        printf "%s: " "$__prompt" >&2
    fi
    IFS= read -r __val || true
    [[ -z "$__val" ]] && __val="$__default"
    printf -v "$__var" '%s' "$__val"
}

prompt_confirm() {
    local __prompt="$1" __default="${2:-y}" __hint="Y/n" __ans=""
    [[ "$__default" == "n" ]] && __hint="y/N"
    printf "%s [%s]: " "$__prompt" "$__hint" >&2
    IFS= read -r __ans || true
    __ans="${__ans:-$__default}"
    [[ "${__ans,,}" == y* ]]
}

detect_arch() {
    case "$(uname -m)" in
        x86_64|amd64)   echo amd64 ;;
        aarch64|arm64)  echo arm64 ;;
        *) echo "ERROR: unsupported architecture: $(uname -m)" >&2; return 1 ;;
    esac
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

binary_matches_version() {
    local bin_path="$1" expected="$2"
    [[ -x "$bin_path" ]] || return 1
    local out=""
    out="$("$bin_path" version 2>/dev/null || "$bin_path" --version 2>&1 | head -n1 || true)"
    grep -qE "(^|[^0-9.])v?${expected//./\\.}([^0-9.]|$)" <<< "$out"
}

install_release_binary() {
    local name="$1" version="$2" base="$3" asset="$4" checksums_url="$5"
    shift 5
    local members=("$@")

    if [[ "${FORCE_INSTALL:-0}" != "1" ]]; then
        local check_bins=("$name")
        if [[ ${#members[@]} -gt 0 ]]; then
            check_bins=()
            local m
            for m in "${members[@]}"; do
                check_bins+=("$(basename "$m")")
            done
        fi
        local all_present=1 b
        for b in "${check_bins[@]}"; do
            [[ -x "${BIN_INSTALL_DIR}/${b}" ]] || { all_present=0; break; }
        done
        if [[ "$all_present" == "1" ]] && binary_matches_version "${BIN_INSTALL_DIR}/${name}" "$version"; then
            echo "==> ${name} already at v${version} (${BIN_INSTALL_DIR}/${name}); skipping."
            return 0
        fi
    fi

    local tmp
    tmp="$(mktemp -d)"
    trap "rm -rf '${tmp}'" RETURN

    echo "==> Downloading ${name} (${asset})..."
    if ! fetch_url "${base}/${asset}" > "${tmp}/${asset}"; then
        echo "ERROR: download failed: ${base}/${asset}" >&2
        return 1
    fi

    if [[ "$checksums_url" == https://api.github.com/* ]]; then
        if command -v python3 >/dev/null 2>&1; then
            local expected_sha=""
            expected_sha="$(
                fetch_url "$checksums_url" 2>/dev/null \
                | python3 -c '
import json, sys
try:
    data = json.load(sys.stdin)
    for a in data.get("assets", []):
        if a.get("name") == sys.argv[1]:
            d = a.get("digest", "")
            if d.startswith("sha256:"):
                print(d.split(":", 1)[1])
            break
except Exception:
    pass
' "$asset" || true
            )"
            if [[ -n "$expected_sha" ]]; then
                if ( cd "$tmp" && printf "%s  %s\n" "$expected_sha" "$asset" | sha256sum -c --status - ); then
                    echo "    Checksum verified."
                else
                    echo "ERROR: checksum verification failed for ${asset}" >&2
                    return 1
                fi
            else
                echo "    WARN: GitHub asset digest unavailable; skipping verification." >&2
            fi
        fi
    elif fetch_url "${checksums_url}" > "${tmp}/checksums.txt" 2>/dev/null; then
        if ( cd "$tmp" && grep " ${asset}\$" checksums.txt | sha256sum -c --status - ) 2>/dev/null; then
            echo "    Checksum verified."
        else
            echo "ERROR: checksum verification failed for ${asset}" >&2
            return 1
        fi
    else
        echo "    WARN: checksums file unavailable; skipping verification." >&2
    fi

    mkdir -p "$BIN_INSTALL_DIR"
    local installed=("$name")
    case "$asset" in
        *.tar.gz)
            tar -xzf "${tmp}/${asset}" -C "$tmp" "${members[@]}"
            installed=()
            local member bin_name
            for member in "${members[@]}"; do
                bin_name="$(basename "$member")"
                chmod +x "${tmp}/${member}"
                mv "${tmp}/${member}" "${BIN_INSTALL_DIR}/${bin_name}"
                installed+=("$bin_name")
            done
            ;;
        *.bz2)
            if command -v bzip2 >/dev/null 2>&1; then
                bzip2 -dc "${tmp}/${asset}" > "${tmp}/${name}"
            elif command -v python3 >/dev/null 2>&1; then
                python3 -c '
import bz2, shutil, sys
with bz2.open(sys.argv[1], "rb") as src, open(sys.argv[2], "wb") as dst:
    shutil.copyfileobj(src, dst)
' "${tmp}/${asset}" "${tmp}/${name}"
            else
                echo "ERROR: need bzip2 or python3 to extract ${asset}." >&2
                return 1
            fi
            chmod +x "${tmp}/${name}"
            mv "${tmp}/${name}" "${BIN_INSTALL_DIR}/${name}"
            ;;
        *)
            chmod +x "${tmp}/${asset}"
            mv "${tmp}/${asset}" "${BIN_INSTALL_DIR}/${name}"
            ;;
    esac

    local bin
    for bin in "${installed[@]}"; do
        echo "==> Installed: ${BIN_INSTALL_DIR}/${bin} ($("${BIN_INSTALL_DIR}/${bin}" version 2>/dev/null || "${BIN_INSTALL_DIR}/${bin}" --version 2>&1 | head -n1))"
    done
    case ":$PATH:" in
        *":$BIN_INSTALL_DIR:"*) ;;
        *) echo "WARN: ${BIN_INSTALL_DIR} is not in PATH, add it to use '${name}' directly." ;;
    esac
    rm -rf "$tmp"
    trap - RETURN
}

install_age() {
    local arch
    arch="$(detect_arch)" || return 1
    local base="https://github.com/FiloSottile/age/releases/download/v${AGE_VERSION}"
    install_release_binary \
        "age" \
        "$AGE_VERSION" \
        "$base" \
        "age-v${AGE_VERSION}-linux-${arch}.tar.gz" \
        "https://api.github.com/repos/FiloSottile/age/releases/tags/v${AGE_VERSION}" \
        "age/age" "age/age-keygen"
}

install_sops() {
    local arch
    arch="$(detect_arch)" || return 1
    local base="https://github.com/getsops/sops/releases/download/v${SOPS_VERSION}"
    install_release_binary \
        "sops" \
        "$SOPS_VERSION" \
        "$base" \
        "sops-v${SOPS_VERSION}.linux.${arch}" \
        "${base}/sops-v${SOPS_VERSION}.checksums.txt"
}

install_restic() {
    local arch
    arch="$(detect_arch)" || return 1
    local base="https://github.com/restic/restic/releases/download/v${RESTIC_VERSION}"
    install_release_binary \
        "restic" \
        "$RESTIC_VERSION" \
        "$base" \
        "restic_${RESTIC_VERSION}_linux_${arch}.bz2" \
        "${base}/SHA256SUMS"
}

install_completion() {
    local comp_dir="${XDG_DATA_HOME:-$HOME/.local/share}/bash-completion/completions"
    mkdir -p "$comp_dir"
    cat > "$comp_dir/quadlets" <<EOF
# bash completion for quadlets
_quadlets_complete() {
    local cur="\${COMP_WORDS[COMP_CWORD]}"
    local repo_dir="$REPO_DIR"
    local top_cmds="install link unlink reload dryrun status ps start stop restart update logs secrets backup restore self-update"
    if [[ \${COMP_CWORD} -eq 1 ]]; then
        COMPREPLY=( \$(compgen -W "\$top_cmds" -- "\$cur") )
        return 0
    fi
    case "\${COMP_WORDS[1]}" in
        start|stop|restart|logs)
            if [[ \${COMP_CWORD} -eq 2 ]]; then
                local svcs
                svcs=\$(find "\$repo_dir/units" -name '*.container' -exec basename {} .container \; 2>/dev/null)
                [[ "\${COMP_WORDS[1]}" == "logs" ]] && svcs="\$svcs quadlets-backup quadlets-backup-verify"
                COMPREPLY=( \$(compgen -W "\$svcs" -- "\$cur") )
            elif [[ "\${COMP_WORDS[1]}" == "logs" ]]; then
                COMPREPLY=( \$(compgen -W "-n --lines --no-follow" -- "\$cur") )
            fi
            ;;
        secrets)
            if [[ \${COMP_CWORD} -eq 2 ]]; then
                COMPREPLY=( \$(compgen -W "sync encrypt decrypt add audit" -- "\$cur") )
            elif [[ "\${COMP_WORDS[2]}" == "encrypt" || "\${COMP_WORDS[2]}" == "decrypt" ]]; then
                COMPREPLY=( \$(compgen -W "--force" -- "\$cur") )
            elif [[ "\${COMP_WORDS[2]}" == "add" ]]; then
                if [[ "\$cur" == -* ]]; then
                    COMPREPLY=( \$(compgen -W "--force" -- "\$cur") )
                else
                    COMPREPLY=( \$(compgen -f -- "\$cur") )
                fi
            fi
            ;;
        backup)
            if [[ \${COMP_CWORD} -eq 2 ]]; then
                COMPREPLY=( \$(compgen -W "run list verify repos targets inspect schedule restore dump cleanup" -- "\$cur") )
                return 0
            fi
            if [[ "\${COMP_WORDS[COMP_CWORD-1]}" == "--repo" ]]; then
                local repos
                repos=\$(find "\$repo_dir/backups/repo" -maxdepth 1 \( -name '*.env' -o -name '*.env.local' \) -exec basename {} \; 2>/dev/null | sed -e 's/\.env\.local$//' -e 's/\.env$//')
                COMPREPLY=( \$(compgen -W "\$repos" -- "\$cur") )
                return 0
            fi
            case "\${COMP_WORDS[2]}" in
                run|dump) COMPREPLY=( \$(compgen -W "--repo --start-stopped" -- "\$cur") ) ;;
                list|verify) COMPREPLY=( \$(compgen -W "--repo" -- "\$cur") ) ;;
                inspect) COMPREPLY=( \$(compgen -W "--repo --snapshot" -- "\$cur") ) ;;
                schedule) COMPREPLY=( \$(compgen -W "--no-start --disable" -- "\$cur") ) ;;
                restore) COMPREPLY=( \$(compgen -W "--repo --snapshot --target --dry-run --yes" -- "\$cur") ) ;;
            esac
            ;;
        restore)
            if [[ "\${COMP_WORDS[COMP_CWORD-1]}" == "--repo" ]]; then
                local repos
                repos=\$(find "\$repo_dir/backups/repo" -maxdepth 1 \( -name '*.env' -o -name '*.env.local' \) -exec basename {} \; 2>/dev/null | sed -e 's/\.env\.local$//' -e 's/\.env$//')
                COMPREPLY=( \$(compgen -W "\$repos" -- "\$cur") )
            else
                COMPREPLY=( \$(compgen -W "--repo --snapshot --target --dry-run --yes" -- "\$cur") )
            fi
            ;;
        self-update)
            COMPREPLY=( \$(compgen -W "--version --force --commit" -- "\$cur") )
            ;;
    esac
}
complete -F _quadlets_complete quadlets
EOF
    echo "==> Installed bash completion: $comp_dir/quadlets"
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

generate_random_password() {
    if command -v openssl >/dev/null 2>&1; then
        openssl rand -hex 24
    elif command -v python3 >/dev/null 2>&1; then
        python3 -c 'import secrets; print(secrets.token_hex(24))'
    else
        head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n'
    fi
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

ACTION=""
DO_START=0
FORCE_INSTALL=0
while [[ $# -gt 0 ]]; do
    case "$1" in
        --install)               ACTION="provision"; shift ;;
        --start)                 ACTION="provision"; DO_START=1; shift ;;
        --install-tools)         ACTION="install-tools"; shift ;;
        --install-age)           ACTION="install-age"; shift ;;
        --install-sops)          ACTION="install-sops"; shift ;;
        --install-restic)        ACTION="install-restic"; shift ;;
        --install-completion)    ACTION="install-completion"; shift ;;
        --force|-f)              FORCE_INSTALL=1; shift ;;
        --help|-h)               usage; exit 0 ;;
        *) echo "ERROR: unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
done

case "$ACTION" in
    install-tools)      install_age && install_sops && install_restic; exit $? ;;
    install-age)        install_age; exit $? ;;
    install-sops)       install_sops; exit $? ;;
    install-restic)     install_restic; exit $? ;;
    install-completion) install_completion; exit $? ;;
    provision)          ;;
    *)                  usage; exit 0 ;;
esac

echo "==> Configuring Podman Quadlets from: $REPO_DIR"

# Verify prerequisites
if ! command -v systemctl >/dev/null 2>&1; then
    echo "ERROR: systemctl is not available. Systemd is required for Quadlets." >&2
    exit 1
fi

if ! command -v podman >/dev/null 2>&1; then
    echo "ERROR: podman is not installed. Please install podman first." >&2
    exit 1
fi

# Check and enable user lingering
echo "==> Checking user lingering status..."
CURRENT_LINGER="$(loginctl show-user "$USER" --property=Linger 2>/dev/null || echo "Linger=no")"
if [[ "$CURRENT_LINGER" != "Linger=yes" ]]; then
    echo "User lingering is disabled. Attempting to enable (required for 24/7 background containers)..."
    if loginctl enable-linger "$USER" 2>/dev/null; then
        echo "Successfully enabled user lingering."
    else
        echo "WARN: Could not enable lingering automatically. Run: sudo loginctl enable-linger $USER"
    fi
else
    echo "User lingering is already enabled."
fi

# Ensure the quadlet symlink parent directory exists
echo "==> Ensuring prerequisite directories exist..."
mkdir -p "$(dirname "$TARGET_LINK")"

# Check secrets strategy (submodule / symlink / committed directory)
if [[ -f "$REPO_DIR/.gitmodules" ]] && command -v git >/dev/null 2>&1; then
    echo "==> Ensuring Git submodules are initialized..."
    git -C "$REPO_DIR" submodule update --init --recursive 2>/dev/null || true
fi

if [[ -L "$REPO_DIR/secrets" && ! -d "$REPO_DIR/secrets" ]]; then
    BROKEN_TARGET="$(readlink "$REPO_DIR/secrets")"
    echo "ERROR: secrets symlink is broken: $REPO_DIR/secrets -> $BROKEN_TARGET" >&2
    echo "       Clone/restore your private secrets repo to '$BROKEN_TARGET' or update the symlink, then re-run." >&2
    exit 1
fi

SOPS_BIN="$(command -v sops 2>/dev/null || echo "$BIN_INSTALL_DIR/sops")"
if [[ -d "$REPO_DIR/secrets" && ! -f "$REPO_DIR/.env" ]]; then
    if [[ -x "$SOPS_BIN" && -f "$HOME/.config/sops/age/keys.txt" ]]; then
        echo "==> Restoring missing secrets from secrets/ (SOPS + age)..."
        find -L "$REPO_DIR/secrets" -type f -not -path "*/.git/*" -not -name ".sops.yaml" | while read -r enc_file; do
            rel="${enc_file#"$REPO_DIR"/secrets/}"
            dest="$REPO_DIR/$rel"
            if [[ -e "$dest" ]]; then
                echo "  Exists, not overwriting: $rel"
                continue
            fi
            mkdir -p "$(dirname "$dest")"
            "$SOPS_BIN" -d "$enc_file" > "$dest"
            echo "  Restored: $rel"
        done
    else
        echo "WARN: secrets/ found, but sops or ~/.config/sops/age/keys.txt is missing."
        if [[ ! -x "$SOPS_BIN" ]]; then
            echo "      Install sops automatically: ./manager/setup.sh --install-sops"
            echo "      Or download manually:      https://github.com/getsops/sops/releases"
        fi
        echo "      Then restore secrets:       quadlets secrets decrypt"
    fi
fi

# Copy missing files from *.example.
# backups/repo/ is excluded: presence of those files is the enable switch for a restic
# repository, so they must be created deliberately.
while IFS= read -r -d '' example; do
    dest="${example%.example}"
    rel="${dest#"$REPO_DIR"/}"
    [[ -e "$dest" ]] && continue
    echo "==> Creating $rel from example (please update with your secrets)..."
    mkdir -p "$(dirname "$dest")"
    cp "$example" "$dest"
done < <(find "$REPO_DIR" -name '*.example' -not -path '*/.git/*' -not -path '*/secrets/*' -not -path '*/backups/repo/*' -not -path '*/manager/*' -print0)

SENTINEL_KEY="SECRET_CONFIGURED"

if [[ -f "$REPO_DIR/.env" ]]; then
    sentinel_val="$(sed -n "s/^[[:space:]]*${SENTINEL_KEY}=\(.*\)$/\1/p" "$REPO_DIR/.env" | tail -n1 | tr -d '[:space:]')"
    if [[ "$sentinel_val" == "0" ]]; then
        echo "" >&2
        echo "ERROR: .env is not configured (${SENTINEL_KEY}=0)." >&2
        echo "" >&2
        echo "       Edit $REPO_DIR/.env, set real credentials, then set" >&2
        echo "       ${SENTINEL_KEY}=1 (or delete that line) and re-run." >&2
        echo "       Nothing has been linked, reloaded, or started." >&2
        exit 1
    fi

    echo "==> Syncing secrets from .env into Podman secrets vault..."
    while IFS='=' read -r key val || [[ -n "$key" ]]; do
        [[ "$key" =~ ^[[:space:]]*# || -z "$key" ]] && continue
        key="$(echo "$key" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
        [[ -z "$key" ]] && continue
        [[ "$key" == "$SENTINEL_KEY" ]] && continue
        printf "%s" "$val" | podman secret create --replace "$key" - >/dev/null
    done < "$REPO_DIR/.env"
    echo "Podman secrets synced successfully."
fi

# Link quadlets units directory into systemd quadlet search path
UNITS_DIR="$REPO_DIR/units"
echo "==> Setting up Quadlet symlink: $TARGET_LINK -> $UNITS_DIR"
# LEGACY: Migrate old top-level symlink (~/.config/containers/systemd -> units).
if [[ -L "$SYSTEMD_QUADLET_DIR" ]]; then
    echo "Migrating legacy symlink $SYSTEMD_QUADLET_DIR into a directory..."
    rm -f "$SYSTEMD_QUADLET_DIR"
fi
mkdir -p "$SYSTEMD_QUADLET_DIR"
if [[ -e "$TARGET_LINK" && ! -L "$TARGET_LINK" ]]; then
    BACKUP="${TARGET_LINK}.bak.$(date +%s)"
    echo "Existing directory detected at $TARGET_LINK. Moving backup to $BACKUP"
    mv "$TARGET_LINK" "$BACKUP"
elif [[ -L "$TARGET_LINK" ]]; then
    CURRENT_DEST="$(readlink -f "$TARGET_LINK" || true)"
    if [[ "$CURRENT_DEST" == "$UNITS_DIR" ]]; then
        echo "Symlink already correctly pointed to $UNITS_DIR."
    else
        echo "Updating existing symlink from $CURRENT_DEST -> $UNITS_DIR"
    fi
fi
ln -sfn "$UNITS_DIR" "$TARGET_LINK"

# Install and enable quadlets.target
SYSTEMD_USER_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$SYSTEMD_USER_DIR"
ln -sfn "$MANAGER_DIR/systemd/quadlets.target" "$SYSTEMD_USER_DIR/quadlets.target"

# Reload systemd user daemon to run quadlet generator
echo "==> Reloading systemd user daemon..."
systemctl --user daemon-reload
systemctl --user enable quadlets.target

# Enable Podman auto-update timer for containers with AutoUpdate=registry
if systemctl --user list-unit-files | grep -q "podman-auto-update.timer"; then
    echo "==> Enabling podman-auto-update.timer..."
    systemctl --user enable --now podman-auto-update.timer 2>/dev/null || true
fi

# Install `quadlets` CLI symlink + bash completion so it can be run from anywhere
mkdir -p "$BIN_INSTALL_DIR"
ln -sfn "$MANAGER_DIR/quadlets" "$BIN_INSTALL_DIR/quadlets"
echo "==> Installed CLI symlink: $BIN_INSTALL_DIR/quadlets -> $MANAGER_DIR/quadlets"
install_completion

# Check backup strategy & schedule enabled database backup timers
if ! has_configured_backup_repos; then
    echo "==> No backup repositories configured in backups/repo/ (note: local.env is gitignored)."
    if [[ -t 0 ]]; then
        if prompt_confirm "Configure a local restic backup repo (backups/repo/local.env) now?" "n"; then
            setup_local_backup_repo
        fi
    fi
fi

RESTIC_BIN="$(command -v restic 2>/dev/null || echo "$BIN_INSTALL_DIR/restic")"
if [[ -x "$RESTIC_BIN" && -x "$MANAGER_DIR/backup" ]] && has_configured_backup_repos; then
    echo "==> Scheduling database backup timers..."
    PATH="$BIN_INSTALL_DIR:$PATH" "$MANAGER_DIR/backup" schedule --no-start 2>/dev/null || true
fi

# Start services if requested
if [[ "$DO_START" == "1" ]]; then
    echo "==> Starting containers (quadlets.target)..."
    systemctl --user start quadlets.target
fi

echo ""
echo "==> Provisioning complete!"
echo "Current container service status:"
systemctl --user list-units "*.service" --state=running,active --no-pager || true
echo ""
echo "Helpful commands:"
echo "  systemctl --user start quadlets.target  # Start all containers"
echo "  systemctl --user status caddy          # Check specific service"
echo "  podman ps                              # List running containers"
echo "  quadlets --help                        # See management CLI commands"
