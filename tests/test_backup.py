#!/usr/bin/env python3
"""Unit tests for manager/bin/_backup.py (no live containers or restic repos touched)."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import _backup as backup


class TestPureHelpers(unittest.TestCase):
    def test_parse_env_file_comments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "test.env"
            env_file.write_text(
                "\n".join(  # noqa: FLY002
                    [
                        "# comment",
                        "REPO_ENABLED=0 # disabled",
                        "RESTIC_REPOSITORY=s3:https://example.com/bucket # inline",
                        'RESTIC_PASSWORD="p#ss with spaces" # trailing',
                        "PLAIN_HASH=abc#def",
                    ]
                ),
                encoding="utf-8",
            )
            parsed = backup.parse_env_file(env_file)
            self.assertEqual(parsed["REPO_ENABLED"], "0")
            self.assertEqual(
                parsed["RESTIC_REPOSITORY"], "s3:https://example.com/bucket"
            )
            self.assertEqual(parsed["RESTIC_PASSWORD"], "p#ss with spaces")
            self.assertEqual(parsed["PLAIN_HASH"], "abc#def")

    def test_safe_subpath_blocks_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ok = backup.safe_subpath(base, "targets/pg/dbs/app.dump")
            self.assertTrue(ok.is_relative_to(base.resolve()))
            for bad in ("../escape", "/etc/passwd", "targets/../../etc/shadow", ""):
                with self.assertRaises(backup.BackupError):
                    backup.safe_subpath(base, bad)

    def test_query_systemd_reverse_deps_uses_consists_of_and_wanted_by(self) -> None:
        fake = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=b"RequiredBy=a.service\nWantedBy=b.service\nBoundBy=\nConsistsOf=c.service\n",
            stderr=b"",
        )
        with mock.patch.object(subprocess, "run", return_value=fake) as m_run:
            deps = backup.query_systemd_reverse_deps("postgres.service")
        self.assertEqual(deps, ["a.service", "b.service", "c.service"])
        cmd = m_run.call_args[0][0]
        self.assertIn("RequiredBy,WantedBy,BoundBy,ConsistsOf", cmd)
        self.assertNotIn("PartOf", " ".join(cmd))


class TestRepoDiscovery(unittest.TestCase):
    def test_discover_and_select_repos(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp)
            (repo_dir / "repo.env.example").write_text(
                "RESTIC_REPOSITORY=/ignored\n", encoding="utf-8"
            )
            (repo_dir / "local.env").write_text(
                "RESTIC_REPOSITORY=/srv/restic\nRESTIC_PASSWORD=secret\n",
                encoding="utf-8",
            )
            (repo_dir / "r2.env").write_text(
                "REPO_ENABLED=1\nRESTIC_REPOSITORY=s3:https://user:pass@r2.example.com/bucket\n",
                encoding="utf-8",
            )
            (repo_dir / "paused.env").write_text(
                "REPO_ENABLED=0 # paused\nRESTIC_REPOSITORY=/srv/paused\n",
                encoding="utf-8",
            )

            repos = backup.discover_repos(repo_dir)
            self.assertEqual([r.name for r in repos], ["local", "paused", "r2"])
            by_name = {r.name: r for r in repos}
            self.assertTrue(by_name["local"].enabled)
            self.assertFalse(by_name["paused"].enabled)
            self.assertEqual(
                by_name["r2"].display_repository,
                "s3:https://user:***@r2.example.com/bucket",
            )

            enabled = backup.select_repos(None, repo_dir=repo_dir)
            self.assertEqual([r.name for r in enabled], ["local", "r2"])

            explicit = backup.select_repos(["paused"], repo_dir=repo_dir)
            self.assertEqual([r.name for r in explicit], ["paused"])

            with self.assertRaises(backup.BackupError):
                backup.select_repos(["nonexistent"], repo_dir=repo_dir)

    def test_discover_local_env_suffix_and_reject_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp)
            (repo_dir / "nas.env.local").write_text(
                "RESTIC_REPOSITORY=/mnt/nas/restic\n", encoding="utf-8"
            )
            repos = backup.discover_repos(repo_dir)
            self.assertEqual([r.name for r in repos], ["nas"])
            self.assertEqual(repos[0].repository, "/mnt/nas/restic")

            # Duplicate name (.env + .env.local) must raise BackupError
            (repo_dir / "nas.env").write_text(
                "RESTIC_REPOSITORY=/mnt/nas2/restic\n", encoding="utf-8"
            )
            with self.assertRaises(backup.BackupError):
                backup.discover_repos(repo_dir)


class TestQuadletAndTargetDiscovery(unittest.TestCase):
    def test_parse_quadlets_and_targets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            units = root / "units"
            targets_d = root / "targets.d"
            (units / "core" / "postgres").mkdir(parents=True)
            (units / "core" / "valkey").mkdir(parents=True)
            (units / "core" / "valkey2").mkdir(parents=True)
            (units / "apps" / "windmill").mkdir(parents=True)
            targets_d.mkdir(parents=True)

            (units / "core" / "postgres" / "postgres.container").write_text(
                "[Container]\nContainerName=postgres\nImage=docker.io/postgres:18\n"
                "Label=backup.engine=postgres\nLabel=backup.superuser=pgadmin\n",
                encoding="utf-8",
            )
            (units / "core" / "valkey" / "valkey.container").write_text(
                "[Container]\nContainerName=valkey\nImage=docker.io/valkey/valkey:9\n"
                "Volume=valkey-data.volume:/data\nLabel=backup.engine=valkey\n",
                encoding="utf-8",
            )
            (units / "core" / "valkey" / "valkey-data.volume").write_text(
                "[Volume]\nVolumeName=valkey-data\n",
                encoding="utf-8",
            )
            (units / "core" / "valkey2" / "valkey2.container").write_text(
                "[Container]\nVolume=cache.volume:/data\nLabel=backup.engine=valkey\nLabel=backup.name=valkey2\n",
                encoding="utf-8",
            )
            (units / "apps" / "windmill" / "windmill-server.container").write_text(
                '[Container]\nContainerName=windmill-server\nLabel=backup.database="postgres:windmill"\n',
                encoding="utf-8",
            )
            (units / "apps" / "windmill" / "windmill-worker.container").write_text(
                "[Container]\nContainerName=windmill-worker\nLabel=backup.database=postgres:windmill\n",
                encoding="utf-8",
            )
            (targets_d / "ext-db.json").write_text(
                json.dumps(
                    {
                        "name": "ext-db",
                        "engine": "postgres",
                        "runner": "docker-sudo",
                        "container": "ext-db",
                        "optional": True,
                        "dependents": ["ext-app"],
                    }
                ),
                encoding="utf-8",
            )

            quadlets = backup.discover_quadlets(units)
            targets = backup.discover_targets(units, targets_d, quadlets=quadlets)
            self.assertEqual(
                [t.name for t in targets], ["ext-db", "postgres", "valkey", "valkey2"]
            )
            by_name = {t.name: t for t in targets}
            self.assertEqual(by_name["postgres"].superuser, "pgadmin")
            self.assertEqual(
                backup.PostgresEngine._superuser(by_name["postgres"], mock.MagicMock()),
                "pgadmin",
            )
            self.assertEqual(by_name["valkey"].volume, "valkey-data")
            self.assertEqual(by_name["valkey"].image, "docker.io/valkey/valkey:9")
            # Default Quadlet container and volume naming when ContainerName=/VolumeName= are not set
            self.assertEqual(by_name["valkey2"].container, "systemd-valkey2")
            self.assertEqual(by_name["valkey2"].volume, "systemd-cache")
            self.assertTrue(by_name["ext-db"].optional)

            podman_rt = backup.get_runtime("podman")
            docker_rt = backup.get_runtime("docker-sudo")

            # Single-DB dependent resolution uses backup.database labels (even when quoted)
            wm_deps = podman_rt.resolve_dependents(
                by_name["postgres"], "windmill", quadlets
            )
            self.assertEqual(
                wm_deps, ["windmill-server.service", "windmill-worker.service"]
            )

            # Docker target uses declared dependents
            ext_deps = docker_rt.resolve_dependents(by_name["ext-db"], None, quadlets)
            self.assertEqual(ext_deps, ["ext-app"])

            # Full cluster falls back to systemd reverse deps
            with mock.patch.object(
                backup,
                "query_systemd_reverse_deps",
                return_value=["forgejo.service", "windmill-server.service"],
            ) as m_rev:
                full_deps = podman_rt.resolve_dependents(
                    by_name["postgres"], None, quadlets
                )
                self.assertEqual(
                    full_deps, ["forgejo.service", "windmill-server.service"]
                )
                m_rev.assert_called_once_with("postgres.service")

            # Unlabeled single DB also falls back safely to systemd reverse deps
            with mock.patch.object(
                backup, "query_systemd_reverse_deps", return_value=["forgejo.service"]
            ):
                fallback_deps = podman_rt.resolve_dependents(
                    by_name["postgres"], "unlabeled", quadlets
                )
                self.assertEqual(fallback_deps, ["forgejo.service"])

    def test_invalid_target_json_raises_backup_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            targets_d = Path(tmp) / "targets.d"
            targets_d.mkdir()
            (targets_d / "bad.json").write_text(
                '{"name": "x", "engine": "mysql"}', encoding="utf-8"
            )
            with self.assertRaises(backup.BackupError):
                backup.discover_targets(Path(tmp) / "units", targets_d, quadlets=[])

    def test_podman_runtime_is_present_for_stopped_quadlet(self) -> None:
        rt = backup.PodmanQuadletRuntime()
        target = backup.BackupTarget(
            name="valkey",
            engine="valkey",
            runner="podman",
            container="valkey",
            unit="valkey.service",
        )
        loaded_proc = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=b"loaded\n", stderr=b""
        )
        with mock.patch.object(subprocess, "run", return_value=loaded_proc):
            self.assertTrue(rt.is_present(target))


class TestManifestAndRestorePlan(unittest.TestCase):
    def _sample_manifest(self, root: Path) -> dict:
        pg_dir = root / "targets" / "postgres" / "dbs"
        pg_dir.mkdir(parents=True)
        globals_path = root / "targets" / "postgres" / "globals.sql"
        globals_data = b"-- globals\n"
        globals_path.write_bytes(globals_data)

        dump_path = pg_dir / "forgejo.dump"
        dump_data = b"PGDMP-fake-payload"
        dump_path.write_bytes(dump_data)

        return {
            "schema_version": 1,
            "created_at": "2026-12-04T03:15:00+07:00",
            "hostname": "vps",
            "arch": "aarch64",
            "targets": {
                "postgres": {
                    "engine": "postgres",
                    "engine_version": "18.1",
                    "runner": "podman",
                    "container": "postgres",
                    "unit": "postgres.service",
                    "superuser": "postgres",
                    "globals": {
                        "path": "targets/postgres/globals.sql",
                        "bytes": len(globals_data),
                        "sha256": hashlib.sha256(globals_data).hexdigest(),
                    },
                    "databases": {
                        "forgejo": {
                            "owner": "forgejo",
                            "path": "targets/postgres/dbs/forgejo.dump",
                            "bytes": len(dump_data),
                            "sha256": hashlib.sha256(dump_data).hexdigest(),
                        }
                    },
                }
            },
        }

    def test_verify_checksums_pass_and_detect_corruption(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = self._sample_manifest(root)
            quadlet = backup.QuadletInfo(
                path=Path("forgejo.container"),
                unit_name="forgejo.service",
                container_name="forgejo",
                labels={"backup.database": "postgres:forgejo"},
                volumes=[],
            )
            pg_target = backup.BackupTarget(
                name="postgres",
                engine="postgres",
                runner="podman",
                container="postgres",
                unit="postgres.service",
            )

            with mock.patch.object(backup, "is_unit_active", return_value=True):
                steps = backup.build_restore_plan(
                    manifest, "postgres:forgejo", {"postgres": pg_target}, [quadlet]
                )

            self.assertEqual(len(steps), 1)
            self.assertFalse(steps[0].apply_globals)
            self.assertEqual(steps[0].dependent_services, ["forgejo.service"])
            self.assertEqual(steps[0].active_dependents, ["forgejo.service"])

            # Checksum verification succeeds
            backup.verify_extracted_files(root, steps)

            # Corrupt file -> must raise BackupError
            (root / "targets" / "postgres" / "dbs" / "forgejo.dump").write_bytes(
                b"corrupted!"
            )
            with self.assertRaises(backup.BackupError):
                backup.verify_extracted_files(root, steps)

    def test_unknown_db_raises_clear_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = self._sample_manifest(Path(tmp))
            with self.assertRaises(backup.BackupError):
                backup.build_restore_plan(manifest, "postgres:doesnotexist", {}, [])

    def test_resolve_restore_inputs_dry_run_skips_repo_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_dir = root / "repo"
            repo_dir.mkdir()
            (repo_dir / "a.env").write_text(
                "RESTIC_REPOSITORY=/tmp/a\n", encoding="utf-8"
            )
            (repo_dir / "b.env").write_text(
                "RESTIC_REPOSITORY=/tmp/b\n", encoding="utf-8"
            )
            args = argparse.Namespace(
                repo=None,
                snapshot=None,
                target="postgres:forgejo",
                dry_run=True,
                yes=False,
            )
            fake_snap = {
                "id": "12345678",
                "short_id": "12345678",
                "paths": ["/staging"],
            }
            fake_manifest = {"schema_version": 1, "targets": {}}
            with (
                mock.patch.object(backup, "REPO_ENVS_DIR", repo_dir),
                mock.patch.object(backup, "prompt_choice") as m_prompt,
                mock.patch.object(
                    backup.ResticClient, "resolve_snapshot", return_value=fake_snap
                ),
                mock.patch.object(
                    backup.ResticClient, "read_manifest", return_value=fake_manifest
                ),
            ):
                repo, _, _, _, spec = backup.resolve_restore_inputs(
                    args, restic_bin="/usr/bin/restic", is_tty=True
                )
            m_prompt.assert_not_called()
            self.assertEqual(repo.name, "a")
            self.assertEqual(spec, "postgres:forgejo")


class TestResticClientAndMultiRepo(unittest.TestCase):
    def test_extract_passes_include_flags(self) -> None:
        repo = backup.RepoConfig(
            name="local",
            env_path=Path("/tmp/local.env"),
            enabled=True,
            repository="/tmp/r",
            display_repository="/tmp/r",
        )
        client = backup.ResticClient(repo, binary="/usr/bin/restic")
        snap = {"id": "abcdef12", "short_id": "abcdef12", "paths": ["/srv/staging"]}
        with mock.patch.object(backup, "run") as m_run:
            client.extract(
                snap, Path("/tmp/out"), include_paths=["targets/pg/dbs/app.dump"]
            )
        cmd = m_run.call_args[0][0]
        self.assertEqual(
            cmd,
            [
                "/usr/bin/restic",
                "restore",
                "abcdef12:/srv/staging",
                "--target",
                "/tmp/out",
                "--include",
                "/targets/pg/dbs/app.dump",
            ],
        )

    def test_ensure_initialized_runs_init_on_exit_10(self) -> None:
        repo = backup.RepoConfig(
            name="local",
            env_path=Path("/tmp/local.env"),
            enabled=True,
            repository="/tmp/r",
            display_repository="/tmp/r",
        )
        client = backup.ResticClient(repo, binary="/usr/bin/restic")
        missing = subprocess.CompletedProcess(
            args=[], returncode=10, stdout=b"", stderr=b"not found"
        )
        ok = subprocess.CompletedProcess(args=[], returncode=0, stdout=b"", stderr=b"")
        with mock.patch.object(backup, "run", side_effect=[missing, ok]) as m_run:
            client.ensure_initialized()
        self.assertEqual(m_run.call_count, 2)
        self.assertEqual(m_run.call_args_list[1][0][0], ["/usr/bin/restic", "init"])

    def test_cmd_backup_continues_after_repo_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_dir = root / "repo"
            repo_dir.mkdir()
            (repo_dir / "a.env").write_text(
                "RESTIC_REPOSITORY=/tmp/a\n", encoding="utf-8"
            )
            (repo_dir / "b.env").write_text(
                "RESTIC_REPOSITORY=/tmp/b\n", encoding="utf-8"
            )
            args = argparse.Namespace(repo=None, start_stopped=False)
            calls: list[str] = []

            def fake_backup(self_client: backup.ResticClient, _staging: Path) -> None:
                calls.append(self_client.repo.name)
                if self_client.repo.name == "a":
                    raise backup.BackupError("network down")

            with (
                mock.patch.object(backup, "REPO_ENVS_DIR", repo_dir),
                mock.patch.object(
                    backup, "get_backup_dir", return_value=root / "backup"
                ),
                mock.patch.object(
                    backup, "find_restic", return_value="/usr/bin/restic"
                ),
                mock.patch.object(backup, "do_dump", return_value={}),
                mock.patch.object(backup, "do_cleanup") as m_clean,
                mock.patch.object(
                    backup.ResticClient,
                    "backup",
                    autospec=True,
                    side_effect=fake_backup,
                ),
                self.assertRaises(backup.BackupError) as ctx,
            ):
                backup.cmd_backup(args)
            self.assertEqual(calls, ["a", "b"])
            self.assertIn("failed: a", str(ctx.exception))
            self.assertIn("succeeded: b", str(ctx.exception))
            m_clean.assert_called_once()


class TestStartStoppedDump(unittest.TestCase):
    def test_start_stopped_starts_dumps_and_stops_even_on_error(self) -> None:
        pg = backup.BackupTarget(
            name="postgres",
            engine="postgres",
            runner="podman",
            container="postgres",
            unit="postgres.service",
        )
        vk = backup.BackupTarget(
            name="valkey",
            engine="valkey",
            runner="podman",
            container="valkey",
            unit="valkey.service",
        )
        fake_rt = mock.MagicMock()
        fake_rt.is_running.return_value = False
        fake_rt.is_present.return_value = True
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(backup, "discover_targets", return_value=[pg, vk]),
            mock.patch.object(backup, "get_runtime", return_value=fake_rt),
            mock.patch.object(backup.PostgresEngine, "wait_ready") as m_pg_wait,
            mock.patch.object(backup.ValkeyEngine, "wait_ready") as m_vk_wait,
            mock.patch.object(
                backup.PostgresEngine, "dump", return_value={"engine": "postgres"}
            ),
            mock.patch.object(
                backup.ValkeyEngine, "dump", side_effect=backup.BackupError("boom")
            ),
        ):
            with self.assertRaises(backup.BackupError):
                backup.do_dump(Path(tmp), start_stopped=True)
            self.assertEqual(fake_rt.start.call_count, 2)
            self.assertEqual(m_pg_wait.call_count, 1)
            self.assertEqual(m_vk_wait.call_count, 1)
            self.assertEqual(fake_rt.stop.call_count, 2)

    def test_preflight_fails_before_dumping_if_any_required_target_stopped(
        self,
    ) -> None:
        pg = backup.BackupTarget(
            name="postgres",
            engine="postgres",
            runner="podman",
            container="postgres",
            unit="postgres.service",
        )
        vk = backup.BackupTarget(
            name="valkey",
            engine="valkey",
            runner="podman",
            container="valkey",
            unit="valkey.service",
        )
        fake_rt = mock.MagicMock()
        fake_rt.is_running.side_effect = [True, False]
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(backup, "discover_targets", return_value=[pg, vk]),
            mock.patch.object(backup, "get_runtime", return_value=fake_rt),
            mock.patch.object(backup.PostgresEngine, "dump") as m_pg_dump,
        ):
            with self.assertRaises(backup.BackupError) as ctx:
                backup.do_dump(Path(tmp), start_stopped=False)
            self.assertIn("valkey", str(ctx.exception))
            m_pg_dump.assert_not_called()
            self.assertFalse((Path(tmp) / "staging").exists())


class TestRestoreExecutionSafety(unittest.TestCase):
    def test_postgres_restore_streams_and_leaves_dependents_stopped_on_error(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            extract = Path(tmp)
            dump = extract / "targets" / "postgres" / "dbs" / "app.dump"
            dump.parent.mkdir(parents=True)
            dump.write_bytes(b"PGDMP")

            target = backup.BackupTarget(
                name="postgres",
                engine="postgres",
                runner="podman",
                container="postgres",
                unit="postgres.service",
            )
            step = backup.RestorePlan(
                target=target,
                only_db="app",
                files=[{"path": "targets/postgres/dbs/app.dump", "bytes": 5}],
                total_bytes=5,
                apply_globals=False,
                dependent_services=["app.service"],
                active_dependents=["app.service"],
            )
            meta = {
                "engine": "postgres",
                "superuser": "postgres",
                "databases": {
                    "app": {"owner": "app", "path": "targets/postgres/dbs/app.dump"}
                },
            }
            fake_rt = mock.MagicMock()
            fake_rt.exec_cmd.side_effect = lambda _t, *a, **kw: [
                "podman",
                "exec",
                *(["-i"] if kw.get("interactive") else []),
                "postgres",
                *a,
            ]

            with (
                mock.patch.object(
                    backup.PostgresEngine, "_superuser", return_value="postgres"
                ),
                mock.patch.object(backup.PostgresEngine, "wait_ready"),
                mock.patch.object(
                    backup,
                    "run",
                    side_effect=[
                        subprocess.CompletedProcess(
                            args=[], returncode=0, stdout=b"", stderr=b""
                        ),
                        backup.BackupError("pg_restore failed"),
                    ],
                ) as m_run,
                self.assertRaises(backup.BackupError),
            ):
                backup.PostgresEngine().restore(step, meta, extract, fake_rt)

            # First call was psql DROP/CREATE using -v variables; second was pg_restore with stdin file handle
            psql_cmd = m_run.call_args_list[0][0][0]
            self.assertIn("db=app", psql_cmd)
            self.assertIn("owner=app", psql_cmd)
            self.assertIn(
                b'DROP DATABASE IF EXISTS :"db" WITH (FORCE);',
                m_run.call_args_list[0][1]["input_bytes"],
            )
            self.assertIsNotNone(m_run.call_args_list[1][1]["stdin"])

            # Dependent was stopped and NOT restarted on failure
            fake_rt.stop_dependent.assert_called_once_with("app.service")
            fake_rt.start_dependent.assert_not_called()

    def test_valkey_restore_skips_aof_when_disabled_in_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            extract = Path(tmp)
            rdb = extract / "targets" / "valkey" / "dump.rdb"
            rdb.parent.mkdir(parents=True)
            rdb.write_bytes(b"REDIS0011")

            target = backup.BackupTarget(
                name="valkey",
                engine="valkey",
                runner="podman",
                container="valkey",
                unit="valkey.service",
                volume="valkey-data",
                image="docker.io/valkey/valkey:9",
            )
            step = backup.RestorePlan(
                target=target,
                only_db=None,
                files=[{"path": "targets/valkey/dump.rdb", "bytes": 9}],
                total_bytes=9,
                apply_globals=False,
                dependent_services=[],
                active_dependents=[],
            )
            meta = {
                "engine": "valkey",
                "volume": "valkey-data",
                "appendonly": False,
                "rdb": {"path": "targets/valkey/dump.rdb"},
            }
            fake_rt = mock.MagicMock()
            fake_rt.is_present.return_value = True
            fake_rt.is_running.return_value = False
            fake_rt.run_volume_cmd.side_effect = lambda vol, img, *a, **kw: [
                "podman",
                "run",
                vol,
                img,
                *a,
            ]

            with (
                mock.patch.object(backup.ValkeyEngine, "wait_ready"),
                mock.patch.object(
                    backup.ValkeyEngine, "_query_keyspace", return_value=(4, 2)
                ),
                mock.patch.object(backup, "run") as m_run,
            ):
                backup.ValkeyEngine().restore(step, meta, extract, fake_rt)

            # Only the RDB stream call ran; AOF regeneration was skipped
            self.assertEqual(m_run.call_count, 1)
            self.assertIsNotNone(m_run.call_args[1]["stdin"])

    def test_valkey_restore_passes_custom_filenames_and_rejects_unsafe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            extract = Path(tmp)
            rdb = extract / "targets" / "valkey" / "dump.rdb"
            rdb.parent.mkdir(parents=True)
            rdb.write_bytes(b"REDIS0011")

            target = backup.BackupTarget(
                name="valkey",
                engine="valkey",
                runner="podman",
                container="valkey",
                unit="valkey.service",
                volume="valkey-data",
                image="docker.io/valkey/valkey:9",
            )
            step = backup.RestorePlan(
                target=target,
                only_db=None,
                files=[{"path": "targets/valkey/dump.rdb", "bytes": 9}],
                total_bytes=9,
                apply_globals=False,
                dependent_services=[],
                active_dependents=[],
            )
            fake_rt = mock.MagicMock()
            fake_rt.is_present.return_value = True
            fake_rt.is_running.return_value = False
            fake_rt.run_volume_cmd.side_effect = lambda vol, img, *a, **kw: [
                "podman",
                "run",
                vol,
                img,
                *a,
            ]

            bad_meta = {
                "engine": "valkey",
                "dbfilename": "../evil.rdb",
                "rdb": {"path": "targets/valkey/dump.rdb"},
            }
            with self.assertRaises(backup.BackupError):
                backup.ValkeyEngine().restore(step, bad_meta, extract, fake_rt)

            good_meta = {
                "engine": "valkey",
                "dbfilename": "custom.rdb",
                "appenddirname": "customaof",
                "appendonly": True,
                "aof_use_rdb_preamble": False,
                "keys": 10,
                "persistent_keys": 5,
                "rdb": {"path": "targets/valkey/dump.rdb"},
            }
            with (
                mock.patch.object(backup.ValkeyEngine, "wait_ready"),
                mock.patch.object(
                    backup.ValkeyEngine, "_query_keyspace", return_value=(6, 5)
                ),
                mock.patch.object(backup, "run") as m_run,
            ):
                backup.ValkeyEngine().restore(step, good_meta, extract, fake_rt)

            self.assertEqual(m_run.call_count, 2)
            aof_cmd = m_run.call_args_list[1][0][0]
            self.assertEqual(aof_cmd[-3:], ["custom.rdb", "customaof", "no"])
            self.assertIn("valkey-cli -e -s", aof_cmd[-5])
            self.assertNotIn("SHUTDOWN NOSAVE || true", aof_cmd[-5])

    def test_parse_valkey_keyspace(self) -> None:
        info = "# Keyspace\ndb0:keys=8,expires=4,avg_ttl=29008\ndb1:keys=3,expires=0,avg_ttl=0\n"
        self.assertEqual(backup.ValkeyEngine.parse_keyspace(info), (11, 7))


class TestScheduleDisable(unittest.TestCase):
    def test_schedule_disable_removes_units_and_disables_timers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            xdg_cfg = root / "config"
            systemd_dir = xdg_cfg / "systemd" / "user"
            (systemd_dir / "podman-auto-update.timer.d").mkdir(parents=True)
            (systemd_dir / "podman-auto-update.service.d").mkdir(parents=True)

            created = [
                systemd_dir / "quadlets-backup.service",
                systemd_dir / "quadlets-backup-verify.service",
                systemd_dir / "quadlets-backup.timer",
                systemd_dir / "quadlets-backup-verify.timer",
                systemd_dir / "podman-auto-update.timer.d" / "schedule.conf",
                systemd_dir / "podman-auto-update.service.d" / "order.conf",
            ]
            for path in created:
                path.write_text("unit\n", encoding="utf-8")

            args = argparse.Namespace(no_start=False, disable=True)
            with (
                mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": str(xdg_cfg)}),
                mock.patch.object(backup, "run") as m_run,
            ):
                rc = backup.cmd_schedule(args)

            self.assertEqual(rc, 0)
            for path in created:
                self.assertFalse(path.exists(), f"Expected {path} to be removed")
            self.assertEqual(
                m_run.call_args_list[0][0][0],
                [
                    "systemctl",
                    "--user",
                    "disable",
                    "--now",
                    "quadlets-backup.timer",
                    "quadlets-backup-verify.timer",
                ],
            )
            self.assertEqual(
                m_run.call_args_list[1][0][0], ["systemctl", "--user", "daemon-reload"]
            )

    def test_schedule_renders_manager_dir_and_links_timers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            mgr = repo / "manager"
            systemd_src = mgr / "systemd"
            systemd_user = root / "xdg" / "systemd" / "user"

            for d in (
                systemd_src / "podman-auto-update.timer.d",
                systemd_src / "podman-auto-update.service.d",
            ):
                d.mkdir(parents=True, exist_ok=True)

            (systemd_src / "quadlets-backup.service.in").write_text(
                "WorkingDirectory=@REPO_DIR@\nExecStart=@MANAGER_DIR@/bin/quadlets backup run\n",
                encoding="utf-8",
            )
            (systemd_src / "quadlets-backup-verify.service.in").write_text(
                "WorkingDirectory=@REPO_DIR@\nExecStart=@MANAGER_DIR@/bin/quadlets backup verify\n",
                encoding="utf-8",
            )
            (systemd_src / "quadlets-backup.timer").write_text(
                "default-timer\n", encoding="utf-8"
            )
            (systemd_src / "quadlets-backup-verify.timer").write_text(
                "default-verify\n", encoding="utf-8"
            )
            (systemd_src / "podman-auto-update.timer.d" / "schedule.conf").write_text(
                "sched\n", encoding="utf-8"
            )
            (systemd_src / "podman-auto-update.service.d" / "order.conf").write_text(
                "order\n", encoding="utf-8"
            )

            args = argparse.Namespace(disable=False, no_start=True)
            with (
                mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": str(root / "xdg")}),
                mock.patch.object(backup, "REPO_DIR", repo),
                mock.patch.object(backup, "MANAGER_DIR", mgr),
                mock.patch.object(backup, "SYSTEMD_SRC_DIR", systemd_src),
                mock.patch.object(backup, "run"),
            ):
                rc = backup.cmd_schedule(args)

            self.assertEqual(rc, 0)
            rendered = (systemd_user / "quadlets-backup.service").read_text(
                encoding="utf-8"
            )
            self.assertIn(f"WorkingDirectory={repo}", rendered)
            self.assertIn(f"ExecStart={mgr}/bin/quadlets backup run", rendered)
            self.assertEqual(
                (systemd_user / "quadlets-backup.timer").resolve(),
                (systemd_src / "quadlets-backup.timer").resolve(),
            )
            self.assertEqual(
                (systemd_user / "quadlets-backup-verify.timer").resolve(),
                (systemd_src / "quadlets-backup-verify.timer").resolve(),
            )


class TestBackupExport(unittest.TestCase):
    def test_detect_mode_and_validate_destination(self) -> None:
        self.assertEqual(backup.detect_export_mode(Path("out.tar.gz")), "tar")
        self.assertEqual(backup.detect_export_mode(Path("out.tgz")), "tar")
        self.assertEqual(backup.detect_export_mode(Path("app.dump")), "raw")
        self.assertEqual(backup.detect_export_mode(Path("dump.rdb")), "raw")
        self.assertEqual(backup.detect_export_mode(Path("out-dir")), "dir")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            existing_file = root / "app.dump"
            existing_file.write_bytes(b"old")
            with self.assertRaises(backup.BackupError):
                backup.validate_export_destination(existing_file, "raw", force=False)
            backup.validate_export_destination(existing_file, "raw", force=True)

            non_empty = root / "dir"
            non_empty.mkdir()
            (non_empty / "x").write_text("hi", encoding="utf-8")
            with self.assertRaises(backup.BackupError):
                backup.validate_export_destination(non_empty, "dir", force=False)
            backup.validate_export_destination(non_empty, "dir", force=True)

    def test_snapshot_export_raw_tar_and_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dump_bytes = b"PGDMP-forgejo-payload"
            globals_bytes = b"-- globals\n"
            manifest = {
                "schema_version": 1,
                "created_at": "2026-12-29T03:15:00+07:00",
                "hostname": "vps",
                "arch": "aarch64",
                "targets": {
                    "postgres": {
                        "engine": "postgres",
                        "runner": "podman",
                        "container": "postgres",
                        "globals": {
                            "path": "targets/postgres/globals.sql",
                            "bytes": len(globals_bytes),
                            "sha256": hashlib.sha256(globals_bytes).hexdigest(),
                        },
                        "databases": {
                            "forgejo": {
                                "owner": "forgejo",
                                "path": "targets/postgres/dbs/forgejo.dump",
                                "bytes": len(dump_bytes),
                                "sha256": hashlib.sha256(dump_bytes).hexdigest(),
                            }
                        },
                    }
                },
            }
            fake_repo = backup.RepoConfig(
                name="local",
                env_path=root / "local.env.local",
                enabled=True,
                repository="/srv/r",
                display_repository="/srv/r",
            )
            fake_snap = {"id": "abcdef123456", "short_id": "abcdef12", "paths": ["/s"]}
            fake_client = mock.MagicMock(spec=backup.ResticClient)

            def fake_extract(
                _snap: dict, out_dir: Path, include_paths: list[str]
            ) -> None:
                for rel in include_paths:
                    dst = out_dir / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(
                        dump_bytes if rel.endswith(".dump") else globals_bytes
                    )

            fake_client.extract.side_effect = fake_extract

            # 1. Raw single-DB .dump export
            raw_out = root / "forgejo.dump"
            args_raw = argparse.Namespace(
                live=False,
                repo="local",
                snapshot="latest",
                target="postgres:forgejo",
                output=str(raw_out),
                start_stopped=False,
                force=False,
            )
            buf = io.StringIO()
            with (
                mock.patch.object(
                    backup, "find_restic", return_value="/usr/bin/restic"
                ),
                mock.patch.object(backup, "get_backup_dir", return_value=root / "bkp"),
                mock.patch.object(
                    backup,
                    "resolve_restore_inputs",
                    return_value=(
                        fake_repo,
                        fake_client,
                        fake_snap,
                        manifest,
                        "postgres:forgejo",
                    ),
                ),
                redirect_stdout(buf),
            ):
                rc = backup.cmd_export(args_raw)
            self.assertEqual(rc, 0)
            self.assertEqual(raw_out.read_bytes(), dump_bytes)

            # 2. Archive (.tar.gz) export contains filtered manifest + dump
            tar_out = root / "forgejo.tar.gz"
            args_tar = argparse.Namespace(
                live=False,
                repo="local",
                snapshot="latest",
                target="postgres:forgejo",
                output=str(tar_out),
                start_stopped=False,
                force=False,
            )
            with (
                mock.patch.object(
                    backup, "find_restic", return_value="/usr/bin/restic"
                ),
                mock.patch.object(backup, "get_backup_dir", return_value=root / "bkp"),
                mock.patch.object(
                    backup,
                    "resolve_restore_inputs",
                    return_value=(
                        fake_repo,
                        fake_client,
                        fake_snap,
                        manifest,
                        "postgres:forgejo",
                    ),
                ),
                redirect_stdout(io.StringIO()),
            ):
                rc_tar = backup.cmd_export(args_tar)
            self.assertEqual(rc_tar, 0)
            with tarfile.open(tar_out, "r:gz") as tf:
                names = sorted(tf.getnames())
                self.assertEqual(
                    names, ["manifest.json", "targets/postgres/dbs/forgejo.dump"]
                )
                mf_file = tf.extractfile("manifest.json")
                assert mf_file is not None
                mf = json.loads(mf_file.read().decode("utf-8"))
                self.assertNotIn("globals", mf["targets"]["postgres"])

            # 3. Raw export rejects multi-file target (all -> globals.sql + forgejo.dump)
            args_bad_raw = argparse.Namespace(
                live=False,
                repo="local",
                snapshot="latest",
                target="all",
                output=str(root / "bad.dump"),
                start_stopped=False,
                force=False,
            )
            with (
                mock.patch.object(
                    backup, "find_restic", return_value="/usr/bin/restic"
                ),
                mock.patch.object(
                    backup,
                    "resolve_restore_inputs",
                    return_value=(fake_repo, fake_client, fake_snap, manifest, "all"),
                ),
                self.assertRaises(backup.BackupError),
            ):
                backup.cmd_export(args_bad_raw)

    def test_live_export_scoped_single_db_and_flag_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Flag guards
            with self.assertRaises(backup.BackupError):
                backup.cmd_export(
                    argparse.Namespace(
                        live=True,
                        repo="local",
                        snapshot=None,
                        target="all",
                        output=None,
                        start_stopped=False,
                        force=False,
                    )
                )
            with self.assertRaises(backup.BackupError):
                backup.cmd_export(
                    argparse.Namespace(
                        live=False,
                        repo=None,
                        snapshot=None,
                        target="all",
                        output=None,
                        start_stopped=True,
                        force=False,
                    )
                )

            # Live export works without restic and writes directory output
            dir_out = root / "exported"

            def fake_do_dump(
                _bkp_dir: Path,
                *,
                start_stopped: bool = False,
                target_spec: str = "all",
                staging_dir: Path | None = None,
            ) -> dict:
                assert staging_dir is not None
                assert target_spec == "postgres:app"
                p = staging_dir / "targets" / "postgres" / "dbs" / "app.dump"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"PGDMP-live")
                return {
                    "schema_version": 1,
                    "created_at": "2026-12-29T10:00:00+07:00",
                    "hostname": "vps",
                    "arch": "aarch64",
                    "targets": {
                        "postgres": {
                            "engine": "postgres",
                            "runner": "podman",
                            "container": "postgres",
                            "databases": {
                                "app": {
                                    "owner": "app",
                                    "path": "targets/postgres/dbs/app.dump",
                                    "bytes": 10,
                                    "sha256": hashlib.sha256(b"PGDMP-live").hexdigest(),
                                }
                            },
                        }
                    },
                }

            args_live = argparse.Namespace(
                live=True,
                repo=None,
                snapshot=None,
                target="postgres:app",
                output=str(dir_out),
                start_stopped=False,
                force=False,
            )
            with (
                mock.patch.object(
                    backup,
                    "find_restic",
                    side_effect=AssertionError("restic not needed"),
                ),
                mock.patch.object(backup, "get_backup_dir", return_value=root / "bkp"),
                mock.patch.object(backup, "do_dump", side_effect=fake_do_dump),
                redirect_stdout(io.StringIO()),
            ):
                rc = backup.cmd_export(args_live)

            self.assertEqual(rc, 0)
            self.assertEqual(
                (dir_out / "targets" / "postgres" / "dbs" / "app.dump").read_bytes(),
                b"PGDMP-live",
            )
            self.assertTrue((dir_out / "manifest.json").is_file())


if __name__ == "__main__":
    unittest.main()
