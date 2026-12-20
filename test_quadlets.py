#!/usr/bin/env python3
"""Unit tests for manager/quadlets (no live containers or remote network calls)."""

from __future__ import annotations

import argparse
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

MANAGER_DIR = Path(__file__).resolve().parent
QUADLETS_PATH = MANAGER_DIR / "quadlets"

_loader = importlib.machinery.SourceFileLoader("quadlets_cli", str(QUADLETS_PATH))
_spec = importlib.util.spec_from_loader("quadlets_cli", _loader)
assert _spec is not None
quadlets_cli = importlib.util.module_from_spec(_spec)
sys.modules["quadlets_cli"] = quadlets_cli
_loader.exec_module(quadlets_cli)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        check=True,
    )


def _init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test User")


def _build_release_dir(
    root: Path, version: str, files: dict[str, str]
) -> tuple[Path, str]:
    tag = f"v{version}"
    rel_dir = root / "releases" / tag
    rel_dir.mkdir(parents=True, exist_ok=True)
    stage = root / f"stage-{tag}"
    stage.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        p = stage / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    (stage / "VERSION").write_text(f"{version}\n", encoding="utf-8")

    tarball_name = f"quadlets-manager-{tag}.tar.gz"
    tarball_path = rel_dir / tarball_name
    with tarfile.open(tarball_path, "w:gz") as tf:
        for item in sorted(stage.rglob("*")):
            if item.is_file():
                tf.add(item, arcname=item.relative_to(stage).as_posix())
    digest = hashlib.sha256(tarball_path.read_bytes()).hexdigest()
    (rel_dir / "SHA256SUMS").write_text(f"{digest}  {tarball_name}\n", encoding="utf-8")
    return root / "releases", (root / "releases").as_uri()


