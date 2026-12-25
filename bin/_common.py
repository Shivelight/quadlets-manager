"""Shared paths, constants, and utilities for quadlets-manager."""

from __future__ import annotations

import hashlib
import os
import platform
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Sequence
from pathlib import Path

BIN_DIR = Path(__file__).resolve().parent
MANAGER_DIR = BIN_DIR.parent
REPO_DIR = MANAGER_DIR.parent
UNITS_DIR = REPO_DIR / "units"
SECRETS_DIR = REPO_DIR / "secrets"
SOPS_CONFIG = SECRETS_DIR / ".sops.yaml"
ENV_FILE = REPO_DIR / ".env"
GITIGNORE_FILE = REPO_DIR / ".gitignore"
VERSION_FILE = MANAGER_DIR / "VERSION"
SYSTEMD_SRC_DIR = MANAGER_DIR / "systemd"
BACKUPS_REPO_DIR = REPO_DIR / "backups" / "repo"
BACKUPS_TARGETS_DIR = REPO_DIR / "backups" / "targets.d"

MANAGER_REPO_SLUG = "Shivelight/quadlets-manager"
RELEASES_BASE_URL = f"https://github.com/{MANAGER_REPO_SLUG}/releases/download"
UPDATE_CHECK_INTERVAL = 7 * 24 * 60 * 60  # 7 days
UPDATE_CHECK_TIMEOUT_SECS = 2.5

MIN_PODMAN_VERSION = (5, 0, 0)
MIN_PYTHON_VERSION = (3, 12, 0)
AGE_VERSION = "1.4.0"
SOPS_VERSION = "3.13.3"
RESTIC_VERSION = "0.20.0"

RED = "\033[31m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
BLUE_BOLD = "\033[1;34m"
CYAN = "\033[36m"
RESET = "\033[0m"


class CLIError(RuntimeError):
    """Expected operational error shown cleanly without a traceback."""


def xdg_config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))


def xdg_data_home() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))


def xdg_cache_home() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))


def bin_install_dir() -> Path:
    return Path(os.environ.get("QUADLETS_BIN_DIR") or (Path.home() / ".local" / "bin"))


def systemd_containers_dir() -> Path:
    return xdg_config_home() / "containers" / "systemd"


def systemd_link() -> Path:
    return systemd_containers_dir() / "quadlets"


def systemd_user_dir() -> Path:
    return xdg_config_home() / "systemd" / "user"


def completion_file() -> Path:
    return xdg_data_home() / "bash-completion" / "completions" / "quadlets"


def age_keys_file() -> Path:
    return xdg_config_home() / "sops" / "age" / "keys.txt"


def public_bin_files() -> list[Path]:
    """Return non-underscore executables under manager/bin/ to expose in ~/.local/bin."""
    if not BIN_DIR.is_dir():
        return []
    return [
        path
        for path in sorted(BIN_DIR.iterdir())
        if path.is_file()
        and not path.name.startswith("_")
        and not path.name.endswith(".py")
        and os.access(path, os.X_OK)
    ]


def pinned_tool_version(name: str) -> str:
    defaults = {
        "age": ("QUADLETS_AGE_VERSION", AGE_VERSION),
        "sops": ("QUADLETS_SOPS_VERSION", SOPS_VERSION),
        "restic": ("QUADLETS_RESTIC_VERSION", RESTIC_VERSION),
    }
    env_key, default_ver = defaults[name]
    return (os.environ.get(env_key) or default_ver).strip().lstrip("v")


