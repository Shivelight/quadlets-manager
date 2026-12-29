"""Host provisioning, tool installation, symlinking, bash completion, and repo init."""

from __future__ import annotations

import argparse
import bz2
import getpass
import hashlib
import json
import os
import re
import secrets as py_secrets
import shutil
import sys
import tarfile
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path

import _backup
import _common
import _secrets

ALL_TOOLS = ("age", "sops", "restic")

TARGET_CONF_TEMPLATE = """\
# Global Quadlet drop-in applied to every .container unit under units/.
# Ties all containers to quadlets.target so start/stop/restart and boot manage them together.
[Unit]
PartOf=quadlets.target

[Install]
WantedBy=quadlets.target
"""

GITIGNORE_TEMPLATE = """\
# Local Overrides (host-specific, not backed up to secrets/)
*.local
*.local.*
**/*.d/local.conf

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

# Secrets (keep it as the last section, used by quadlets secrets)
/.env
/backups/repo/*.env
"""

ENV_TEMPLATE = """\
# Set to 1 or remove the line once real credentials are configured.
SECRET_CONFIGURED=0

# DOMAIN=example.com
"""

REPO_ENV_EXAMPLE_TEMPLATE = """\
# Copy to <name>.env (encrypted in secrets/) or <name>.env.local (host-only, gitignored).
# REPO_ENABLED=1
# RESTIC_REPOSITORY=s3:https://s3.example.com/my-bucket
# RESTIC_PASSWORD=change-me
# AWS_ACCESS_KEY_ID=
# AWS_SECRET_ACCESS_KEY=
"""


def binary_version_line(bin_path: Path) -> str:
    """Return the first line of version output for a CLI binary."""
    for flag in ("version", "--version"):
        res = _common.run([str(bin_path), flag], capture=True, check=False)
        out = (
            (res.stdout or res.stderr or b"").decode("utf-8", errors="replace").strip()
        )
        if res.returncode == 0 and out:
            return out.splitlines()[0]
    return ""


def binary_matches_version(bin_path: Path, expected: str) -> bool:
    if not (bin_path.is_file() and os.access(bin_path, os.X_OK)):
        return False
    expected_clean = expected.strip().lstrip("v")
    line = binary_version_line(bin_path)
    return bool(re.search(rf"(?<![0-9.])v?{re.escape(expected_clean)}(?![0-9.])", line))


def verify_github_release_digest(api_url: str, asset: str, data: bytes) -> None:
    try:
        payload = json.loads(_common.fetch_bytes(api_url).decode("utf-8"))
    except (_common.CLIError, json.JSONDecodeError):
        print(
            "    WARN: GitHub asset digest unavailable; skipping verification.",
            file=sys.stderr,
        )
        return
    expected: str | None = None
    for item in payload.get("assets", []):
        if item.get("name") == asset:
            digest = item.get("digest", "")
            if isinstance(digest, str) and digest.startswith("sha256:"):
                expected = digest.split(":", 1)[1].lower()
            break
    if not expected:
        print(
            "    WARN: GitHub asset digest unavailable; skipping verification.",
            file=sys.stderr,
        )
        return
    actual = hashlib.sha256(data).hexdigest().lower()
    if actual != expected:
        raise _common.CLIError(
            f"Checksum mismatch for {asset} (expected {expected}, got {actual})."
        )
    print("    Checksum verified.")


def install_release_binary(
    name: str,
    version: str,
    base_url: str,
    asset: str,
    checksums_url: str,
    members: Sequence[str] = (),
    *,
    force: bool = False,
) -> None:
    bin_dir = _common.bin_install_dir()
    check_bins = [Path(m).name for m in members] if members else [name]
    if not force:
        all_present = all(
            (bin_dir / b).is_file() and os.access(bin_dir / b, os.X_OK)
            for b in check_bins
        )
        if all_present and binary_matches_version(bin_dir / name, version):
            print(f"==> {name} already at v{version} ({bin_dir / name}); skipping.")
            return

    print(f"==> Downloading {name} ({asset})...")
    asset_bytes = _common.fetch_bytes(f"{base_url.rstrip('/')}/{asset}")

    if checksums_url.startswith("https://api.github.com/"):
        verify_github_release_digest(checksums_url, asset, asset_bytes)
    else:
        try:
            sums_text = _common.fetch_bytes(checksums_url).decode(
                "utf-8", errors="replace"
            )
        except _common.CLIError:
            print(
                "    WARN: checksums file unavailable; skipping verification.",
                file=sys.stderr,
            )
        else:
            _common.verify_sha256_sums(sums_text, asset, asset_bytes)
            print("    Checksum verified.")

    bin_dir.mkdir(parents=True, exist_ok=True)
    installed: list[str] = []
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        asset_path = tmp / asset
        asset_path.write_bytes(asset_bytes)

        if asset.endswith(".tar.gz"):
            with tarfile.open(asset_path, "r:gz") as tf:
                for m in members:
                    member_info = tf.getmember(m)
                    member_path = Path(member_info.name)
                    if member_path.is_absolute() or ".." in member_path.parts:
                        raise _common.CLIError(
                            f"Unsafe path in archive: {member_info.name!r}"
                        )
                    tf.extract(member_info, tmp, filter="data")
                    extracted = tmp / m
                    dest = bin_dir / extracted.name
                    extracted.chmod(0o755)
                    shutil.move(str(extracted), str(dest))
                    installed.append(dest.name)
        elif asset.endswith(".bz2"):
            dest = bin_dir / name
            dest.write_bytes(bz2.decompress(asset_bytes))
            dest.chmod(0o755)
            installed.append(name)
        else:
            dest = bin_dir / name
            dest.write_bytes(asset_bytes)
            dest.chmod(0o755)
            installed.append(name)

    for bin_name in installed:
        ver_line = binary_version_line(bin_dir / bin_name)
        print(f"==> Installed: {bin_dir / bin_name} ({ver_line})")

    path_entries = os.environ.get("PATH", "").split(os.pathsep)
    if str(bin_dir) not in path_entries:
        print(
            f"WARN: {bin_dir} is not in PATH, add it to use '{name}' directly.",
            file=sys.stderr,
        )


