#!/usr/bin/env python3
"""Unit tests for manager/bin/quadlets and its private modules (no live containers or network)."""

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

MANAGER_DIR = Path(__file__).resolve().parent.parent
BIN_DIR = MANAGER_DIR / "bin"
sys.path.insert(0, str(BIN_DIR))

import _common
import _secrets
import _setup
import _update

_loader = importlib.machinery.SourceFileLoader(
    "quadlets_cli", str(BIN_DIR / "quadlets")
)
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

            with mock.patch.object(_common, "SECRETS_DIR", secrets_link):
                found = _secrets.tracked_secret_files()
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
                mock.patch.object(_common, "SECRETS_DIR", repo / "secrets"),
                mock.patch.object(_common, "REPO_DIR", repo),
            ):
                self.assertTrue(_secrets.is_separate_secrets_repo())

            repo2 = root / "private-monorepo"
            _init_git_repo(repo2)
            (repo2 / "secrets").mkdir()
            with (
                mock.patch.object(_common, "SECRETS_DIR", repo2 / "secrets"),
                mock.patch.object(_common, "REPO_DIR", repo2),
            ):
                self.assertFalse(_secrets.is_separate_secrets_repo())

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
                mock.patch.object(_common, "REPO_DIR", repo),
                mock.patch.object(_common, "SECRETS_DIR", repo / "secrets"),
                mock.patch.object(_common, "GITIGNORE_FILE", repo / ".gitignore"),
                mock.patch.object(_common, "find_sops", return_value="sops"),
                mock.patch.object(
                    _secrets,
                    "discover_secret_section_files",
                    return_value=[".env"],
                ),
                redirect_stdout(buf),
            ):
                rc = _secrets.cmd_secrets_audit(argparse.Namespace())

            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("[BROKEN SYMLINK]", out)
            self.assertIn("[TRACKED SECRET]", out)
            self.assertIn("git rm --cached .env", out)

    def test_symlinked_secrets_in_gitignore_not_flagged_as_missing_plaintext(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "public-repo"
            priv = root / "private-secrets"
            _init_git_repo(repo)
            priv.mkdir()
            (repo / ".gitignore").write_text(
                "# Secrets\n/.env\n/secrets\n", encoding="utf-8"
            )
            (repo / "secrets").symlink_to(priv)

            with (
                mock.patch.object(_common, "REPO_DIR", repo),
                mock.patch.object(_common, "SECRETS_DIR", repo / "secrets"),
                mock.patch.object(_common, "GITIGNORE_FILE", repo / ".gitignore"),
            ):
                found = _secrets.discover_secret_section_files()
            self.assertNotIn("secrets", found)

            # ensure_gitignore_entry inserts /secrets before # Secrets
            (repo / ".gitignore").write_text(
                "# Local Overrides\n*.local\n\n# Secrets\n/.env\n", encoding="utf-8"
            )
            with mock.patch.object(_common, "GITIGNORE_FILE", repo / ".gitignore"):
                _setup.ensure_gitignore_entry("/secrets")
            gi_text = (repo / ".gitignore").read_text(encoding="utf-8")
            self.assertLess(gi_text.index("/secrets"), gi_text.index("# Secrets"))

    def test_secrets_diff_shows_unified_diff_and_matches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            sec = repo / "secrets"
            sec.mkdir(parents=True)
            (repo / ".env").write_text("FOO=new\n", encoding="utf-8")
            (sec / ".env").write_text("encrypted-blob\n", encoding="utf-8")

            buf = io.StringIO()
            with (
                mock.patch.object(_common, "REPO_DIR", repo),
                mock.patch.object(_common, "SECRETS_DIR", sec),
                mock.patch.object(_common, "SOPS_CONFIG", sec / ".sops.yaml"),
                mock.patch.object(_common, "find_sops", return_value="sops"),
                mock.patch.object(
                    _secrets, "sops_decrypt_bytes", return_value=b"FOO=old\n"
                ),
                redirect_stdout(buf),
            ):
                rc = _secrets.cmd_secrets_diff(argparse.Namespace(file=None))
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("-FOO=old", out)
            self.assertIn("+FOO=new", out)

            buf2 = io.StringIO()
            with (
                mock.patch.object(_common, "REPO_DIR", repo),
                mock.patch.object(_common, "SECRETS_DIR", sec),
                mock.patch.object(_common, "SOPS_CONFIG", sec / ".sops.yaml"),
                mock.patch.object(_common, "find_sops", return_value="sops"),
                mock.patch.object(
                    _secrets, "sops_decrypt_bytes", return_value=b"FOO=new\n"
                ),
                redirect_stdout(buf2),
            ):
                rc2 = _secrets.cmd_secrets_diff(argparse.Namespace(file=None))
            self.assertEqual(rc2, 0)
            self.assertIn("All secrets match.", buf2.getvalue())

    def test_secrets_edit_syncs_and_encrypts_only_on_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            sec = repo / "secrets"
            sec.mkdir()
            (sec / ".sops.yaml").write_text("creation_rules: []\n", encoding="utf-8")
            env_file = repo / ".env"
            env_file.write_text("FOO=1\n", encoding="utf-8")

            def fake_editor_modify(
                cmd: list[str], **_kw: object
            ) -> subprocess.CompletedProcess[bytes]:
                Path(cmd[-1]).write_text("FOO=2\n", encoding="utf-8")
                return subprocess.CompletedProcess(args=cmd, returncode=0)

            with (
                mock.patch.dict(os.environ, {"EDITOR": "fake-ed"}),
                mock.patch.object(_common, "REPO_DIR", repo),
                mock.patch.object(_common, "SOPS_CONFIG", sec / ".sops.yaml"),
                mock.patch.object(_common, "run", side_effect=fake_editor_modify),
                mock.patch.object(_secrets, "sync_env_to_podman") as m_sync,
                mock.patch.object(_secrets, "cmd_secrets_add", return_value=0) as m_add,
            ):
                rc = _secrets.cmd_secrets_edit(argparse.Namespace(file=None))
            self.assertEqual(rc, 0)
            m_sync.assert_called_once_with(list_secrets=False)
            m_add.assert_called_once()


class TestVersioningAndSelfUpdate(unittest.TestCase):
    def test_semver_parsing(self) -> None:
        self.assertEqual(_common.parse_semver("v1.2.3"), (1, 2, 3))
        self.assertEqual(_common.parse_semver("0.10.2"), (0, 10, 2))
        self.assertIsNone(_common.parse_semver("not-a-version"))

    def test_checksum_verification_passes_and_rejects_mismatch(self) -> None:
        payload = b"hello release"
        good_digest = hashlib.sha256(payload).hexdigest()
        sums = f"{good_digest}  quadlets-manager-v0.2.0.tar.gz\n"
        _common.verify_sha256_sums(sums, "quadlets-manager-v0.2.0.tar.gz", payload)

        with self.assertRaises(_common.CLIError):
            _common.verify_sha256_sums(
                sums, "quadlets-manager-v0.2.0.tar.gz", b"tampered"
            )
        with self.assertRaises(_common.CLIError):
            _common.verify_sha256_sums(sums, "other.tar.gz", payload)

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
                mock.patch.object(_common, "MANAGER_DIR", mgr),
                mock.patch.object(_common, "VERSION_FILE", mgr / "VERSION"),
                mock.patch.object(_update.sys.stderr, "isatty", return_value=True),
                mock.patch.object(_update, "query_latest_release_version") as m_query,
                redirect_stderr(err),
            ):
                _update.maybe_check_for_updates()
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
                mock.patch.object(_common, "MANAGER_DIR", mgr),
                mock.patch.object(_common, "VERSION_FILE", mgr / "VERSION"),
                mock.patch.object(_update.time, "time", return_value=1000.0),
                mock.patch.object(
                    _update, "query_latest_release_version", return_value="0.2.0"
                ) as m_query,
                redirect_stderr(err1),
                mock.patch.object(err1, "isatty", return_value=True),
            ):
                _update.maybe_check_for_updates()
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
                mock.patch.object(_common, "MANAGER_DIR", mgr),
                mock.patch.object(_common, "VERSION_FILE", mgr / "VERSION"),
                mock.patch.object(_update.time, "time", return_value=1060.0),
                mock.patch.object(
                    _update, "query_latest_release_version", return_value="0.2.0"
                ) as m_query2,
                redirect_stderr(err2),
                mock.patch.object(err2, "isatty", return_value=True),
            ):
                _update.maybe_check_for_updates()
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
            args_dirty = argparse.Namespace(
                version="0.2.0", force=False, commit=False, yes=True
            )
            with (
                mock.patch.object(_common, "REPO_DIR", repo),
                mock.patch.object(_common, "MANAGER_DIR", mgr),
                mock.patch.object(_common, "VERSION_FILE", mgr / "VERSION"),
                self.assertRaises(_common.CLIError) as ctx,
            ):
                _update.cmd_self_update(args_dirty)
            self.assertIn("uncommitted changes", str(ctx.exception))

            # Clean tree + verified release tarball updates manager/ and removes stale files
            _git(repo, "checkout", "--", "manager/README.md")
            changelog_md = (
                "# Changelog\n\n"
                "## [0.2.0] - 2026-12-21\n\n"
                "- Added new feature\n\n"
                "## [0.1.0] - 2026-12-19\n\n"
                "- Initial release\n"
            )
            _, releases_uri = _build_release_dir(
                root,
                "0.2.0",
                {
                    "README.md": "new v0.2.0\n",
                    "CHANGELOG.md": changelog_md,
                    "bin/quadlets": "#!/usr/bin/env python3\n",
                    "bin/_common.py": "# internal\n",
                },
            )
            fake_bin = root / "local-bin"
            fake_data = root / "local-share"

            # Declining confirmation prints changelog and leaves manager/ untouched
            buf_abort = io.StringIO()
            args_prompt = argparse.Namespace(
                version="v0.2.0", force=False, commit=False, yes=False
            )
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "XDG_CACHE_HOME": str(root / "cache"),
                        "XDG_DATA_HOME": str(fake_data),
                        "QUADLETS_BIN_DIR": str(fake_bin),
                    },
                ),
                mock.patch.object(_common, "RELEASES_BASE_URL", releases_uri),
                mock.patch.object(_common, "REPO_DIR", repo),
                mock.patch.object(_common, "MANAGER_DIR", mgr),
                mock.patch.object(_common, "BIN_DIR", mgr / "bin"),
                mock.patch.object(_common, "VERSION_FILE", mgr / "VERSION"),
                mock.patch.object(_update.sys.stdin, "isatty", return_value=True),
                mock.patch.object(_common, "prompt_confirm", return_value=False),
                redirect_stdout(buf_abort),
            ):
                rc_abort = _update.cmd_self_update(args_prompt)
            self.assertEqual(rc_abort, 0)
            self.assertIn("Added new feature", buf_abort.getvalue())
            self.assertNotIn("Initial release", buf_abort.getvalue())
            self.assertIn("Aborted.", buf_abort.getvalue())
            self.assertEqual(
                (mgr / "VERSION").read_text(encoding="utf-8").strip(), "0.1.0"
            )

            args_ok = argparse.Namespace(
                version="v0.2.0", force=False, commit=True, yes=True
            )
            buf_ok = io.StringIO()
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "XDG_CACHE_HOME": str(root / "cache"),
                        "XDG_DATA_HOME": str(fake_data),
                        "QUADLETS_BIN_DIR": str(fake_bin),
                    },
                ),
                mock.patch.object(_common, "RELEASES_BASE_URL", releases_uri),
                mock.patch.object(_common, "REPO_DIR", repo),
                mock.patch.object(_common, "MANAGER_DIR", mgr),
                mock.patch.object(_common, "BIN_DIR", mgr / "bin"),
                mock.patch.object(_common, "VERSION_FILE", mgr / "VERSION"),
                redirect_stdout(buf_ok),
            ):
                rc = _update.cmd_self_update(args_ok)

            self.assertEqual(rc, 0)
            self.assertIn("Added new feature", buf_ok.getvalue())
            self.assertEqual(
                (mgr / "VERSION").read_text(encoding="utf-8").strip(), "0.2.0"
            )
            self.assertEqual(
                (mgr / "README.md").read_text(encoding="utf-8"), "new v0.2.0\n"
            )
            self.assertFalse((mgr / "stale.txt").exists())
            self.assertTrue(
                (fake_data / "bash-completion" / "completions" / "quadlets").is_file()
            )
            log = _git(repo, "log", "-n", "1", "--format=%s").stdout.decode().strip()
            self.assertEqual(log, "Update quadlets-manager to v0.2.0")