def run(
    cmd: Sequence[str],
    *,
    cwd: Path | None = None,
    input_bytes: bytes | None = None,
    capture: bool = False,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    try:
        res = subprocess.run(
            cmd,
            cwd=cwd,
            input=input_bytes,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
            check=False,
        )
    except FileNotFoundError as exc:
        raise CLIError(f"Required command not found: {cmd[0]}") from exc
    if check and res.returncode != 0:
        detail = (res.stderr or b"").decode("utf-8", errors="replace").strip()
        suffix = f": {detail}" if detail else ""
        raise CLIError(
            f"Command failed (exit {res.returncode}): {' '.join(cmd)}{suffix}"
        )
    return res


def is_git_repo() -> bool:
    return bool(
        shutil.which("git")
        and run(
            ["git", "rev-parse", "--git-dir"],
            cwd=REPO_DIR,
            capture=True,
            check=False,
        ).returncode
        == 0
    )


def find_binary(name: str) -> Path | None:
    if found := shutil.which(name):
        return Path(found)
    candidate = bin_install_dir() / name
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return candidate
    return None


def find_quadlet_bin() -> str:
    if found := shutil.which("quadlet"):
        return found
    for base in (Path("/usr/libexec/podman"), Path("/usr/lib/podman")):
        candidate = base / "quadlet"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise CLIError(
        "quadlet binary not found in PATH, /usr/libexec/podman, or /usr/lib/podman."
    )


def find_sops() -> str:
    if found := find_binary("sops"):
        return str(found)
    raise CLIError("sops binary not found (run: quadlets setup tools sops).")


def normalize_service(name: str) -> str:
    return name if name.endswith(".service") else f"{name}.service"


def parse_semver(version: str) -> tuple[int, int, int] | None:
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", version.strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def extract_semver(text: str) -> tuple[int, int, int] | None:
    m = re.search(r"(?<![0-9.])v?(\d+)\.(\d+)\.(\d+)(?![0-9.])", text)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def get_local_version() -> str:
    if VERSION_FILE.is_file():
        val = (
            VERSION_FILE.read_text(encoding="utf-8", errors="replace")
            .strip()
            .lstrip("v")
        )
        if parse_semver(val):
            return val
    return "0.0.0"


def detect_arch() -> str:
    machine = platform.machine().lower()
    if machine in {"x86_64", "amd64"}:
        return "amd64"
    if machine in {"aarch64", "arm64"}:
        return "arm64"
    raise CLIError(f"Unsupported architecture: {machine}")


def fetch_bytes(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "quadlets"})
    try:
        with urllib.request.urlopen(req, timeout=60.0) as resp:
            return resp.read()
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise CLIError(f"Failed to download {url}: {exc}") from exc


def verify_sha256_sums(checksums_text: str, filename: str, data: bytes) -> None:
    expected: str | None = None
    for raw_line in checksums_text.splitlines():
        parts = raw_line.strip().split()
        if len(parts) >= 2 and parts[-1].lstrip("*") == filename:
            expected = parts[0].lower()
            break
    if not expected:
        raise CLIError(f"SHA256SUMS does not contain an entry for {filename}.")
    actual = hashlib.sha256(data).hexdigest().lower()
    if actual != expected:
        raise CLIError(
            f"Checksum mismatch for {filename} (expected {expected}, got {actual})."
        )


def has_configured_backup_repos() -> bool:
    if not BACKUPS_REPO_DIR.is_dir():
        return False
    return any(
        p.is_file()
        for pattern in ("*.env", "*.env.local")
        for p in BACKUPS_REPO_DIR.glob(pattern)
    )


def any_container_matches(pattern: str) -> bool:
    """Return True if any .container file under units/ contains a line matching pattern."""
    if not UNITS_DIR.is_dir():
        return False
    rx = re.compile(pattern)
    for path in UNITS_DIR.rglob("*.container"):
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if rx.match(line.strip()):
                return True
    return False


def repo_uses_secrets() -> bool:
    """Infer whether this repository uses secrets (.env, secrets/, or Secret= in units)."""
    return (
        SECRETS_DIR.exists()
        or SECRETS_DIR.is_symlink()
        or ENV_FILE.is_file()
        or any_container_matches(r"^Secret=")
    )


def repo_uses_backups() -> bool:
    """Infer whether this repository uses database backups (repos, targets.d, or backup.engine)."""
    if has_configured_backup_repos():
        return True
    if BACKUPS_TARGETS_DIR.is_dir() and any(BACKUPS_TARGETS_DIR.glob("*.json")):
        return True
    return any_container_matches(r"^Label=backup\.engine=")


def required_tools() -> list[str]:
    """Return the subset of pinned tools (age, sops, restic) needed by this repository."""
    tools: list[str] = []
    if repo_uses_secrets():
        tools.extend(["age", "sops"])
    if repo_uses_backups():
        tools.append("restic")
    return tools


def prompt_read(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    print(f"{prompt}{suffix}: ", end="", file=sys.stderr, flush=True)
    try:
        val = input().strip()
    except EOFError:
        val = ""
    return val or default


def prompt_confirm(prompt: str, *, default: bool = True) -> bool:
    hint = "Y/n" if default else "y/N"
    print(f"{prompt} [{hint}]: ", end="", file=sys.stderr, flush=True)
    try:
        ans = input().strip().lower()
    except EOFError:
        ans = ""
    if not ans:
        return default
    return ans.startswith("y")