def install_tools(tools: Sequence[str] = ALL_TOOLS, *, force: bool = False) -> None:
    arch = _common.detect_arch()
    for tool in tools:
        if tool == "age":
            ver = _common.pinned_tool_version("age")
            install_release_binary(
                "age",
                ver,
                f"https://github.com/FiloSottile/age/releases/download/v{ver}",
                f"age-v{ver}-linux-{arch}.tar.gz",
                f"https://api.github.com/repos/FiloSottile/age/releases/tags/v{ver}",
                members=("age/age", "age/age-keygen"),
                force=force,
            )
        elif tool == "sops":
            ver = _common.pinned_tool_version("sops")
            base = f"https://github.com/getsops/sops/releases/download/v{ver}"
            install_release_binary(
                "sops",
                ver,
                base,
                f"sops-v{ver}.linux.{arch}",
                f"{base}/sops-v{ver}.checksums.txt",
                force=force,
            )
        elif tool == "restic":
            ver = _common.pinned_tool_version("restic")
            base = f"https://github.com/restic/restic/releases/download/v{ver}"
            install_release_binary(
                "restic",
                ver,
                base,
                f"restic_{ver}_linux_{arch}.bz2",
                f"{base}/SHA256SUMS",
                force=force,
            )
        else:
            raise _common.CLIError(
                f"Unknown tool '{tool}' (expected one of: {', '.join(ALL_TOOLS)})."
            )


def link_bins() -> None:
    """Symlink every non-underscore executable in manager/bin/ into ~/.local/bin."""
    bin_dir = _common.bin_install_dir()
    bin_dir.mkdir(parents=True, exist_ok=True)
    for src in _common.public_bin_files():
        dst = bin_dir / src.name
        dst.unlink(missing_ok=True)
        dst.symlink_to(src)
        print(f"==> Installed CLI symlink: {dst} -> {src}")


def link_quadlets(*, reload_systemd: bool = True) -> None:
    sdir = _common.systemd_containers_dir()
    link_path = _common.systemd_link()
    user_dir = _common.systemd_user_dir()
    sdir.parent.mkdir(parents=True, exist_ok=True)
    user_dir.mkdir(parents=True, exist_ok=True)

    # LEGACY: Migrate old top-level symlink (~/.config/containers/systemd -> units)
    # into a directory so unmanaged quadlets can coexist. Safe to remove once migrated.
    if sdir.is_symlink():
        print(f"Migrating legacy symlink {sdir} into a directory...")
        sdir.unlink()
    elif sdir.exists() and not sdir.is_dir():
        raise _common.CLIError(f"Refusing to overwrite non-directory path: {sdir}")
    sdir.mkdir(parents=True, exist_ok=True)

    if link_path.exists() and not link_path.is_symlink():
        backup_path = link_path.with_name(f"{link_path.name}.bak.{int(time.time())}")
        print(
            f"Existing directory detected at {link_path}. Moving backup to {backup_path}"
        )
        link_path.rename(backup_path)
    elif link_path.is_symlink():
        link_path.unlink()
    link_path.symlink_to(_common.UNITS_DIR)

    target_link = user_dir / "quadlets.target"
    target_link.unlink(missing_ok=True)
    target_link.symlink_to(_common.SYSTEMD_SRC_DIR / "quadlets.target")

    link_bins()

    if reload_systemd:
        _common.run(["systemctl", "--user", "daemon-reload"])
        _common.run(["systemctl", "--user", "enable", "quadlets.target"])
    print(f"Linked {link_path} -> {_common.UNITS_DIR} and enabled quadlets.target.")