class TestSecretsSymlinkAndAudit(unittest.TestCase):
    def test_tracked_secret_files_follows_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "public-repo"
            priv = root / "private-secrets"
            repo.mkdir()
            (priv / ".git").mkdir(parents=True)
            (priv / ".git" / "HEAD").write_text(
                "ref: refs/heads/main\n", encoding="utf-8"
            )
            (priv / ".sops.yaml").write_text("creation_rules: []\n", encoding="utf-8")
            (priv / ".env").write_text("enc\n", encoding="utf-8")
            (priv / "backups" / "repo").mkdir(parents=True)
            (priv / "backups" / "repo" / "remote.env").write_text(
                "enc\n", encoding="utf-8"
            )

            secrets_link = repo / "secrets"
            secrets_link.symlink_to(priv)

            with mock.patch.object(quadlets_cli, "SECRETS_DIR", secrets_link):
                found = quadlets_cli.tracked_secret_files()
            rels = [str(p.relative_to(secrets_link)) for p in found]
            self.assertEqual(rels, [".env", "backups/repo/remote.env"])

    def test_is_separate_secrets_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "public-repo"
            priv = root / "private-secrets"
            _init_git_repo(repo)
            _init_git_repo(priv)
            (repo / "secrets").symlink_to(priv)

            with (
                mock.patch.object(quadlets_cli, "SECRETS_DIR", repo / "secrets"),
                mock.patch.object(quadlets_cli, "REPO_DIR", repo),
            ):
                self.assertTrue(quadlets_cli.is_separate_secrets_repo())

            repo2 = root / "private-monorepo"
            _init_git_repo(repo2)
            (repo2 / "secrets").mkdir()
            with (
                mock.patch.object(quadlets_cli, "SECRETS_DIR", repo2 / "secrets"),
                mock.patch.object(quadlets_cli, "REPO_DIR", repo2),
            ):
                self.assertFalse(quadlets_cli.is_separate_secrets_repo())

    def test_audit_detects_broken_symlink_and_tracked_secret(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "public-repo"
            _init_git_repo(repo)
            (repo / ".gitignore").write_text("# Secrets\n/.env\n", encoding="utf-8")
            (repo / ".env").write_text("FOO=bar\n", encoding="utf-8")
            _git(repo, "add", "-f", ".env", ".gitignore")
            _git(repo, "commit", "-m", "accidental commit")
            (repo / "secrets").symlink_to(root / "does-not-exist")

            buf = io.StringIO()
            with (
                mock.patch.object(quadlets_cli, "REPO_DIR", repo),
                mock.patch.object(quadlets_cli, "SECRETS_DIR", repo / "secrets"),
                mock.patch.object(quadlets_cli, "GITIGNORE_FILE", repo / ".gitignore"),
                mock.patch.object(quadlets_cli, "find_sops", return_value="sops"),
                mock.patch.object(
                    quadlets_cli,
                    "discover_secret_section_files",
                    return_value=[".env"],
                ),
                redirect_stdout(buf),
            ):
                rc = quadlets_cli.cmd_secrets_audit(argparse.Namespace())

            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("[BROKEN SYMLINK]", out)
            self.assertIn("[TRACKED SECRET]", out)
            self.assertIn("git rm --cached .env", out)


class TestVersioningAndSelfUpdate(unittest.TestCase):
    def test_semver_parsing(self) -> None:
        self.assertEqual(quadlets_cli.parse_semver("v1.2.3"), (1, 2, 3))
        self.assertEqual(quadlets_cli.parse_semver("0.10.2"), (0, 10, 2))
        self.assertIsNone(quadlets_cli.parse_semver("not-a-version"))

    def test_checksum_verification_passes_and_rejects_mismatch(self) -> None:
        payload = b"hello release"
        good_digest = hashlib.sha256(payload).hexdigest()
        sums = f"{good_digest}  quadlets-manager-v0.2.0.tar.gz\n"
        quadlets_cli.verify_sha256_sums(sums, "quadlets-manager-v0.2.0.tar.gz", payload)

        with self.assertRaises(quadlets_cli.CLIError):
            quadlets_cli.verify_sha256_sums(
                sums, "quadlets-manager-v0.2.0.tar.gz", b"tampered"
            )
        with self.assertRaises(quadlets_cli.CLIError):
            quadlets_cli.verify_sha256_sums(sums, "other.tar.gz", payload)

    def test_update_checker_skips_source_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = Path(tmp) / "manager"
            mgr.mkdir()
            (mgr / "VERSION").write_text("0.1.0\n", encoding="utf-8")
            (mgr / "release.sh").write_text("#!/bin/sh\n", encoding="utf-8")

            err = io.StringIO()
            with (
                mock.patch.dict(
                    os.environ, {"XDG_CACHE_HOME": str(Path(tmp) / "cache")}
                ),
                mock.patch.object(quadlets_cli, "MANAGER_DIR", mgr),
                mock.patch.object(quadlets_cli, "VERSION_FILE", mgr / "VERSION"),
                mock.patch.object(quadlets_cli.sys.stderr, "isatty", return_value=True),
                mock.patch.object(
                    quadlets_cli, "query_latest_release_version"
                ) as m_query,
                redirect_stderr(err),
            ):
                quadlets_cli.maybe_check_for_updates()
            m_query.assert_not_called()
            self.assertEqual(err.getvalue(), "")

    def test_update_checker_notifies_and_uses_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = root / "manager"
            mgr.mkdir()
            (mgr / "VERSION").write_text("0.1.0\n", encoding="utf-8")
            cache_dir = root / "cache"
            cache_path = cache_dir / "quadlets" / "update-check.json"

            err1 = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(cache_dir)}),
                mock.patch.object(quadlets_cli, "MANAGER_DIR", mgr),
                mock.patch.object(quadlets_cli, "VERSION_FILE", mgr / "VERSION"),
                mock.patch.object(quadlets_cli.time, "time", return_value=1000.0),
                mock.patch.object(
                    quadlets_cli, "query_latest_release_version", return_value="0.2.0"
                ) as m_query,
                redirect_stderr(err1),
                mock.patch.object(err1, "isatty", return_value=True),
            ):
                quadlets_cli.maybe_check_for_updates()
            m_query.assert_called_once()
            self.assertIn("v0.1.0 -> v0.2.0", err1.getvalue())
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertEqual(
                cached["Shivelight/quadlets-manager"]["latest_version"], "0.2.0"
            )

            # Second check within TTL does not query network
            err2 = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(cache_dir)}),
                mock.patch.object(quadlets_cli, "MANAGER_DIR", mgr),
                mock.patch.object(quadlets_cli, "VERSION_FILE", mgr / "VERSION"),
                mock.patch.object(quadlets_cli.time, "time", return_value=1060.0),
                mock.patch.object(
                    quadlets_cli, "query_latest_release_version", return_value="0.2.0"
                ) as m_query2,
                redirect_stderr(err2),
                mock.patch.object(err2, "isatty", return_value=True),
            ):
                quadlets_cli.maybe_check_for_updates()
            m_query2.assert_not_called()
            self.assertIn("v0.1.0 -> v0.2.0", err2.getvalue())

    def test_self_update_guards_dirty_tree_and_updates_verified_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "consumer"
            mgr = repo / "manager"
            _init_git_repo(repo)
            mgr.mkdir()
            (mgr / "VERSION").write_text("0.1.0\n", encoding="utf-8")
            (mgr / "README.md").write_text("old\n", encoding="utf-8")
            (mgr / "stale.txt").write_text("remove me\n", encoding="utf-8")
            _git(repo, "add", "manager")
            _git(repo, "commit", "-m", "Add manager v0.1.0")

            # Dirty manager/ should be blocked without --force
            (mgr / "README.md").write_text("dirty\n", encoding="utf-8")
            args_dirty = argparse.Namespace(version="0.2.0", force=False, commit=False)
            with (
                mock.patch.object(quadlets_cli, "REPO_DIR", repo),
                mock.patch.object(quadlets_cli, "MANAGER_DIR", mgr),
                mock.patch.object(quadlets_cli, "VERSION_FILE", mgr / "VERSION"),
                mock.patch.object(quadlets_cli, "SETUP_SCRIPT", mgr / "setup.sh"),
                self.assertRaises(quadlets_cli.CLIError) as ctx,
            ):
                quadlets_cli.cmd_self_update(args_dirty)
            self.assertIn("uncommitted changes", str(ctx.exception))

            # Clean tree + verified release tarball updates manager/ and removes stale files
            _git(repo, "checkout", "--", "manager/README.md")
            _, releases_uri = _build_release_dir(
                root, "0.2.0", {"README.md": "new v0.2.0\n"}
            )
            args_ok = argparse.Namespace(version="v0.2.0", force=False, commit=True)
            with (
                mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(root / "cache")}),
                mock.patch.object(quadlets_cli, "RELEASES_BASE_URL", releases_uri),
                mock.patch.object(quadlets_cli, "REPO_DIR", repo),
                mock.patch.object(quadlets_cli, "MANAGER_DIR", mgr),
                mock.patch.object(quadlets_cli, "VERSION_FILE", mgr / "VERSION"),
                mock.patch.object(quadlets_cli, "SETUP_SCRIPT", mgr / "setup.sh"),
                redirect_stdout(io.StringIO()),
            ):
                rc = quadlets_cli.cmd_self_update(args_ok)

            self.assertEqual(rc, 0)
            self.assertEqual(
                (mgr / "VERSION").read_text(encoding="utf-8").strip(), "0.2.0"
            )
            self.assertEqual(
                (mgr / "README.md").read_text(encoding="utf-8"), "new v0.2.0\n"
            )
            self.assertFalse((mgr / "stale.txt").exists())
            log = _git(repo, "log", "-n", "1", "--format=%s").stdout.decode().strip()
            self.assertEqual(log, "Update quadlets-manager to v0.2.0")


if __name__ == "__main__":
    unittest.main()