class TestSetupToolsAndLinks(unittest.TestCase):
    def test_install_release_binary_idempotency_and_force(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            fake_sops = bin_dir / "sops"
            fake_sops.write_text("#!/bin/sh\necho 'sops 3.13.3 (latest)'\n")
            fake_sops.chmod(0o755)

            payload = b"#!/bin/sh\necho 'sops 3.13.3 (latest)'\n"
            digest = hashlib.sha256(payload).hexdigest()
            sums = f"{digest}  sops-v3.13.3.linux.arm64\n".encode()

            buf_skip = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"QUADLETS_BIN_DIR": str(bin_dir)}),
                mock.patch.object(_common, "fetch_bytes") as m_fetch,
                redirect_stdout(buf_skip),
            ):
                _setup.install_release_binary(
                    "sops",
                    "3.13.3",
                    "https://example.invalid",
                    "sops-v3.13.3.linux.arm64",
                    "https://example.invalid/checksums.txt",
                    force=False,
                )
            m_fetch.assert_not_called()
            self.assertIn("already at v3.13.3", buf_skip.getvalue())
            self.assertNotIn("Installed:", buf_skip.getvalue())

            buf_force = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"QUADLETS_BIN_DIR": str(bin_dir)}),
                mock.patch.object(
                    _common, "fetch_bytes", side_effect=[payload, sums]
                ) as m_fetch2,
                redirect_stdout(buf_force),
            ):
                _setup.install_release_binary(
                    "sops",
                    "3.13.3",
                    "https://example.invalid",
                    "sops-v3.13.3.linux.arm64",
                    "https://example.invalid/checksums.txt",
                    force=True,
                )
            self.assertEqual(m_fetch2.call_count, 2)
            self.assertIn("Installed:", buf_force.getvalue())

    def test_link_bins_skips_private_modules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_bin = root / "manager" / "bin"
            dst_bin = root / "local-bin"
            src_bin.mkdir(parents=True)
            for name, mode in (
                ("quadlets", 0o755),
                ("restic-unshare", 0o755),
                ("_backup.py", 0o755),
                ("_common.py", 0o644),
                ("helper.py", 0o755),
            ):
                f = src_bin / name
                f.write_text("#!/bin/sh\n", encoding="utf-8")
                f.chmod(mode)

            with (
                mock.patch.dict(os.environ, {"QUADLETS_BIN_DIR": str(dst_bin)}),
                mock.patch.object(_common, "BIN_DIR", src_bin),
                redirect_stdout(io.StringIO()),
            ):
                _setup.link_bins()

            linked = sorted(p.name for p in dst_bin.iterdir())
            self.assertEqual(linked, ["quadlets", "restic-unshare"])
            self.assertEqual(
                (dst_bin / "quadlets").resolve(), (src_bin / "quadlets").resolve()
            )

    def test_link_quadlets_migrates_legacy_symlink_and_unlink_preserves_unmanaged(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            xdg_cfg = root / "config"
            bin_dir = root / "local-bin"
            repo = root / "repo"
            units = repo / "units"
            sysd_src = repo / "manager" / "systemd"
            src_bin = repo / "manager" / "bin"
            units.mkdir(parents=True)
            sysd_src.mkdir(parents=True)
            src_bin.mkdir(parents=True)
            (sysd_src / "quadlets.target").write_text("[Unit]\n", encoding="utf-8")
            q = src_bin / "quadlets"
            q.write_text("#!/bin/sh\n", encoding="utf-8")
            q.chmod(0o755)

            # Simulate legacy top-level symlink ~/.config/containers/systemd -> units
            legacy_sdir = xdg_cfg / "containers" / "systemd"
            legacy_sdir.parent.mkdir(parents=True)
            legacy_sdir.symlink_to(units)

            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "XDG_CONFIG_HOME": str(xdg_cfg),
                        "QUADLETS_BIN_DIR": str(bin_dir),
                    },
                ),
                mock.patch.object(_common, "UNITS_DIR", units),
                mock.patch.object(_common, "SYSTEMD_SRC_DIR", sysd_src),
                mock.patch.object(_common, "BIN_DIR", src_bin),
                mock.patch.object(_common, "run"),
                redirect_stdout(io.StringIO()),
            ):
                _setup.link_quadlets(reload_systemd=True)

                self.assertTrue(legacy_sdir.is_dir() and not legacy_sdir.is_symlink())
                self.assertTrue((legacy_sdir / "quadlets").is_symlink())
                self.assertEqual((legacy_sdir / "quadlets").resolve(), units.resolve())

                # Add an unmanaged quadlet sibling, completion, and a foreign binary,
                # then verify teardown removes only managed wiring.
                unmanaged = legacy_sdir / "workspaces"
                unmanaged.mkdir()
                comp_dir = root / "share" / "bash-completion" / "completions"
                comp_dir.mkdir(parents=True)
                comp_file = comp_dir / "quadlets"
                comp_file.write_text("# comp\n", encoding="utf-8")
                foreign_bin = bin_dir / "other-tool"
                foreign_bin.write_text("#!/bin/sh\n", encoding="utf-8")

                with (
                    mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(root / "share")}),
                    mock.patch.object(_setup._backup, "main", return_value=0) as m_bkp,
                ):
                    _setup.cmd_setup_teardown(argparse.Namespace(yes=True))
                m_bkp.assert_called_once_with(["schedule", "--disable"])
                self.assertFalse((legacy_sdir / "quadlets").exists())
                self.assertFalse((bin_dir / "quadlets").exists())
                self.assertFalse(comp_file.exists())
                self.assertTrue(unmanaged.is_dir())
                self.assertTrue(foreign_bin.is_file())

    def test_install_completion_writes_expected_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "share"
            with (
                mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(data_dir)}),
                mock.patch.object(_common, "REPO_DIR", root / "repo"),
                redirect_stdout(io.StringIO()),
            ):
                _setup.install_completion()
            comp = data_dir / "bash-completion" / "completions" / "quadlets"
            text = comp.read_text(encoding="utf-8")
            for kw in (
                "init",
                "setup",
                "doctor",
                "all",
                "tools",
                "link",
                "completion",
                "teardown",
            ):
                self.assertIn(kw, text)

    def test_cmd_setup_confirmation_and_default_tools(self) -> None:
        base_args = argparse.Namespace(
            start=False, no_tools=False, force=False, yes=False
        )
        with (
            mock.patch.object(_setup.shutil, "which", return_value="/usr/bin/x"),
            mock.patch.object(_setup, "print_setup_plan"),
            mock.patch.object(_setup.sys.stdin, "isatty", return_value=False),
            self.assertRaises(_common.CLIError) as ctx,
        ):
            _setup.cmd_setup_all(base_args)
        self.assertIn("--yes", str(ctx.exception))

        # Declining interactive prompt aborts cleanly without mutating
        buf = io.StringIO()
        with (
            mock.patch.object(_setup.shutil, "which", return_value="/usr/bin/x"),
            mock.patch.object(_setup, "print_setup_plan"),
            mock.patch.object(_setup.sys.stdin, "isatty", return_value=True),
            mock.patch.object(_common, "prompt_confirm", return_value=False),
            mock.patch.object(_setup, "install_tools") as m_tools,
            mock.patch.object(_setup, "link_quadlets") as m_link,
            redirect_stdout(buf),
        ):
            rc = _setup.cmd_setup_all(base_args)
        self.assertEqual(rc, 0)
        self.assertIn("Aborted.", buf.getvalue())
        m_tools.assert_not_called()
        m_link.assert_not_called()

        # --yes installs only required tools; --no-tools skips them
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "secrets").mkdir()
            (repo / "backups" / "repo").mkdir(parents=True)
            (repo / "backups" / "repo" / "local.env.local").write_text(
                "RESTIC_REPOSITORY=/srv/r\n", encoding="utf-8"
            )
            for no_tools, expect_called in ((False, True), (True, False)):
                yes_args = argparse.Namespace(
                    start=False, no_tools=no_tools, force=False, yes=True
                )
                with (
                    mock.patch.object(_common, "REPO_DIR", repo),
                    mock.patch.object(_common, "UNITS_DIR", repo / "units"),
                    mock.patch.object(_common, "SECRETS_DIR", repo / "secrets"),
                    mock.patch.object(_common, "ENV_FILE", repo / ".env"),
                    mock.patch.object(
                        _common, "BACKUPS_REPO_DIR", repo / "backups" / "repo"
                    ),
                    mock.patch.object(
                        _common, "BACKUPS_TARGETS_DIR", repo / "backups" / "targets.d"
                    ),
                    mock.patch.object(
                        _setup.shutil, "which", return_value="/usr/bin/x"
                    ),
                    mock.patch.object(_setup, "print_setup_plan"),
                    mock.patch.object(_setup, "install_tools") as m_tools,
                    mock.patch.object(_setup, "check_and_enable_linger"),
                    mock.patch.object(_setup, "link_quadlets"),
                    mock.patch.object(_setup, "install_completion"),
                    mock.patch.object(
                        _setup._secrets, "restore_missing_secrets", return_value=True
                    ),
                    mock.patch.object(_setup._backup, "main", return_value=0),
                    mock.patch.object(_setup.sys.stdin, "isatty", return_value=False),
                    mock.patch.object(
                        _common,
                        "run",
                        return_value=subprocess.CompletedProcess([], 0, b"", b""),
                    ),
                    redirect_stdout(io.StringIO()),
                ):
                    rc = _setup.cmd_setup_all(yes_args)
                self.assertEqual(rc, 0)
                if expect_called:
                    m_tools.assert_called_once_with(
                        ["age", "sops", "restic"], force=False
                    )
                else:
                    m_tools.assert_not_called()

        # SECRET_CONFIGURED=0 warns and skips Podman secret sync; without --start,
        # backup timers use --no-start and both appear in Pending actions.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".env").write_text("SECRET_CONFIGURED=0\n", encoding="utf-8")
            (repo / "backups" / "repo").mkdir(parents=True)
            (repo / "backups" / "repo" / "local.env.local").write_text(
                "RESTIC_REPOSITORY=/srv/r\n", encoding="utf-8"
            )
            buf_warn = io.StringIO()
            with (
                mock.patch.object(_common, "REPO_DIR", repo),
                mock.patch.object(_common, "SECRETS_DIR", repo / "secrets"),
                mock.patch.object(_common, "ENV_FILE", repo / ".env"),
                mock.patch.object(
                    _common, "BACKUPS_REPO_DIR", repo / "backups" / "repo"
                ),
                mock.patch.object(
                    _common, "find_binary", return_value=Path("/usr/bin/restic")
                ),
                mock.patch.object(_setup.shutil, "which", return_value="/usr/bin/x"),
                mock.patch.object(_setup, "print_setup_plan"),
                mock.patch.object(_setup, "check_and_enable_linger"),
                mock.patch.object(_setup, "link_quadlets") as m_link2,
                mock.patch.object(_setup, "install_completion"),
                mock.patch.object(_setup._secrets, "sync_env_to_podman") as m_sync,
                mock.patch.object(_setup._backup, "main", return_value=0) as m_bkp,
                mock.patch.object(_setup.sys.stdin, "isatty", return_value=False),
                mock.patch.object(
                    _common,
                    "run",
                    side_effect=lambda cmd, **_kw: subprocess.CompletedProcess(
                        cmd,
                        3 if "is-active" in cmd else 0,
                        b"",
                        b"",
                    ),
                ),
                redirect_stdout(buf_warn),
            ):
                rc = _setup.cmd_setup_all(
                    argparse.Namespace(
                        start=False, no_tools=True, force=False, yes=True
                    )
                )
            self.assertEqual(rc, 0)
            m_sync.assert_not_called()
            m_link2.assert_called_once()
            m_bkp.assert_called_once_with(["schedule", "--no-start"])
            out_warn = buf_warn.getvalue()
            self.assertIn("Pending actions:", out_warn)
            self.assertIn("SECRET_CONFIGURED=0", out_warn)
            self.assertIn("quadlets backup schedule", out_warn)

            # When backup timer is already active, do not emit the unstarted-timer note
            buf_active = io.StringIO()
            with (
                mock.patch.object(_common, "REPO_DIR", repo),
                mock.patch.object(_common, "SECRETS_DIR", repo / "secrets"),
                mock.patch.object(_common, "ENV_FILE", repo / ".env"),
                mock.patch.object(
                    _common, "BACKUPS_REPO_DIR", repo / "backups" / "repo"
                ),
                mock.patch.object(
                    _common, "find_binary", return_value=Path("/usr/bin/restic")
                ),
                mock.patch.object(_setup.shutil, "which", return_value="/usr/bin/x"),
                mock.patch.object(_setup, "print_setup_plan"),
                mock.patch.object(_setup, "check_and_enable_linger"),
                mock.patch.object(_setup, "link_quadlets"),
                mock.patch.object(_setup, "install_completion"),
                mock.patch.object(_setup._backup, "main", return_value=0),
                mock.patch.object(_setup.sys.stdin, "isatty", return_value=False),
                mock.patch.object(
                    _common,
                    "run",
                    return_value=subprocess.CompletedProcess([], 0, b"active\n", b""),
                ),
                redirect_stdout(buf_active),
            ):
                _setup.cmd_setup_all(
                    argparse.Namespace(
                        start=False, no_tools=True, force=False, yes=True
                    )
                )
            self.assertNotIn("quadlets backup schedule", buf_active.getvalue())

            # With --start, backup timers are started immediately (no --no-start)
            with (
                mock.patch.object(_common, "REPO_DIR", repo),
                mock.patch.object(_common, "SECRETS_DIR", repo / "secrets"),
                mock.patch.object(_common, "ENV_FILE", repo / ".env"),
                mock.patch.object(
                    _common, "BACKUPS_REPO_DIR", repo / "backups" / "repo"
                ),
                mock.patch.object(
                    _common, "find_binary", return_value=Path("/usr/bin/restic")
                ),
                mock.patch.object(_setup.shutil, "which", return_value="/usr/bin/x"),
                mock.patch.object(_setup, "print_setup_plan"),
                mock.patch.object(_setup, "check_and_enable_linger"),
                mock.patch.object(_setup, "link_quadlets"),
                mock.patch.object(_setup, "install_completion"),
                mock.patch.object(_setup._backup, "main", return_value=0) as m_bkp2,
                mock.patch.object(_setup.sys.stdin, "isatty", return_value=False),
                mock.patch.object(
                    _common,
                    "run",
                    return_value=subprocess.CompletedProcess([], 0, b"", b""),
                ),
                redirect_stdout(io.StringIO()),
            ):
                rc2 = _setup.cmd_setup_all(
                    argparse.Namespace(start=True, no_tools=True, force=False, yes=True)
                )
            self.assertEqual(rc2, 0)
            m_bkp2.assert_called_once_with(["schedule"])

    def test_init_creates_env_and_repairs_broken_secrets_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            missing_target = root / "ext-secrets"
            (repo / "secrets").symlink_to("../ext-secrets")

            buf = io.StringIO()
            with (
                mock.patch.object(_common, "REPO_DIR", repo),
                mock.patch.object(_common, "UNITS_DIR", repo / "units"),
                mock.patch.object(_common, "SECRETS_DIR", repo / "secrets"),
                mock.patch.object(_common, "GITIGNORE_FILE", repo / ".gitignore"),
                mock.patch.object(_common, "ENV_FILE", repo / ".env"),
                mock.patch.object(
                    _common, "BACKUPS_REPO_DIR", repo / "backups" / "repo"
                ),
                mock.patch.object(_common, "is_git_repo", return_value=True),
                mock.patch.object(
                    _common, "find_binary", return_value=Path("/usr/bin/restic")
                ),
                mock.patch.object(
                    _common, "prompt_confirm", side_effect=[True, False, True]
                ),
                mock.patch.object(_setup.shutil, "which", return_value="/usr/bin/x"),
                mock.patch.object(_setup, "setup_sops_and_age") as m_sops,
                mock.patch.object(
                    _setup,
                    "run_setup_all",
                    return_value=["Backup timers are enabled but not started yet."],
                ) as m_setup,
                redirect_stdout(buf),
            ):
                rc = _setup.cmd_init(argparse.Namespace())

            self.assertEqual(rc, 0)
            self.assertTrue((repo / ".env").is_file())
            self.assertFalse((repo / ".env.example").exists())
            self.assertIn(
                "SECRET_CONFIGURED=0", (repo / ".env").read_text(encoding="utf-8")
            )
            self.assertIn("broken symlink", buf.getvalue())
            self.assertIn("Pending actions:", buf.getvalue())
            self.assertIn("Backup timers are enabled", buf.getvalue())
            self.assertTrue(missing_target.is_dir())
            m_sops.assert_called_once()
            m_setup.assert_called_once()

    def test_init_minimalist_skips_env_and_backups_and_detects_features(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            with (
                mock.patch.object(_common, "REPO_DIR", repo),
                mock.patch.object(_common, "UNITS_DIR", repo / "units"),
                mock.patch.object(_common, "SECRETS_DIR", repo / "secrets"),
                mock.patch.object(_common, "GITIGNORE_FILE", repo / ".gitignore"),
                mock.patch.object(_common, "ENV_FILE", repo / ".env"),
                mock.patch.object(
                    _common, "BACKUPS_REPO_DIR", repo / "backups" / "repo"
                ),
                mock.patch.object(
                    _common, "BACKUPS_TARGETS_DIR", repo / "backups" / "targets.d"
                ),
                mock.patch.object(_common, "is_git_repo", return_value=True),
                mock.patch.object(_common, "prompt_read", return_value="4"),
                mock.patch.object(
                    _common, "prompt_confirm", side_effect=[False, False]
                ),
                mock.patch.object(_setup.shutil, "which", return_value="/usr/bin/x"),
                redirect_stdout(io.StringIO()),
            ):
                rc = _setup.cmd_init(argparse.Namespace())
                self.assertEqual(rc, 0)
                self.assertFalse((repo / ".env").exists())
                self.assertFalse((repo / "backups" / "repo").exists())
                self.assertFalse(_common.repo_uses_secrets())
                self.assertFalse(_common.repo_uses_backups())
                self.assertEqual(_common.required_tools(), [])

                # Adding a unit with Secret= and backup.engine= activates detection
                (repo / "units" / "db.container").write_text(
                    "[Container]\nSecret=PG_PASS,type=env\nLabel=backup.engine=postgres\n",
                    encoding="utf-8",
                )
                self.assertTrue(_common.repo_uses_secrets())
                self.assertTrue(_common.repo_uses_backups())
                self.assertEqual(_common.required_tools(), ["age", "sops", "restic"])


class TestCliParser(unittest.TestCase):
    def test_setup_and_new_top_level_commands(self) -> None:
        parser = quadlets_cli.build_parser()

        a = parser.parse_args(["setup", "all"])
        self.assertEqual(a.command, "setup")
        self.assertEqual(a.setup_command, "all")
        self.assertFalse(a.start)
        self.assertFalse(a.no_tools)
        self.assertFalse(a.yes)

        a = parser.parse_args(
            ["setup", "all", "--start", "--no-tools", "--force", "-y"]
        )
        self.assertTrue(a.start)
        self.assertTrue(a.no_tools)
        self.assertTrue(a.force)
        self.assertTrue(a.yes)

        a = parser.parse_args(["setup", "tools", "age", "sops", "--force"])
        self.assertEqual(a.setup_command, "tools")
        self.assertEqual(a.tools, ["age", "sops"])
        self.assertTrue(a.force)

        for subcmd in ("link", "completion", "teardown"):
            a = parser.parse_args(["setup", subcmd])
            self.assertEqual(a.setup_command, subcmd)

        a = parser.parse_args(["setup", "teardown", "-y"])
        self.assertEqual(a.setup_command, "teardown")
        self.assertTrue(a.yes)

        for cmd in ("init", "doctor"):
            a = parser.parse_args([cmd])
            self.assertEqual(a.command, cmd)

        a = parser.parse_args(["dryrun", "forgejo"])
        self.assertEqual(a.service, "forgejo")
        self.assertFalse(a.errors)

        a = parser.parse_args(["dryrun", "--errors"])
        self.assertTrue(a.errors)

        a = parser.parse_args(["shell", "postgres", "sh"])
        self.assertEqual(a.service, "postgres")
        self.assertEqual(a.shell_cmd, "sh")

        a = parser.parse_args(["exec", "postgres", "psql", "-U", "postgres"])
        self.assertEqual(a.service, "postgres")
        self.assertEqual(a.exec_cmd, ["psql", "-U", "postgres"])

        a = parser.parse_args(["secrets", "diff", ".env"])
        self.assertEqual(a.secrets_command, "diff")
        self.assertEqual(a.file, ".env")

        a = parser.parse_args(["secrets", "edit"])
        self.assertEqual(a.secrets_command, "edit")
        self.assertIsNone(a.file)

        a = parser.parse_args(["status"])
        self.assertFalse(a.all)
        a = parser.parse_args(["status", "-a"])
        self.assertTrue(a.all)
        a = parser.parse_args(["status", "--all"])
        self.assertTrue(a.all)

    def test_dryrun_filter_and_errors_and_container_resolution(self) -> None:
        sample_stdout = (
            b"---caddy.service---\n[Unit]\nDescription=Caddy\n"
            b"---forgejo.service---\n[Unit]\nDescription=Forgejo\n"
        )
        sample_stderr = (
            b"quadlet-generator[1]: Loading source unit file /units/caddy.container\n"
        )
        ok_proc = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=sample_stdout, stderr=sample_stderr
        )
        buf = io.StringIO()
        with (
            mock.patch.object(_common, "find_quadlet_bin", return_value="quadlet"),
            mock.patch.object(_common, "run", return_value=ok_proc),
            redirect_stdout(buf),
        ):
            rc = quadlets_cli.cmd_dryrun(
                argparse.Namespace(service="forgejo", errors=False)
            )
        self.assertEqual(rc, 0)
        self.assertIn("Description=Forgejo", buf.getvalue())
        self.assertNotIn("Description=Caddy", buf.getvalue())

        buf_err = io.StringIO()
        with (
            mock.patch.object(_common, "find_quadlet_bin", return_value="quadlet"),
            mock.patch.object(_common, "run", return_value=ok_proc),
            redirect_stdout(buf_err),
        ):
            rc_err = quadlets_cli.cmd_dryrun(
                argparse.Namespace(service=None, errors=True)
            )
        self.assertEqual(rc_err, 0)
        self.assertIn("All quadlets valid.", buf_err.getvalue())

        with tempfile.TemporaryDirectory() as tmp:
            units = Path(tmp) / "units"
            (units / "apps" / "demo").mkdir(parents=True)
            (units / "apps" / "demo" / "demo.container").write_text(
                "[Container]\nContainerName=custom-demo\n", encoding="utf-8"
            )
            with mock.patch.object(_common, "UNITS_DIR", units):
                self.assertEqual(
                    quadlets_cli.resolve_container_name("demo.service"), "custom-demo"
                )
                self.assertEqual(
                    quadlets_cli.resolve_container_name("unknown"), "unknown"
                )

    def test_status_unmanaged_discovery_and_all_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            xdg_cfg = root / "cfg"
            sdir = xdg_cfg / "containers" / "systemd"
            sdir.mkdir(parents=True)
            units = root / "repo" / "units"
            (units / "core").mkdir(parents=True)
            (units / "core" / "caddy.container").write_text(
                "[Container]\nContainerName=caddy\n", encoding="utf-8"
            )
            (sdir / "quadlets").symlink_to(units)

            ws_units = root / "workspaces" / "demo"
            ws_units.mkdir(parents=True)
            (ws_units / "ws-app.container").write_text(
                "[Container]\nContainerName=ws-app\n", encoding="utf-8"
            )
            (sdir / "workspaces").mkdir()
            (sdir / "workspaces" / "demo").symlink_to(ws_units)

            with (
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg_cfg)}),
                mock.patch.object(_common, "UNITS_DIR", units),
            ):
                unmanaged = quadlets_cli.unmanaged_quadlet_services({"caddy.service"})
            self.assertEqual(unmanaged, ["ws-app.service"])

            def fake_run(
                cmd: list[str], **_kw: object
            ) -> subprocess.CompletedProcess[bytes]:
                if (
                    cmd[:3] == ["systemctl", "--user", "show"]
                    and "caddy.service" in cmd
                ):
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        b"Id=caddy.service\nActiveState=active\nSubState=running\n",
                        b"",
                    )
                if (
                    cmd[:3] == ["systemctl", "--user", "show"]
                    and "ws-app.service" in cmd
                ):
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        b"Id=ws-app.service\nActiveState=active\nSubState=running\n",
                        b"",
                    )
                if cmd[:2] == ["podman", "ps"]:
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        b"caddy\tUp 1h\tcaddy:2\t80/tcp\nws-app\tUp 1h\tapp:1\t\n",
                        b"",
                    )
                return subprocess.CompletedProcess(cmd, 0, b"", b"")

            buf_default = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg_cfg)}),
                mock.patch.object(_common, "UNITS_DIR", units),
                mock.patch.object(
                    quadlets_cli,
                    "managed_target_services",
                    return_value=["caddy.service"],
                ),
                mock.patch.object(_common, "run", side_effect=fake_run),
                redirect_stdout(buf_default),
            ):
                quadlets_cli.cmd_status(argparse.Namespace(all=False))
            out_default = buf_default.getvalue()
            self.assertIn("+1 unmanaged; pass --all to show", out_default)
            self.assertNotIn("Unmanaged Quadlet Services", out_default)
            self.assertIn("1 unmanaged container(s) hidden", out_default)
            self.assertNotIn("ws-app", out_default)

            buf_all = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg_cfg)}),
                mock.patch.object(_common, "UNITS_DIR", units),
                mock.patch.object(
                    quadlets_cli,
                    "managed_target_services",
                    return_value=["caddy.service"],
                ),
                mock.patch.object(_common, "run", side_effect=fake_run),
                redirect_stdout(buf_all),
            ):
                quadlets_cli.cmd_status(argparse.Namespace(all=True))
            out_all = buf_all.getvalue()
            self.assertIn("Unmanaged Quadlet Services", out_all)
            self.assertIn("ws-app.service", out_all)

    def test_unconfigured_secrets_and_backup_subcommands_warn_or_error(self) -> None:
        # Read-only backup inspection warns & exits 0; action errors; --disable & --help pass through
        buf_warn = io.StringIO()
        with (
            mock.patch.object(_common, "repo_uses_backups", return_value=False),
            redirect_stdout(buf_warn),
        ):
            self.assertEqual(quadlets_cli.guard_backup_configured(["repos"]), 0)
            self.assertEqual(quadlets_cli.guard_backup_configured(["targets"]), 0)
            self.assertIsNone(
                quadlets_cli.guard_backup_configured(["schedule", "--disable"])
            )
            self.assertIsNone(quadlets_cli.guard_backup_configured(["--help"]))
        self.assertIn("quadlets init", buf_warn.getvalue())

        with (
            mock.patch.object(_common, "repo_uses_backups", return_value=False),
            self.assertRaises(_common.CLIError) as ctx,
        ):
            quadlets_cli.guard_backup_configured(["run"])
        self.assertIn("quadlets init", str(ctx.exception))

        # Secrets: audit warns & returns 0; sync errors cleanly
        buf_sec = io.StringIO()
        with (
            mock.patch.object(_common, "repo_uses_secrets", return_value=False),
            mock.patch.object(sys, "argv", ["quadlets", "secrets", "audit"]),
            redirect_stdout(buf_sec),
        ):
            rc_audit = quadlets_cli.main()
        self.assertEqual(rc_audit, 0)
        self.assertIn("quadlets init", buf_sec.getvalue())

        err_sec = io.StringIO()
        with (
            mock.patch.object(_common, "repo_uses_secrets", return_value=False),
            mock.patch.object(sys, "argv", ["quadlets", "secrets", "sync"]),
            redirect_stderr(err_sec),
        ):
            rc_sync = quadlets_cli.main()
        self.assertEqual(rc_sync, 1)
        self.assertIn("quadlets init", err_sec.getvalue())


if __name__ == "__main__":
    unittest.main()
