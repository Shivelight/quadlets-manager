#!/usr/bin/env python3
"""Unit tests for manager/bin/_doctor.py (read-only diagnostics)."""

from __future__ import annotations

import argparse
import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import _common
import _doctor
import _secrets
import _setup


def _ok_proc(out: bytes = b"") -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=out, stderr=b"")


class TestDoctorChecks(unittest.TestCase):
    def test_pinned_tools_flags_outdated_and_passes_current(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            fake_age = bin_dir / "age"
            fake_age_keygen = bin_dir / "age-keygen"
            fake_sops = bin_dir / "sops"
            fake_restic = bin_dir / "restic"
            for p in (fake_age, fake_age_keygen, fake_sops, fake_restic):
                p.write_text("#!/bin/sh\n", encoding="utf-8")
                p.chmod(0o755)

            versions = {
                fake_age: "v1.3.0",  # outdated (< 1.4.0)
                fake_sops: "sops 3.13.3 (latest)",  # current
                fake_restic: "restic 0.21.0 compiled with go1.24",  # newer than pinned
            }
            with (
                mock.patch.object(
                    _common, "required_tools", return_value=["age", "sops", "restic"]
                ),
                mock.patch.object(
                    _common,
                    "find_binary",
                    side_effect=lambda name: {
                        "age": fake_age,
                        "age-keygen": fake_age_keygen,
                        "sops": fake_sops,
                        "restic": fake_restic,
                    }.get(name),
                ),
                mock.patch.object(
                    _setup,
                    "binary_version_line",
                    side_effect=lambda p: versions.get(p, ""),
                ),
            ):
                results = {r.label: r for r in _doctor.check_pinned_tools()}

            self.assertEqual(results["age"].status, "WARN")
            self.assertIn("1.3.0 < pinned v1.4.0", results["age"].detail)
            self.assertEqual(results["age"].hint, "quadlets setup tools age")
            self.assertEqual(results["sops"].status, "OK")
            self.assertEqual(results["restic"].status, "OK")

    def test_symlinks_detects_legacy_top_level_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            xdg_cfg = root / "config"
            xdg_data = root / "share"
            bin_dir = root / "local-bin"
            repo = root / "repo"
            units = repo / "units"
            sysd_src = repo / "manager" / "systemd"
            src_bin = repo / "manager" / "bin"
            units.mkdir(parents=True)
            sysd_src.mkdir(parents=True)
            src_bin.mkdir(parents=True)
            (sysd_src / "quadlets.target").write_text("[Unit]\n", encoding="utf-8")

            sdir = xdg_cfg / "containers" / "systemd"
            sdir.parent.mkdir(parents=True)
            sdir.symlink_to(units)

            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "XDG_CONFIG_HOME": str(xdg_cfg),
                        "XDG_DATA_HOME": str(xdg_data),
                        "QUADLETS_BIN_DIR": str(bin_dir),
                    },
                ),
                mock.patch.object(_common, "UNITS_DIR", units),
                mock.patch.object(_common, "SYSTEMD_SRC_DIR", sysd_src),
                mock.patch.object(_common, "BIN_DIR", src_bin),
                mock.patch.object(_doctor, "is_unit_enabled", return_value=True),
                mock.patch.object(_common, "find_quadlet_bin", return_value="quadlet"),
                mock.patch.object(_common, "run", return_value=_ok_proc()),
            ):
                results = {r.label: r for r in _doctor.check_symlinks_and_systemd()}

            self.assertEqual(results["quadlets symlink"].status, "WARN")
            self.assertIn(
                "legacy top-level symlink", results["quadlets symlink"].detail
            )
            self.assertEqual(results["quadlets symlink"].hint, "quadlets setup link")
            self.assertEqual(results["quadlet syntax"].status, "OK")

    def test_quadlet_syntax_error_fails_doctor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad_proc = subprocess.CompletedProcess(
                args=[],
                returncode=1,
                stdout=b"",
                stderr=b"quadlet-generator[1]: converting bad.container: unsupported key\n",
            )
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "XDG_CONFIG_HOME": str(root / "cfg"),
                        "XDG_DATA_HOME": str(root / "data"),
                        "QUADLETS_BIN_DIR": str(root / "bin"),
                    },
                ),
                mock.patch.object(_common, "UNITS_DIR", root / "units"),
                mock.patch.object(_common, "SYSTEMD_SRC_DIR", root / "sysd"),
                mock.patch.object(_common, "BIN_DIR", root / "srcbin"),
                mock.patch.object(_doctor, "is_unit_enabled", return_value=True),
                mock.patch.object(_common, "find_quadlet_bin", return_value="quadlet"),
                mock.patch.object(_common, "run", return_value=bad_proc),
            ):
                results = {r.label: r for r in _doctor.check_symlinks_and_systemd()}

            self.assertEqual(results["quadlet syntax"].status, "FAIL")
            self.assertIn("unsupported key", results["quadlet syntax"].detail)

    def test_repo_and_secrets_checks_broken_symlink_permissions_and_target_conf(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            xdg_cfg = root / "config"
            repo = root / "repo"
            units = repo / "units"
            units.mkdir(parents=True)
            (repo / "secrets").symlink_to(root / "missing-secrets")
            (repo / ".env").write_text("SECRET_CONFIGURED=0\n", encoding="utf-8")

            with (
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg_cfg)}),
                mock.patch.object(_common, "UNITS_DIR", units),
                mock.patch.object(_common, "SECRETS_DIR", repo / "secrets"),
                mock.patch.object(
                    _common, "SOPS_CONFIG", repo / "secrets" / ".sops.yaml"
                ),
                mock.patch.object(_common, "ENV_FILE", repo / ".env"),
            ):
                results = {r.label: r for r in _doctor.check_repo_and_secrets()}

            self.assertEqual(results["target.conf"].status, "WARN")
            self.assertEqual(results["secrets/"].status, "FAIL")
            self.assertIn("broken symlink", results["secrets/"].detail)
            self.assertEqual(results[".env"].status, "WARN")

            # Now test valid secrets dir with loose age keys.txt permissions
            (repo / "secrets").unlink()
            (repo / "secrets").mkdir()
            (repo / "secrets" / ".sops.yaml").write_text("creation_rules: []\n")
            keys_file = xdg_cfg / "sops" / "age" / "keys.txt"
            keys_file.parent.mkdir(parents=True)
            keys_file.write_text("# public key: age1abc\n", encoding="utf-8")
            keys_file.chmod(0o644)

            with (
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg_cfg)}),
                mock.patch.object(_common, "UNITS_DIR", units),
                mock.patch.object(_common, "SECRETS_DIR", repo / "secrets"),
                mock.patch.object(
                    _common, "SOPS_CONFIG", repo / "secrets" / ".sops.yaml"
                ),
                mock.patch.object(_common, "ENV_FILE", repo / ".env"),
                mock.patch.object(
                    _common, "find_binary", return_value=Path("/usr/bin/sops")
                ),
                mock.patch.object(
                    _secrets,
                    "audit_secrets",
                    return_value=[_secrets.AuditFinding("LOCAL EDITS", ".env")],
                ),
            ):
                results2 = {r.label: r for r in _doctor.check_repo_and_secrets()}

            self.assertEqual(results2["age key"].status, "WARN")
            self.assertIn("should be 0600", results2["age key"].detail)
            self.assertEqual(results2["secrets audit"].status, "WARN")
            self.assertIn("LOCAL EDITS: .env", results2["secrets audit"].detail)

    def test_backups_detects_stale_execstart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            xdg_cfg = root / "config"
            user_dir = xdg_cfg / "systemd" / "user"
            user_dir.mkdir(parents=True)
            repo = root / "repo"
            backups_repo = repo / "backups" / "repo"
            backups_repo.mkdir(parents=True)
            (backups_repo / "local.env.local").write_text(
                "RESTIC_REPOSITORY=/srv/r\n", encoding="utf-8"
            )
            bin_dir = repo / "manager" / "bin"
            (user_dir / "quadlets-backup.service").write_text(
                f"ExecStart={repo}/manager/backup backup\n", encoding="utf-8"
            )
            (user_dir / "quadlets-backup-verify.service").write_text(
                f"ExecStart={bin_dir}/quadlets backup verify\n", encoding="utf-8"
            )

            fresh_props = _ok_proc(
                b"ActiveState=inactive\nResult=success\nExecMainStatus=0\nExecMainExitTimestamp=@1000000\n"
            )
            with (
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg_cfg)}),
                mock.patch.object(_common, "BACKUPS_REPO_DIR", backups_repo),
                mock.patch.object(_common, "BIN_DIR", bin_dir),
                mock.patch.object(_doctor, "is_unit_enabled", return_value=True),
                mock.patch.object(_doctor, "is_unit_active", return_value=False),
                mock.patch.object(_common, "run", return_value=fresh_props),
                mock.patch.object(_doctor.time, "time", return_value=1003600.0),
            ):
                results = {r.label: r for r in _doctor.check_backups()}

            self.assertEqual(results["quadlets-backup.service"].status, "WARN")
            self.assertIn("stale ExecStart", results["quadlets-backup.service"].detail)
            self.assertEqual(results["quadlets-backup-verify.service"].status, "OK")
            self.assertEqual(results["quadlets-backup.timer"].status, "WARN")
            self.assertIn("inactive", results["quadlets-backup.timer"].detail)
            self.assertEqual(results["backup last run"].status, "OK")
            self.assertIn("1h ago", results["backup last run"].detail)

            with (
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg_cfg)}),
                mock.patch.object(_common, "BACKUPS_REPO_DIR", backups_repo),
                mock.patch.object(_common, "BIN_DIR", bin_dir),
                mock.patch.object(_doctor, "is_unit_enabled", return_value=True),
                mock.patch.object(_common, "run", return_value=fresh_props),
                mock.patch.object(
                    _doctor.time, "time", return_value=1000000.0 + 30 * 3600
                ),
            ):
                stale_res = {r.label: r for r in _doctor.check_backups()}
            self.assertEqual(stale_res["backup last run"].status, "WARN")
            self.assertIn("stale", stale_res["backup last run"].detail)

            failed_props = _ok_proc(
                b"ActiveState=failed\nResult=exit-code\nExecMainStatus=1\nExecMainExitTimestamp=@1000000\n"
            )
            with (
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg_cfg)}),
                mock.patch.object(_common, "BACKUPS_REPO_DIR", backups_repo),
                mock.patch.object(_common, "BIN_DIR", bin_dir),
                mock.patch.object(_doctor, "is_unit_enabled", return_value=True),
                mock.patch.object(_common, "run", return_value=failed_props),
            ):
                fail_res = {r.label: r for r in _doctor.check_backups()}
            self.assertEqual(fail_res["backup last run"].status, "FAIL")

    def test_minimalist_repo_has_zero_warnings_in_doctor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            units = repo / "units"
            (units / "container.d").mkdir(parents=True)
            (units / "container.d" / "target.conf").write_text(
                "[Unit]\n", encoding="utf-8"
            )
            with (
                mock.patch.object(_common, "REPO_DIR", repo),
                mock.patch.object(_common, "UNITS_DIR", units),
                mock.patch.object(_common, "SECRETS_DIR", repo / "secrets"),
                mock.patch.object(_common, "ENV_FILE", repo / ".env"),
                mock.patch.object(
                    _common, "BACKUPS_REPO_DIR", repo / "backups" / "repo"
                ),
                mock.patch.object(
                    _common, "BACKUPS_TARGETS_DIR", repo / "backups" / "targets.d"
                ),
            ):
                tools = _doctor.check_pinned_tools()
                sec = _doctor.check_repo_and_secrets()
                bkp = _doctor.check_backups()

            for item in [*tools, *sec, *bkp]:
                self.assertEqual(item.status, "OK", f"Unexpected non-OK: {item}")

    def test_cmd_doctor_exit_code_reflects_failures(self) -> None:
        ok_list = [_doctor.CheckResult("OK", "item", "good")]
        warn_list = [_doctor.CheckResult("WARN", "item", "meh", hint="fix me")]
        fail_list = [_doctor.CheckResult("FAIL", "item", "broken")]

        buf_ok = io.StringIO()
        with (
            mock.patch.object(_doctor, "check_prerequisites", return_value=ok_list),
            mock.patch.object(_doctor, "check_pinned_tools", return_value=warn_list),
            mock.patch.object(
                _doctor, "check_symlinks_and_systemd", return_value=ok_list
            ),
            mock.patch.object(_doctor, "check_repo_and_secrets", return_value=ok_list),
            mock.patch.object(_doctor, "check_backups", return_value=ok_list),
            redirect_stdout(buf_ok),
        ):
            rc_ok = _doctor.cmd_doctor(argparse.Namespace())
        self.assertEqual(rc_ok, 0)
        self.assertIn("0 failure(s)", buf_ok.getvalue())

        buf_fail = io.StringIO()
        with (
            mock.patch.object(_doctor, "check_prerequisites", return_value=fail_list),
            mock.patch.object(_doctor, "check_pinned_tools", return_value=ok_list),
            mock.patch.object(
                _doctor, "check_symlinks_and_systemd", return_value=ok_list
            ),
            mock.patch.object(_doctor, "check_repo_and_secrets", return_value=ok_list),
            mock.patch.object(_doctor, "check_backups", return_value=ok_list),
            redirect_stdout(buf_fail),
        ):
            rc_fail = _doctor.cmd_doctor(argparse.Namespace())
        self.assertEqual(rc_fail, 1)
        self.assertIn("1 failure(s)", buf_fail.getvalue())


if __name__ == "__main__":
    unittest.main()