def install_completion() -> None:
    comp_path = _common.completion_file()
    comp_path.parent.mkdir(parents=True, exist_ok=True)
    repo_dir = str(_common.REPO_DIR)
    script = f"""\
# bash completion for quadlets
_quadlets_complete() {{
    local cur="${{COMP_WORDS[COMP_CWORD]}}"
    local repo_dir="{repo_dir}"
    local top_cmds="init setup doctor reload dryrun status ps start stop restart update logs shell exec secrets backup restore self-update"
    if [[ ${{COMP_CWORD}} -eq 1 ]]; then
        COMPREPLY=( $(compgen -W "$top_cmds" -- "$cur") )
        return 0
    fi
    case "${{COMP_WORDS[1]}}" in
        setup)
            if [[ ${{COMP_CWORD}} -eq 2 ]]; then
                COMPREPLY=( $(compgen -W "all tools link completion teardown" -- "$cur") )
            elif [[ "${{COMP_WORDS[2]}}" == "all" ]]; then
                COMPREPLY=( $(compgen -W "--start --no-tools --force -y --yes" -- "$cur") )
            elif [[ "${{COMP_WORDS[2]}}" == "tools" ]]; then
                COMPREPLY=( $(compgen -W "age sops restic --force" -- "$cur") )
            elif [[ "${{COMP_WORDS[2]}}" == "teardown" ]]; then
                COMPREPLY=( $(compgen -W "-y --yes" -- "$cur") )
            fi
            ;;
        dryrun)
            if [[ ${{COMP_CWORD}} -eq 2 ]]; then
                local svcs
                svcs=$(find "$repo_dir/units" -name '*.container' -exec basename {{}} .container \\; 2>/dev/null)
                COMPREPLY=( $(compgen -W "$svcs --errors" -- "$cur") )
            fi
            ;;
        status)
            COMPREPLY=( $(compgen -W "-a --all" -- "$cur") )
            ;;
        start|stop|restart|logs|shell|exec)
            if [[ ${{COMP_CWORD}} -eq 2 ]]; then
                local svcs
                svcs=$(find "$repo_dir/units" -name '*.container' -exec basename {{}} .container \\; 2>/dev/null)
                [[ "${{COMP_WORDS[1]}}" == "logs" ]] && svcs="$svcs quadlets-backup quadlets-backup-verify"
                COMPREPLY=( $(compgen -W "$svcs" -- "$cur") )
            elif [[ "${{COMP_WORDS[1]}}" == "logs" ]]; then
                COMPREPLY=( $(compgen -W "-n --lines --no-follow" -- "$cur") )
            fi
            ;;
        secrets)
            if [[ ${{COMP_CWORD}} -eq 2 ]]; then
                COMPREPLY=( $(compgen -W "sync encrypt decrypt add audit diff edit" -- "$cur") )
            elif [[ "${{COMP_WORDS[2]}}" == "encrypt" || "${{COMP_WORDS[2]}}" == "decrypt" ]]; then
                COMPREPLY=( $(compgen -W "--force" -- "$cur") )
            elif [[ "${{COMP_WORDS[2]}}" == "add" ]]; then
                if [[ "$cur" == -* ]]; then
                    COMPREPLY=( $(compgen -W "--force" -- "$cur") )
                else
                    COMPREPLY=( $(compgen -f -- "$cur") )
                fi
            elif [[ "${{COMP_WORDS[2]}}" == "diff" || "${{COMP_WORDS[2]}}" == "edit" ]]; then
                COMPREPLY=( $(compgen -f -- "$cur") )
            fi
            ;;
        backup)
            if [[ ${{COMP_CWORD}} -eq 2 ]]; then
                COMPREPLY=( $(compgen -W "run list verify repos targets inspect export schedule restore dump cleanup" -- "$cur") )
                return 0
            fi
            if [[ "${{COMP_WORDS[COMP_CWORD-1]}}" == "--repo" ]]; then
                local repos
                repos=$(find "$repo_dir/backups/repo" -maxdepth 1 \\( -name '*.env' -o -name '*.env.local' \\) -exec basename {{}} \\; 2>/dev/null | sed -e 's/\\.env\\.local$//' -e 's/\\.env$//')
                COMPREPLY=( $(compgen -W "$repos" -- "$cur") )
                return 0
            fi
            case "${{COMP_WORDS[2]}}" in
                run|dump) COMPREPLY=( $(compgen -W "--repo --start-stopped" -- "$cur") ) ;;
                list|verify) COMPREPLY=( $(compgen -W "--repo" -- "$cur") ) ;;
                inspect) COMPREPLY=( $(compgen -W "--repo --snapshot" -- "$cur") ) ;;
                export) COMPREPLY=( $(compgen -W "--live --repo --snapshot --target -o --output --start-stopped -f --force" -- "$cur") ) ;;
                schedule) COMPREPLY=( $(compgen -W "--no-start --disable" -- "$cur") ) ;;
                restore) COMPREPLY=( $(compgen -W "--repo --snapshot --target --dry-run --yes" -- "$cur") ) ;;
            esac
            ;;
        restore)
            if [[ "${{COMP_WORDS[COMP_CWORD-1]}}" == "--repo" ]]; then
                local repos
                repos=$(find "$repo_dir/backups/repo" -maxdepth 1 \\( -name '*.env' -o -name '*.env.local' \\) -exec basename {{}} \\; 2>/dev/null | sed -e 's/\\.env\\.local$//' -e 's/\\.env$//')
                COMPREPLY=( $(compgen -W "$repos" -- "$cur") )
            else
                COMPREPLY=( $(compgen -W "--repo --snapshot --target --dry-run --yes" -- "$cur") )
            fi
            ;;
        self-update)
            COMPREPLY=( $(compgen -W "--version --force --commit -y --yes" -- "$cur") )
            ;;
    esac
}}
complete -F _quadlets_complete quadlets
"""
    comp_path.write_text(script, encoding="utf-8")
    print(f"==> Installed bash completion: {comp_path}")


