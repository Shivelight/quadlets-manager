"""Self-update from GitHub Releases and periodic update checker."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import _common
import _setup


def update_cache_path() -> Path:
    return _common.xdg_cache_home() / "quadlets" / "update-check.json"


def load_update_cache(cache_path: Path) -> dict[str, dict[str, object]]:
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_update_cache(cache_path: Path, data: dict[str, dict[str, object]]) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def query_latest_release_version(
    *, timeout: float = _common.UPDATE_CHECK_TIMEOUT_SECS
) -> str | None:
    """Resolve the latest GitHub Release tag via /releases/latest redirect (no API rate limit)."""
    url = f"https://github.com/{_common.MANAGER_REPO_SLUG}/releases/latest"
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "quadlets"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            final_url = resp.geturl()
    except (urllib.error.URLError, OSError, ValueError):
        return None
    m = re.search(r"/releases/tag/v?(\d+\.\d+\.\d+)(?:[/?#]|$)", final_url)
    return m.group(1) if m else None


def download_and_extract_release(version: str, stage_dir: Path) -> None:
    clean_ver = version.lstrip("v")
    tag = f"v{clean_ver}"
    tarball_name = f"quadlets-manager-{tag}.tar.gz"
    base = _common.RELEASES_BASE_URL.rstrip("/")

    tarball_url = f"{base}/{tag}/{tarball_name}"
    checksums_url = f"{base}/{tag}/SHA256SUMS"

    print(f"==> Downloading {tarball_name} and SHA256SUMS...")
    tarball_bytes = _common.fetch_bytes(tarball_url)
    checksums_bytes = _common.fetch_bytes(checksums_url)
    _common.verify_sha256_sums(
        checksums_bytes.decode("utf-8", errors="replace"), tarball_name, tarball_bytes
    )
    print("    Checksum verified.")

    tarball_path = stage_dir.parent / tarball_name
    tarball_path.write_bytes(tarball_bytes)
    stage_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tarball_path, "r:gz") as tf:
        for member in tf.getmembers():
            member_path = Path(member.name)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise _common.CLIError(
                    f"Unsafe path in release archive: {member.name!r}"
                )
        tf.extractall(stage_dir, filter="data")


def replace_directory_contents(src_dir: Path, dst_dir: Path) -> None:
    for child in list(dst_dir.iterdir()):
        if child.name == "__pycache__":
            shutil.rmtree(child, ignore_errors=True)
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    for child in src_dir.iterdir():
        target = dst_dir / child.name
        if child.is_dir() and not child.is_symlink():
            shutil.copytree(child, target, symlinks=True)
        else:
            shutil.copy2(child, target, follow_symlinks=False)


def maybe_check_for_updates() -> None:
    if os.environ.get("QUADLETS_NO_UPDATE_CHECK") == "1":
        return
    if not sys.stderr.isatty():
        return

    if (_common.MANAGER_DIR / "release.sh").is_file():
        # Source repository; skip update notices.
        return

    local_ver = _common.get_local_version()
    local_tuple = _common.parse_semver(local_ver)
    if not local_tuple:
        return

    cpath = update_cache_path()
    current_ts = time.time()
    cache = load_update_cache(cpath)
    raw_entry = cache.get(_common.MANAGER_REPO_SLUG)
    entry: dict[str, object] = raw_entry if isinstance(raw_entry, dict) else {}
    last_checked = entry.get("last_checked")
    cached_remote = entry.get("latest_version")

    remote_ver: str | None = None
    if (
        isinstance(last_checked, (int, float))
        and (current_ts - float(last_checked)) < _common.UPDATE_CHECK_INTERVAL
        and isinstance(cached_remote, str)
    ):
        remote_ver = cached_remote
    else:
        remote_ver = query_latest_release_version()
        if remote_ver:
            cache[_common.MANAGER_REPO_SLUG] = {
                "last_checked": current_ts,
                "latest_version": remote_ver,
            }
            save_update_cache(cpath, cache)

    remote_tuple = _common.parse_semver(remote_ver) if remote_ver else None
    if remote_ver and remote_tuple and remote_tuple > local_tuple:
        print(
            f"{_common.YELLOW}Notice:{_common.RESET} quadlets-manager update available "
            f"(v{local_ver} -> v{remote_ver}). Run 'quadlets self-update' to update.",
            file=sys.stderr,
        )


def extract_changelog_between(changelog_text: str, from_ver: str, to_ver: str) -> str:
    """Return markdown sections from CHANGELOG.md covering from_ver -> to_ver."""
    from_tuple = _common.parse_semver(from_ver)
    to_tuple = _common.parse_semver(to_ver)
    if not to_tuple:
        return ""

    sections: list[tuple[tuple[int, int, int], str]] = []
    current_ver: tuple[int, int, int] | None = None
    current_lines: list[str] = []
    heading_re = re.compile(r"^##\s+\[?v?(\d+\.\d+\.\d+)\]?(?:\s|$)")

    for line in changelog_text.splitlines():
        if line.startswith("## "):
            if current_ver is not None:
                sections.append((current_ver, "\n".join(current_lines).strip()))
            m = heading_re.match(line)
            if m:
                current_ver = _common.parse_semver(m.group(1))
                current_lines = [line]
            else:
                current_ver = None
                current_lines = []
        elif current_ver is not None:
            current_lines.append(line)
    if current_ver is not None:
        sections.append((current_ver, "\n".join(current_lines).strip()))

    if from_tuple and to_tuple > from_tuple:
        selected = [body for ver, body in sections if from_tuple < ver <= to_tuple]
    else:
        selected = [body for ver, body in sections if ver == to_tuple]
    return "\n\n".join(s for s in selected if s)


def cmd_self_update(args: argparse.Namespace) -> int:
    if (_common.MANAGER_DIR / "release.sh").is_file() and not args.force:
        raise _common.CLIError(
            "This looks like the manager source repository (manager/release.sh exists). "
            "Use --force to overwrite anyway."
        )

    in_git_repo = _common.is_git_repo()
    prefix = _common.MANAGER_DIR.relative_to(_common.REPO_DIR).as_posix()
    if in_git_repo and not args.force:
        status = _common.run(
            ["git", "status", "--porcelain", "--", prefix],
            cwd=_common.REPO_DIR,
            capture=True,
        )
        if (status.stdout or b"").strip():
            raise _common.CLIError(
                f"{prefix}/ has uncommitted changes. Commit, stash, or pass --force."
            )

    local_ver = _common.get_local_version()
    if args.version:
        target_ver = args.version.strip().lstrip("v")
        if not _common.parse_semver(target_ver):
            raise _common.CLIError(
                f"Invalid version '{args.version}'. Expected SemVer like 0.2.0 or v0.2.0."
            )
    else:
        resolved = query_latest_release_version(timeout=15.0)
        if not resolved:
            raise _common.CLIError(
                f"Could not determine latest release for {_common.MANAGER_REPO_SLUG}. "
                "Check network access or pass --version vX.Y.Z."
            )
        target_ver = resolved

    if target_ver == local_ver and not args.force:
        print(f"Already up to date (v{local_ver}).")
        return 0

    with tempfile.TemporaryDirectory() as tmp_str:
        stage_dir = Path(tmp_str) / "extracted"
        download_and_extract_release(target_ver, stage_dir)

        changelog_file = stage_dir / "CHANGELOG.md"
        if changelog_file.is_file():
            notes = extract_changelog_between(
                changelog_file.read_text(encoding="utf-8", errors="replace"),
                local_ver,
                target_ver,
            )
            if notes:
                print(f"\n==> Changelog (v{local_ver} -> v{target_ver}):")
                print(notes)
                print()

        if not args.yes:
            if not sys.stdin.isatty():
                raise _common.CLIError(
                    "Non-interactive session detected. Pass -y/--yes to run 'quadlets self-update' without confirmation."
                )
            if not _common.prompt_confirm(
                f"Update {prefix}/ from v{local_ver} to v{target_ver}?",
                default=True,
            ):
                print("Aborted.")
                return 0

        replace_directory_contents(stage_dir, _common.MANAGER_DIR)

    _setup.link_bins()
    _setup.install_completion()

    cpath = update_cache_path()
    cache = load_update_cache(cpath)
    cache[_common.MANAGER_REPO_SLUG] = {
        "last_checked": time.time(),
        "latest_version": target_ver,
    }
    save_update_cache(cpath, cache)

    if args.commit and not in_git_repo:
        raise _common.CLIError(
            f"--commit requested, but {_common.REPO_DIR} is not a git repository."
        )

    should_commit = args.commit
    if not should_commit and in_git_repo and not args.yes and sys.stdin.isatty():
        should_commit = _common.prompt_confirm(
            f"Commit updated {prefix}/ to git now?", default=False
        )

    if should_commit:
        _common.run(["git", "add", "-A", "--", prefix], cwd=_common.REPO_DIR)
        _common.run(
            ["git", "commit", "-m", f"Update quadlets-manager to v{target_ver}"],
            cwd=_common.REPO_DIR,
        )
        print(f"Updated {prefix}/ to v{target_ver} and committed.")
    else:
        print(f"Updated {prefix}/ to v{target_ver}.")
        if in_git_repo:
            print(f"Review changes with 'git diff {prefix}/' and commit when ready.")
    return 0