def setup_local_backup_repo() -> None:
    default_path = str(_common.xdg_data_home() / "quadlets-backups" / "restic-local")
    repo_path = _common.prompt_read("Local restic repository path", default_path)
    repo_pass = _common.prompt_read(
        "Restic repository password (leave blank to auto-generate)"
    )
    if not repo_pass:
        repo_pass = py_secrets.token_hex(24)
        print(
            "    Generated random restic password (saved in backups/repo/local.env.local)."
        )
    _common.BACKUPS_REPO_DIR.mkdir(parents=True, exist_ok=True)
    Path(repo_path).mkdir(parents=True, exist_ok=True)
    local_env = _common.BACKUPS_REPO_DIR / "local.env.local"
    local_env.write_text(
        f"# Local host-only restic repository (gitignored)\n"
        f"RESTIC_REPOSITORY={repo_path}\n"
        f"RESTIC_PASSWORD={repo_pass}\n",
        encoding="utf-8",
    )
    local_env.chmod(0o600)
    print("==> Created backups/repo/local.env.local (chmod 600).")


def ensure_gitignore_entry(entry: str) -> None:
    """Ensure `entry` is in .gitignore outside the `# Secrets` section."""
    gi = _common.GITIGNORE_FILE
    if not gi.is_file():
        gi.write_text(f"{entry}\n", encoding="utf-8")
        return
    lines = gi.read_text(encoding="utf-8").splitlines()
    if entry in lines:
        return
    for idx, line in enumerate(lines):
        if line.strip().lower().startswith("# secrets"):
            lines.insert(idx, entry)
            lines.insert(idx + 1, "")
            gi.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return
    with gi.open("a", encoding="utf-8") as fh:
        fh.write(f"{entry}\n")


def scaffold_base_files() -> None:
    (_common.UNITS_DIR / "container.d").mkdir(parents=True, exist_ok=True)

    scaffolds = (
        (_common.UNITS_DIR / "container.d" / "target.conf", TARGET_CONF_TEMPLATE),
        (_common.GITIGNORE_FILE, GITIGNORE_TEMPLATE),
    )
    for path, content in scaffolds:
        if not path.exists():
            path.write_text(content, encoding="utf-8")
            print(f"==> Created {path.relative_to(_common.REPO_DIR)}")


def scaffold_env_file() -> None:
    if not _common.ENV_FILE.exists():
        _common.ENV_FILE.write_text(ENV_TEMPLATE, encoding="utf-8")
        _common.ENV_FILE.chmod(0o600)
        print("==> Created .env (chmod 600)")


def scaffold_backups_example() -> None:
    _common.BACKUPS_REPO_DIR.mkdir(parents=True, exist_ok=True)
    example = _common.BACKUPS_REPO_DIR / "repo.env.example"
    if not example.exists():
        example.write_text(REPO_ENV_EXAMPLE_TEMPLATE, encoding="utf-8")
        print(f"==> Created {example.relative_to(_common.REPO_DIR)}")


def check_and_enable_linger() -> None:
    user = getpass.getuser()
    print("==> Checking user lingering status...")
    res = _common.run(
        ["loginctl", "show-user", user, "--property=Linger"],
        capture=True,
        check=False,
    )
    out = (res.stdout or b"").decode("utf-8", errors="replace").strip()
    if out == "Linger=yes":
        print("User lingering is already enabled.")
        return
    print(
        "User lingering is disabled. Attempting to enable (required for 24/7 background containers)..."
    )
    enable_res = _common.run(["loginctl", "enable-linger", user], check=False)
    if enable_res.returncode == 0:
        print("Successfully enabled user lingering.")
    else:
        print(
            f"WARN: Could not enable lingering automatically. Run: sudo loginctl enable-linger {user}"
        )


def setup_sops_and_age() -> None:
    age_keygen_bin = _common.find_binary("age-keygen")
    if not age_keygen_bin and _common.prompt_confirm(
        "age is not installed. Install age and age-keygen now?", default=True
    ):
        install_tools(["age"])
        age_keygen_bin = _common.find_binary("age-keygen")

    if not _common.find_binary("sops") and _common.prompt_confirm(
        "sops is not installed. Install sops now?", default=True
    ):
        install_tools(["sops"])

    age_keys = _common.age_keys_file()
    age_pub = ""
    if age_keys.is_file():
        m = re.search(r"age1[a-z0-9]+", age_keys.read_text(encoding="utf-8"))
        if m:
            age_pub = m.group(0)
            print(f"==> Found existing age public key: {age_pub}")
    elif age_keygen_bin:
        if _common.prompt_confirm(
            f"No age key found at {age_keys}. Generate one now?", default=True
        ):
            age_keys.parent.mkdir(parents=True, exist_ok=True)
            _common.run([str(age_keygen_bin), "-o", str(age_keys)], capture=True)
            age_keys.chmod(0o600)
            m = re.search(r"age1[a-z0-9]+", age_keys.read_text(encoding="utf-8"))
            if m:
                age_pub = m.group(0)
            print(f"==> Generated age key at {age_keys} (public key: {age_pub})")
            print(
                f"    IMPORTANT: Back up {age_keys} safely (password manager / offline backup)!"
            )
    else:
        print(f"Note: age-keygen is not installed and {age_keys} does not exist.")
        age_pub = _common.prompt_read(
            "Paste an existing age1... public key (or leave blank to skip .sops.yaml)"
        )

    if _common.SECRETS_DIR.is_dir() and not _common.SOPS_CONFIG.is_file() and age_pub:
        _common.SOPS_CONFIG.write_text(
            f"creation_rules:\n  - age: >-\n      {age_pub}\n",
            encoding="utf-8",
        )
        print("==> Created secrets/.sops.yaml")


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------


def cmd_setup_tools(args: argparse.Namespace) -> int:
    selected = args.tools if args.tools else list(ALL_TOOLS)
    install_tools(selected, force=args.force)
    return 0


def cmd_setup_link(_args: argparse.Namespace) -> int:
    link_quadlets(reload_systemd=True)
    return 0


def cmd_setup_completion(_args: argparse.Namespace) -> int:
    install_completion()
    return 0


def cmd_setup_teardown(args: argparse.Namespace) -> int:
    print(f"==> Quadlets Teardown Plan ({_common.REPO_DIR}):")
    print("  - Services:   stop quadlets.target (unmanaged Quadlets untouched)")
    print(
        "  - Backups:    disable & remove backup/verify timers and auto-update drop-ins"
    )
    print(
        "  - Systemd:    remove quadlets/ & quadlets.target symlinks and reload systemd"
    )
    print(
        "  - CLI:        remove ~/.local/bin symlinks pointing into manager/bin/ & bash completion"
    )
    print(
        "  - Preserved:  volumes, container data, Podman secrets, age keys, tool binaries, repo files"
    )

    if not args.yes:
        if not sys.stdin.isatty():
            raise _common.CLIError(
                "Non-interactive session detected. Pass -y/--yes to run 'quadlets setup teardown' without confirmation."
            )
        if not _common.prompt_confirm("Proceed with teardown?", default=False):
            print("Aborted.")
            return 0

    print("\n==> Stopping managed containers (quadlets.target)...")
    _common.run(["systemctl", "--user", "stop", "quadlets.target"], check=False)

    print("==> Disabling and removing backup timers...")
    try:
        _backup.main(["schedule", "--disable"])
    except SystemExit:
        pass

    sdir = _common.systemd_containers_dir()
    link_path = _common.systemd_link()
    # LEGACY: Remove old top-level symlink (~/.config/containers/systemd -> units).
    if sdir.is_symlink():
        sdir.unlink()
        print(f"==> Removed {sdir}")
    elif link_path.is_symlink():
        link_path.unlink()
        print(f"==> Removed {link_path}")
        try:
            sdir.rmdir()
        except OSError:
            pass

    _common.run(["systemctl", "--user", "disable", "quadlets.target"], check=False)
    target_link = _common.systemd_user_dir() / "quadlets.target"
    if target_link.is_symlink():
        target_link.unlink()
        print(f"==> Removed {target_link}")

    bin_dir = _common.bin_install_dir()
    resolved_bin_dir = _common.BIN_DIR.resolve()
    for src in _common.public_bin_files():
        dst = bin_dir / src.name
        if dst.is_symlink() and dst.resolve().parent == resolved_bin_dir:
            dst.unlink()
            print(f"==> Removed CLI symlink: {dst}")

    comp_path = _common.completion_file()
    if comp_path.is_file() or comp_path.is_symlink():
        comp_path.unlink()
        print(f"==> Removed bash completion: {comp_path}")

    _common.run(["systemctl", "--user", "daemon-reload"])
    print(
        "\n==> Teardown complete! Re-attach anytime with: ./manager/bin/quadlets setup all"
    )
    return 0


def pending_tools(
    tools: Sequence[str] = ALL_TOOLS, *, force: bool = False
) -> list[str]:
    """Return pinned tools from `tools` that are missing or below their pinned version."""
    if force:
        return list(tools)
    bin_dir = _common.bin_install_dir()
    needed: list[str] = []
    for tool in tools:
        ver = _common.pinned_tool_version(tool)
        check_bins = ("age", "age-keygen") if tool == "age" else (tool,)
        all_present = all(
            (bin_dir / b).is_file() and os.access(bin_dir / b, os.X_OK)
            for b in check_bins
        )
        if not (all_present and binary_matches_version(bin_dir / tool, ver)):
            needed.append(tool)
    return needed


def env_has_placeholder_sentinel() -> bool:
    if not _common.ENV_FILE.is_file():
        return False
    sentinel: str | None = None
    for raw_line in _common.ENV_FILE.read_text(encoding="utf-8").splitlines():
        s = raw_line.strip()
        if s.startswith("SECRET_CONFIGURED="):
            sentinel = s.split("=", 1)[1].strip()
    return sentinel == "0"


def print_setup_plan(args: argparse.Namespace) -> None:
    print(f"==> Quadlets Setup Plan ({_common.REPO_DIR}):")
    req_tools = _common.required_tools()
    if args.no_tools:
        print("  - Tools:     skip (--no-tools)")
    elif not req_tools:
        print("  - Tools:     none required by this repo")
    else:
        to_install = pending_tools(req_tools, force=args.force)
        if to_install:
            verb = "reinstall" if args.force else "install/update"
            print(f"  - Tools:     {verb} {', '.join(to_install)}")
        else:
            print(
                f"  - Tools:     all required tools up to date ({', '.join(req_tools)})"
            )

    print(
        "  - Systemd:   enable lingering, link units/ & quadlets.target, enable podman-auto-update.timer"
    )
    print(
        "  - CLI:       link manager/bin/* into ~/.local/bin and install bash completion"
    )

    if not _common.repo_uses_secrets():
        print("  - Secrets:   not used by this repo")
    elif _common.SECRETS_DIR.is_dir() and not _common.ENV_FILE.is_file():
        print(
            "  - Secrets:   restore missing files from secrets/ and sync .env to Podman"
        )
    elif env_has_placeholder_sentinel():
        print("  - Secrets:   skip sync (.env still has SECRET_CONFIGURED=0)")
    elif _common.ENV_FILE.is_file():
        print("  - Secrets:   sync .env to Podman vault")
    else:
        print("  - Secrets:   skip (.env not present)")

    if not _common.repo_uses_backups():
        print("  - Backups:   not used (no backup targets)")
    elif _common.has_configured_backup_repos():
        if args.start:
            print("  - Backups:   schedule & start database backup & verify timers")
        else:
            print(
                "  - Backups:   enable database backup & verify timers (not started until --start or 'quadlets backup schedule')"
            )
    else:
        print("  - Backups:   no repos configured in backups/repo/")

    if args.start:
        print("  - Services:  start quadlets.target")


def run_setup_all(args: argparse.Namespace) -> list[str] | None:
    """Execute full host provisioning; return pending action notes, or None if aborted."""
    if not shutil.which("systemctl"):
        raise _common.CLIError(
            "systemctl is not available. Systemd is required for Quadlets."
        )
    if not shutil.which("podman"):
        raise _common.CLIError("podman is not installed. Please install podman first.")

    if _common.SECRETS_DIR.is_symlink() and not _common.SECRETS_DIR.is_dir():
        broken_target = os.readlink(_common.SECRETS_DIR)
        raise _common.CLIError(
            f"secrets symlink is broken: {_common.SECRETS_DIR} -> {broken_target}\n"
            f"       Clone/restore your private secrets repo to '{broken_target}' or update the symlink, then re-run."
        )

    print_setup_plan(args)
    if not args.yes:
        if not sys.stdin.isatty():
            raise _common.CLIError(
                "Non-interactive session detected. Pass -y/--yes to run 'quadlets setup all' without confirmation."
            )
        if not _common.prompt_confirm("Proceed with setup?", default=False):
            print("Aborted.")
            return None

    pending: list[str] = []
    print(f"\n==> Configuring Podman Quadlets from: {_common.REPO_DIR}")

    req_tools = _common.required_tools()
    if not args.no_tools and req_tools:
        install_tools(req_tools, force=args.force)

    check_and_enable_linger()

    if (_common.REPO_DIR / ".gitmodules").is_file() and shutil.which("git"):
        print("==> Ensuring Git submodules are initialized...")
        _common.run(
            ["git", "submodule", "update", "--init", "--recursive"],
            cwd=_common.REPO_DIR,
            check=False,
        )

    secrets_ready = True
    if _common.SECRETS_DIR.is_dir() and not _common.ENV_FILE.is_file():
        restored = _secrets.restore_missing_secrets()
        if not restored:
            secrets_ready = False
            pending.append(
                f"Encrypted secrets were not restored (restore {_common.age_keys_file()}, "
                "then run: quadlets secrets decrypt)"
            )

    if _common.ENV_FILE.is_file():
        if env_has_placeholder_sentinel():
            secrets_ready = False
            print(
                f"{_common.YELLOW}WARN:{_common.RESET} Skipping Podman secret sync (.env has SECRET_CONFIGURED=0)."
            )
            pending.append(
                ".env still has SECRET_CONFIGURED=0 (Podman secret sync skipped). "
                "Edit it and sync + encrypt with: quadlets secrets edit "
                "(or manually: quadlets secrets sync && quadlets secrets add .env)"
            )
        else:
            _secrets.sync_env_to_podman(list_secrets=False)

    link_quadlets(reload_systemd=True)

    auto_upd = _common.run(
        ["systemctl", "--user", "list-unit-files", "podman-auto-update.timer"],
        capture=True,
        check=False,
    )
    if b"podman-auto-update.timer" in (auto_upd.stdout or b""):
        print("==> Enabling podman-auto-update.timer...")
        _common.run(
            ["systemctl", "--user", "enable", "--now", "podman-auto-update.timer"],
            check=False,
        )

    install_completion()

    bin_dir = _common.bin_install_dir()
    if str(bin_dir) not in os.environ.get("PATH", "").split(os.pathsep):
        pending.append(
            f"{bin_dir} is not in PATH yet. Run 'export PATH=\"{bin_dir}:$PATH\"' "
            "or open a new login shell to invoke 'quadlets' directly."
        )

    if _common.repo_uses_backups():
        if not _common.has_configured_backup_repos():
            print(
                "==> No backup repositories configured in backups/repo/ (note: *.env.local is gitignored)."
            )
            if sys.stdin.isatty() and _common.prompt_confirm(
                "Configure a local restic backup repo (backups/repo/local.env.local) now?",
                default=False,
            ):
                setup_local_backup_repo()

        if _common.find_binary("restic") and _common.has_configured_backup_repos():
            schedule_args = ["schedule"] if args.start else ["schedule", "--no-start"]
            print("==> Scheduling database backup timers...")
            try:
                _backup.main(schedule_args)
            except SystemExit:
                pass
            if not args.start:
                active_res = _common.run(
                    ["systemctl", "--user", "is-active", "quadlets-backup.timer"],
                    capture=True,
                    check=False,
                )
                if active_res.returncode != 0:
                    pending.append(
                        "Backup timers are enabled but not started yet. "
                        "Once your database services are running, start them with: quadlets backup schedule"
                    )

    if args.start:
        if not secrets_ready:
            print(
                f"{_common.YELLOW}WARN:{_common.RESET} Skipping 'quadlets start' because secrets are not configured yet."
            )
            pending.append("Start services once secrets are ready: quadlets start")
        else:
            print("==> Starting containers (quadlets.target)...")
            _common.run(["systemctl", "--user", "start", "quadlets.target"])

    return pending


def cmd_setup_all(args: argparse.Namespace) -> int:
    pending = run_setup_all(args)
    if pending is None:
        return 0

    print("\n==> Provisioning complete!")
    if pending:
        print(f"{_common.YELLOW}Pending actions:{_common.RESET}")
        for note in pending:
            print(f"  - {note}")
    print("Helpful commands:")
    print("  quadlets doctor    # Verify symlinks, tools, secrets, and timers")
    print("  quadlets start     # Start all containers (quadlets.target)")
    print("  quadlets status    # Check systemd units and running containers")
    return 0


def cmd_init(_args: argparse.Namespace) -> int:
    print(f"==> Initializing Podman Quadlets repository in: {_common.REPO_DIR}")

    if shutil.which("git") and not _common.is_git_repo():
        print("==> Initializing new git repository...")
        _common.run(["git", "init"], cwd=_common.REPO_DIR)

    scaffold_base_files()

    print("\n==> Secrets strategy")
    if _common.SECRETS_DIR.is_symlink() and not _common.SECRETS_DIR.is_dir():
        raw_target = os.readlink(_common.SECRETS_DIR)
        resolved_target = Path(raw_target).expanduser()
        if not resolved_target.is_absolute():
            resolved_target = (_common.REPO_DIR / resolved_target).resolve()
        print(
            f"{_common.YELLOW}WARN:{_common.RESET} secrets is a broken symlink -> {raw_target} (missing: {resolved_target})"
        )
        print(
            f"      Clone your existing secrets repo to '{resolved_target}', or create a new empty directory now."
        )
        if _common.prompt_confirm(
            f"Create empty target directory '{resolved_target}' now?", default=True
        ):
            resolved_target.mkdir(parents=True, exist_ok=True)
            print(f"==> Created {resolved_target}")
    elif _common.SECRETS_DIR.exists():
        print("    secrets/ already exists.")
    else:
        print("  1) Committed secrets/ folder in this repo (best for private repos)")
        print("  2) Symlink secrets -> external private repo/folder")
        print("  3) Git submodule at secrets/")
        print("  4) Skip (no secrets needed)")
        choice = _common.prompt_read("Choose secrets strategy [1-4]", "1")
        if choice == "1":
            _common.SECRETS_DIR.mkdir(parents=True, exist_ok=True)
            print("==> Created secrets/ directory.")
        elif choice == "2":
            target_dir = _common.prompt_read(
                "Path to external private secrets directory (e.g. ../my-secrets)"
            )
            if target_dir:
                resolved_target = Path(target_dir).expanduser()
                if not resolved_target.is_absolute():
                    resolved_target = (_common.REPO_DIR / resolved_target).resolve()
                resolved_target.mkdir(parents=True, exist_ok=True)
                _common.SECRETS_DIR.symlink_to(target_dir)
                ensure_gitignore_entry("/secrets")
                print(
                    f"==> Linked secrets -> {target_dir} and added /secrets to .gitignore."
                )
            else:
                print("    No path entered; skipping secrets setup.")
        elif choice == "3":
            sub_url = _common.prompt_read("Private secrets git repository URL")
            if sub_url:
                _common.run(
                    ["git", "submodule", "add", sub_url, "secrets"],
                    cwd=_common.REPO_DIR,
                )
                print("==> Added private secrets submodule at secrets/.")
            else:
                print("    No URL entered; skipping secrets setup.")
        else:
            print("    Skipping secrets setup.")

    if _common.SECRETS_DIR.is_dir():
        scaffold_env_file()
        setup_sops_and_age()

    print("\n==> Backup strategy")
    if _common.has_configured_backup_repos():
        print("    Backup repository config already present in backups/repo/.")
    elif _common.prompt_confirm(
        "Set up automated database backups (Postgres/Valkey via restic)?",
        default=False,
    ):
        scaffold_backups_example()
        if not _common.find_binary("restic") and _common.prompt_confirm(
            "restic is not installed. Install restic now?", default=True
        ):
            install_tools(["restic"])
        if _common.prompt_confirm(
            "Set up a local restic backup repo (backups/repo/local.env.local, gitignored)?",
            default=True,
        ):
            setup_local_backup_repo()
        print(
            "    Tip: For remote backups, copy backups/repo/repo.env.example to "
            "backups/repo/remote.env and run: quadlets secrets add backups/repo/remote.env"
        )
    else:
        print("    Skipping backup setup.")

    ran_setup = False
    pending: list[str] = []
    if shutil.which("systemctl") and shutil.which("podman"):
        print("\n==> Host setup")
        if _common.prompt_confirm(
            "Run host setup now (link CLI, units, completion, timers)?", default=True
        ):
            result = run_setup_all(
                argparse.Namespace(start=False, no_tools=True, force=False, yes=True)
            )
            if result is not None:
                pending = result
                ran_setup = True

    print("\n==> Initialization complete!")
    if pending:
        print(f"{_common.YELLOW}Pending actions:{_common.RESET}")
        for note in pending:
            print(f"  - {note}")
    print("Next steps:")
    step = 1
    if not ran_setup:
        print(f"  {step}. Wire up this host with: ./manager/bin/quadlets setup all")
        step += 1
        if env_has_placeholder_sentinel():
            print(
                f"  {step}. Edit .env (set SECRET_CONFIGURED=1 or remove that line) and sync + encrypt:"
            )
            print(
                "       quadlets secrets edit      # opens .env, syncs to Podman, and encrypts"
            )
            print(
                "     (or manually: quadlets secrets sync && quadlets secrets add .env)"
            )
            step += 1
    print(
        f"  {step}. Add your Quadlet units under units/ and validate with: quadlets dryrun --errors"
    )
    step += 1
    print(f"  {step}. Verify everything with: quadlets doctor")
    return 0
