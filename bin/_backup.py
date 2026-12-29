#!/usr/bin/env python3
"""Database backup management for Podman Quadlets powered by restic."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import fcntl
import hashlib
import json
import logging
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Generator, Sequence
from pathlib import Path
from typing import Any, BinaryIO, Literal, Protocol, TypeGuard, get_args

BIN_DIR = Path(__file__).resolve().parent
MANAGER_DIR = BIN_DIR.parent
REPO_DIR = MANAGER_DIR.parent
UNITS_DIR = REPO_DIR / "units"
ENV_FILE = REPO_DIR / ".env"
REPO_ENVS_DIR = REPO_DIR / "backups" / "repo"
TARGETS_D_DIR = REPO_DIR / "backups" / "targets.d"
SYSTEMD_SRC_DIR = MANAGER_DIR / "systemd"

SCHEMA_VERSION = 1

# restic policy and retention settings
RESTIC_HOST = "quadlets-backups"
RESTIC_TAG = "database"
RESTIC_RETRY_LOCK = "5m"
RESTIC_CHECK_SUBSET = "5%"
# TODO: we can make this configurable per repo
RETENTION_DAILY = 7
RETENTION_WEEKLY = 4
RETENTION_MONTHLY = 2

Engine = Literal["postgres", "valkey"]
Runner = Literal["podman", "docker-sudo"]

VALID_ENGINES: tuple[Engine, ...] = get_args(Engine)
VALID_RUNNERS: tuple[Runner, ...] = get_args(Runner)


def is_engine(value: Any) -> TypeGuard[Engine]:
    return isinstance(value, str) and value in VALID_ENGINES


def is_runner(value: Any) -> TypeGuard[Runner]:
    return isinstance(value, str) and value in VALID_RUNNERS


logger = logging.getLogger("quadlets.backup")


class BackupError(RuntimeError):
    """Expected operational error shown cleanly without a traceback."""


class _ConsoleFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        ts = self.formatTime(record, "%Y-%m-%d %H:%M:%S")
        msg = record.getMessage()
        if record.levelno == logging.INFO:
            return f"[{ts}] {msg}"
        return f"[{ts}] {record.levelname}: {msg}"


def configure_logging() -> None:
    root = logging.getLogger("quadlets.backup")
    root.setLevel(logging.INFO)
    root.handlers.clear()

    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(logging.INFO)
    handler.setFormatter(_ConsoleFormatter())
    root.addHandler(handler)


# ---------------------------------------------------------------------------
# Configuration & pure helpers
# ---------------------------------------------------------------------------


def unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        return value[1:-1]
    return value


def format_bytes(num: int) -> str:
    size = float(num)
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    for unit in units[:-1]:
        if size < 1024.0:
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} {units[-1]}"


def redact_repo_url(url: str) -> str:
    if not url:
        return "(unset)"
    return re.sub(r"(://[^:/@\s]+):([^@\s]+)@", r"\1:***@", url)


def sha256_file(path: Path) -> str:
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def safe_subpath(base: Path, rel: str) -> Path:
    if not rel or rel.startswith("/") or "\x00" in rel:
        raise BackupError(f"Unsafe relative path in manifest: {rel!r}")
    base_resolved = base.resolve()
    candidate = (base_resolved / rel).resolve()
    if not candidate.is_relative_to(base_resolved):
        raise BackupError(f"Path escapes extraction directory: {rel!r}")
    return candidate


def parse_env_value(raw: str) -> str:
    val = raw.strip()
    if not val:
        return ""
    if val[0] in {'"', "'"}:
        quote = val[0]
        end = val.find(quote, 1)
        if end != -1:
            return val[1:end]
        return val[1:]
    # Strip inline comments preceded by whitespace (keeps unquoted '#' inside URLs/passwords).
    return re.split(r"\s+#", val, maxsplit=1)[0].strip()


def parse_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        if key := key.strip():
            values[key] = parse_env_value(val)
    return values


def get_backup_dir() -> Path:
    if env_val := os.environ.get("QUADLETS_BACKUP_DIR"):
        return Path(env_val)
    if file_val := parse_env_file(ENV_FILE).get("QUADLETS_BACKUP_DIR"):
        return Path(file_val)
    xdg = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return xdg / "quadlets-backups" / "db"


def get_staging_dir(backup_dir: Path) -> Path:
    return backup_dir / "staging"


def systemd_user_dir() -> Path:
    xdg_cfg = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return xdg_cfg / "systemd" / "user"


def require_cmd(cmd: str) -> str:
    if found := shutil.which(cmd):
        return found
    raise BackupError(f"Required command not found: {cmd}")


def find_restic() -> str:
    if found := shutil.which("restic"):
        return found
    local_bin = Path.home() / ".local" / "bin" / "restic"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return str(local_bin)
    raise BackupError(
        "Required command not found: restic (run: quadlets setup tools restic)"
    )


def run(
    cmd: Sequence[str],
    *,
    env: dict[str, str] | None = None,
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
    input_bytes: bytes | None = None,
    capture: bool = False,
    quiet: bool = False,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    if stdout is not None:
        out_target: Any = stdout
    elif capture:
        out_target = subprocess.PIPE
    elif quiet:
        out_target = subprocess.DEVNULL
    else:
        out_target = None

    if quiet:
        err_target: Any = subprocess.DEVNULL
    elif capture or stdout is not None:
        err_target = subprocess.PIPE
    else:
        err_target = None

    try:
        res = subprocess.run(
            cmd,
            env=env,
            stdin=stdin,
            input=input_bytes,
            stdout=out_target,
            stderr=err_target,
            check=False,
        )
    except FileNotFoundError as exc:
        raise BackupError(f"Required command not found: {cmd[0]}") from exc
    if check and res.returncode != 0:
        detail = (res.stderr or b"").decode("utf-8", errors="replace").strip()
        if not detail and capture:
            detail = (res.stdout or b"").decode("utf-8", errors="replace").strip()
        suffix = f": {detail}" if detail else ""
        raise BackupError(
            f"Command failed (exit {res.returncode}): {shlex.join(cmd)}{suffix}"
        )
    return res


def run_text(
    cmd: Sequence[str],
    *,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> str:
    res = run(cmd, env=env, capture=True, check=check)
    return (res.stdout or b"").decode("utf-8", errors="replace")


@contextlib.contextmanager
def backup_lock(backup_dir: Path) -> Generator[None, None, None]:
    backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    backup_dir.chmod(0o700)
    lock_path = backup_dir / ".backup.lock"
    with lock_path.open("w", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BackupError(
                f"Another database backup/restore process is already running ({lock_path})."
            ) from exc
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


# ---------------------------------------------------------------------------
# Domain models
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class RepoConfig:
    """Restic repository definition loaded from a `backups/repo/*.env` file."""

    name: str
    env_path: Path
    enabled: bool
    repository: str
    display_repository: str
    env_vars: dict[str, str] = dataclasses.field(default_factory=dict)

    def build_env(self) -> dict[str, str]:
        env = os.environ.copy()
        for key, val in self.env_vars.items():
            if key != "REPO_ENABLED":
                env[key] = val
        return env


@dataclasses.dataclass(frozen=True)
class QuadletInfo:
    """Parsed metadata from a `.container` Quadlet unit file."""

    path: Path
    unit_name: str
    container_name: str
    labels: dict[str, str]
    volumes: list[str]
    image: str | None = None


@dataclasses.dataclass(frozen=True)
class BackupTarget:
    """Database container target discovered from Quadlet labels or `targets.d/*.json`."""

    name: str
    engine: Engine
    runner: Runner
    container: str
    unit: str | None = None
    volume: str | None = None
    image: str | None = None
    superuser: str | None = None
    optional: bool = False
    dependents: tuple[str, ...] = ()

    @property
    def unit_name(self) -> str:
        return self.unit or f"{self.container}.service"


@dataclasses.dataclass(frozen=True)
class RestorePlan:
    """Planned restore operation for one target, including files to extract and dependent services."""

    target: BackupTarget
    only_db: str | None
    files: list[dict[str, Any]]
    total_bytes: int
    apply_globals: bool
    dependent_services: list[str]
    active_dependents: list[str]


# ---------------------------------------------------------------------------
# Container runtime abstraction
# ---------------------------------------------------------------------------


def is_unit_active(unit: str) -> bool:
    return (
        run(
            ["systemctl", "--user", "is-active", "--quiet", unit],
            quiet=True,
            check=False,
        ).returncode
        == 0
    )


def query_systemd_reverse_deps(unit: str) -> list[str]:
    res = run(
        [
            "systemctl",
            "--user",
            "show",
            "--no-pager",
            "-p",
            "RequiredBy,WantedBy,BoundBy,ConsistsOf",
            unit,
        ],
        capture=True,
        quiet=True,
        check=False,
    )
    if res.returncode != 0:
        return []
    text = (res.stdout or b"").decode("utf-8", errors="replace")
    services = {
        token
        for line in text.splitlines()
        if "=" in line
        for token in line.split("=", 1)[1].split()
        if token.endswith(".service") and token != unit
    }
    return sorted(services)


class ContainerRuntime(Protocol):
    def require_available(self) -> None: ...
    def is_running(self, target: BackupTarget) -> bool: ...
    def is_present(self, target: BackupTarget) -> bool: ...
    def exec_cmd(
        self, target: BackupTarget, *args: str, interactive: bool = False
    ) -> list[str]: ...
    def run_volume_cmd(
        self, volume: str, image: str, *args: str, interactive: bool = False
    ) -> list[str]: ...
    def inspect_image(self, target: BackupTarget) -> str: ...
    def start(self, target: BackupTarget) -> None: ...
    def stop(self, target: BackupTarget, *, check: bool = True) -> None: ...
    def resolve_dependents(
        self, target: BackupTarget, only_db: str | None, quadlets: Sequence[QuadletInfo]
    ) -> list[str]: ...
    def is_dependent_active(self, dep: str) -> bool: ...
    def start_dependent(self, dep: str) -> None: ...
    def stop_dependent(self, dep: str) -> None: ...


class PodmanQuadletRuntime:
    def require_available(self) -> None:
        require_cmd("podman")
        require_cmd("systemctl")

    def is_running(self, target: BackupTarget) -> bool:
        res = run(
            ["podman", "inspect", "--format", "{{.State.Running}}", target.container],
            capture=True,
            quiet=True,
            check=False,
        )
        return (
            res.returncode == 0
            and (res.stdout or b"").decode("utf-8", errors="replace").strip() == "true"
        )

    def is_present(self, target: BackupTarget) -> bool:
        # Stopped Quadlet services remove their containers (ExecStopPost=podman rm),
        # so check whether the systemd unit is loaded rather than `podman container exists`.
        if target.unit:
            res = run(
                [
                    "systemctl",
                    "--user",
                    "show",
                    "--no-pager",
                    "-p",
                    "LoadState",
                    "--value",
                    target.unit_name,
                ],
                capture=True,
                quiet=True,
                check=False,
            )
            if (
                res.returncode == 0
                and (res.stdout or b"").decode("utf-8", errors="replace").strip()
                == "loaded"
            ):
                return True
        return (
            run(
                ["podman", "container", "exists", target.container],
                quiet=True,
                check=False,
            ).returncode
            == 0
        )

    def exec_cmd(
        self, target: BackupTarget, *args: str, interactive: bool = False
    ) -> list[str]:
        base = ["podman", "exec"]
        if interactive:
            base.append("-i")
        return [*base, target.container, *args]

    def run_volume_cmd(
        self, volume: str, image: str, *args: str, interactive: bool = False
    ) -> list[str]:
        cmd = ["podman", "run", "--rm"]
        if interactive:
            cmd.append("-i")
        return [*cmd, "-v", f"{volume}:/data", image, *args]

    def inspect_image(self, target: BackupTarget) -> str:
        if target.image:
            return target.image
        return run_text(
            ["podman", "inspect", target.container, "--format", "{{.ImageName}}"]
        ).strip()

    def start(self, target: BackupTarget) -> None:
        run(["systemctl", "--user", "start", target.unit_name])

    def stop(self, target: BackupTarget, *, check: bool = True) -> None:
        run(["systemctl", "--user", "stop", target.unit_name], check=check)

    def resolve_dependents(
        self, target: BackupTarget, only_db: str | None, quadlets: Sequence[QuadletInfo]
    ) -> list[str]:
        if only_db:
            needle = f"{target.name}:{only_db}"
            matched = sorted(
                {
                    q.unit_name
                    for q in quadlets
                    if needle
                    in {
                        item.strip()
                        for item in q.labels.get("backup.database", "").split(",")
                        if item.strip()
                    }
                }
            )
            if matched:
                return matched
        return query_systemd_reverse_deps(target.unit_name)

    def is_dependent_active(self, dep: str) -> bool:
        return is_unit_active(dep)

    def start_dependent(self, dep: str) -> None:
        run(["systemctl", "--user", "start", dep])

    def stop_dependent(self, dep: str) -> None:
        run(["systemctl", "--user", "stop", dep])


class DockerSudoRuntime:
    def require_available(self) -> None:
        require_cmd("docker")
        require_cmd("sudo")

    def _inspect_running(self, container: str) -> bool:
        if not shutil.which("docker"):
            return False
        res = run(
            [
                "sudo",
                "-n",
                "docker",
                "inspect",
                "--format",
                "{{.State.Running}}",
                container,
            ],
            capture=True,
            quiet=True,
            check=False,
        )
        return (
            res.returncode == 0
            and (res.stdout or b"").decode("utf-8", errors="replace").strip() == "true"
        )

    def is_running(self, target: BackupTarget) -> bool:
        return self._inspect_running(target.container)

    def is_present(self, target: BackupTarget) -> bool:
        if not shutil.which("docker"):
            return False
        return (
            run(
                ["sudo", "-n", "docker", "container", "inspect", target.container],
                quiet=True,
                check=False,
            ).returncode
            == 0
        )

    def exec_cmd(
        self, target: BackupTarget, *args: str, interactive: bool = False
    ) -> list[str]:
        base = ["sudo", "-n", "docker", "exec"]
        if interactive:
            base.append("-i")
        return [*base, target.container, *args]

    def run_volume_cmd(
        self, volume: str, image: str, *args: str, interactive: bool = False
    ) -> list[str]:
        cmd = ["sudo", "-n", "docker", "run", "--rm"]
        if interactive:
            cmd.append("-i")
        return [*cmd, "-v", f"{volume}:/data", image, *args]

    def inspect_image(self, target: BackupTarget) -> str:
        if target.image:
            return target.image
        return run_text(
            [
                "sudo",
                "-n",
                "docker",
                "inspect",
                target.container,
                "--format",
                "{{.Config.Image}}",
            ]
        ).strip()

    def start(self, target: BackupTarget) -> None:
        run(["sudo", "-n", "docker", "start", target.container])

    def stop(self, target: BackupTarget, *, check: bool = True) -> None:
        run(["sudo", "-n", "docker", "stop", target.container], check=check)

    def resolve_dependents(
        self, target: BackupTarget, only_db: str | None, quadlets: Sequence[QuadletInfo]
    ) -> list[str]:
        return list(target.dependents)

    def is_dependent_active(self, dep: str) -> bool:
        return self._inspect_running(dep)

    def start_dependent(self, dep: str) -> None:
        run(["sudo", "-n", "docker", "start", dep])

    def stop_dependent(self, dep: str) -> None:
        run(["sudo", "-n", "docker", "stop", dep])


_RUNTIMES: dict[Runner, ContainerRuntime] = {
    "podman": PodmanQuadletRuntime(),
    "docker-sudo": DockerSudoRuntime(),
}


def get_runtime(runner: Runner) -> ContainerRuntime:
    return _RUNTIMES[runner]


# ---------------------------------------------------------------------------
# Restic client
# ---------------------------------------------------------------------------


def low_priority_prefix() -> list[str]:
    prefix: list[str] = []
    if shutil.which("ionice"):
        prefix.extend(["ionice", "-c", "2"])
    if shutil.which("nice"):
        prefix.extend(["nice", "-n", "10"])
    return prefix


class ResticClient:
    """Direct wrapper around `restic` bound to a single RepoConfig."""

    def __init__(self, repo: RepoConfig, *, binary: str) -> None:
        self.repo = repo
        self.binary = binary
        self._env = repo.build_env()

    def _cmd(self, *args: str, low_priority: bool = False) -> list[str]:
        prefix = low_priority_prefix() if low_priority else []
        return [*prefix, self.binary, *args]

    def ensure_initialized(self) -> None:
        res = run(
            self._cmd("cat", "config", "--retry-lock", RESTIC_RETRY_LOCK),
            env=self._env,
            capture=True,
            check=False,
        )
        if res.returncode == 0:
            return
        if res.returncode == 10:
            logger.info("Initializing new restic repository '%s'...", self.repo.name)
            run(self._cmd("init"), env=self._env)
            return
        detail = (res.stderr or b"").decode("utf-8", errors="replace").strip()
        raise BackupError(
            f"Failed to access repository '{self.repo.name}' (exit {res.returncode})"
            + (f": {detail}" if detail else "")
        )

    def backup(self, staging_dir: Path) -> None:
        self.ensure_initialized()
        run(
            self._cmd(
                "backup",
                "--host",
                RESTIC_HOST,
                "--tag",
                RESTIC_TAG,
                "--compression",
                "auto",
                "--retry-lock",
                RESTIC_RETRY_LOCK,
                str(staging_dir),
                low_priority=True,
            ),
            env=self._env,
        )
        run(
            self._cmd(
                "forget",
                "--host",
                RESTIC_HOST,
                "--tag",
                RESTIC_TAG,
                "--group-by",
                "host,tags",
                "--keep-daily",
                str(RETENTION_DAILY),
                "--keep-weekly",
                str(RETENTION_WEEKLY),
                "--keep-monthly",
                str(RETENTION_MONTHLY),
                "--prune",
                "--retry-lock",
                RESTIC_RETRY_LOCK,
                low_priority=True,
            ),
            env=self._env,
        )

    def print_snapshots(self) -> None:
        run(
            self._cmd("snapshots", "--host", RESTIC_HOST, "--tag", RESTIC_TAG),
            env=self._env,
        )

    def check(self) -> None:
        run(
            self._cmd(
                "check",
                "--read-data-subset",
                RESTIC_CHECK_SUBSET,
                "--retry-lock",
                RESTIC_RETRY_LOCK,
                low_priority=True,
            ),
            env=self._env,
        )

    def snapshots_json(self, snapshot: str | None = None) -> list[dict[str, Any]]:
        args = ["snapshots", "--json", "--host", RESTIC_HOST, "--tag", RESTIC_TAG]
        if snapshot:
            args.append(snapshot)
        text = run_text(self._cmd(*args), env=self._env).strip()
        if not text:
            return []
        data = json.loads(text)
        return data if isinstance(data, list) else []

    def resolve_snapshot(self, snapshot: str) -> dict[str, Any]:
        snaps = self.snapshots_json(snapshot)
        if not snaps:
            raise BackupError(
                f"Snapshot '{snapshot}' not found in repository '{self.repo.name}'."
            )
        return snaps[-1]

    def read_manifest(self, snap: dict[str, Any]) -> dict[str, Any]:
        snap_id = snap.get("short_id") or snap["id"]
        paths = snap.get("paths") or []
        if not paths:
            raise BackupError(f"Snapshot '{snap_id}' has no recorded source path.")
        manifest_in_snap = f"{paths[0].rstrip('/')}/manifest.json"
        raw = run_text(self._cmd("dump", snap_id, manifest_in_snap), env=self._env)
        try:
            manifest = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise BackupError(
                f"Invalid manifest.json in snapshot '{snap_id}': {exc}"
            ) from exc
        if manifest.get("schema_version") != SCHEMA_VERSION or not isinstance(
            manifest.get("targets"), dict
        ):
            raise BackupError(
                f"Unsupported manifest schema in snapshot '{snap_id}' (expected schema_version={SCHEMA_VERSION})."
            )
        return manifest

    def extract(
        self,
        snap: dict[str, Any],
        dest_dir: Path,
        *,
        include_paths: Sequence[str] | None = None,
    ) -> None:
        snap_id = snap.get("short_id") or snap["id"]
        src_root = snap["paths"][0].rstrip("/")
        args = ["restore", f"{snap_id}:{src_root}", "--target", str(dest_dir)]
        if include_paths:
            for rel in include_paths:
                args.extend(["--include", f"/{rel.lstrip('/')}"])
        logger.info(
            "Extracting snapshot '%s' from repo '%s'...", snap_id, self.repo.name
        )
        run(self._cmd(*args), env=self._env)


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def discover_repos(repo_dir: Path) -> list[RepoConfig]:
    if not repo_dir.is_dir():
        return []
    candidates = sorted([*repo_dir.glob("*.env"), *repo_dir.glob("*.env.local")])
    repos_by_name: dict[str, RepoConfig] = {}
    for path in candidates:
        if not path.is_file():
            continue
        name = (
            path.name.removesuffix(".env.local")
            if path.name.endswith(".env.local")
            else path.name.removesuffix(".env")
        )
        if not name:
            continue
        if name in repos_by_name:
            raise BackupError(
                f"Duplicate repository name '{name}': {repos_by_name[name].env_path.name} and {path.name}."
            )
        env = parse_env_file(path)
        enabled = env.get("REPO_ENABLED", "1").strip().lower() not in {
            "0",
            "false",
            "no",
            "off",
        }
        repository = env.get("RESTIC_REPOSITORY", "").strip()
        repos_by_name[name] = RepoConfig(
            name=name,
            env_path=path.resolve(),
            enabled=enabled,
            repository=repository,
            display_repository=redact_repo_url(repository),
            env_vars=env,
        )
    return [repos_by_name[k] for k in sorted(repos_by_name)]


def select_repos(
    requested: Sequence[str] | None = None,
    *,
    repo_dir: Path,
) -> list[RepoConfig]:
    discovered = discover_repos(repo_dir)
    if not discovered:
        raise BackupError(
            f"No repositories configured in {repo_dir}/*.env "
            f"(copy {repo_dir}/repo.env.example to {repo_dir}/<name>.env)."
        )
    by_name = {r.name: r for r in discovered}
    if requested:
        selected: list[RepoConfig] = []
        for name in dict.fromkeys(requested):
            if name not in by_name:
                raise BackupError(
                    f"Unknown repository '{name}'. Available: {', '.join(by_name)}"
                )
            repo = by_name[name]
            if not repo.enabled:
                logger.warning(
                    "Repository '%s' has REPO_ENABLED=0; running because it was explicitly requested.",
                    name,
                )
            selected.append(repo)
        return selected

    enabled = [r for r in discovered if r.enabled]
    if not enabled:
        raise BackupError(
            f"All discovered repositories are disabled (REPO_ENABLED=0): {', '.join(by_name)}"
        )
    return enabled


def parse_quadlet_file(path: Path) -> QuadletInfo:
    section = ""
    container_name = f"systemd-{path.stem}"
    image: str | None = None
    labels: dict[str, str] = {}
    volumes: list[str] = []

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        if section != "Container" or "=" not in line:
            continue
        key, raw_val = line.split("=", 1)
        key = key.strip()
        val = unquote(raw_val.strip())
        if key == "ContainerName" and val:
            container_name = val
        elif key == "Image" and val:
            image = val
        elif key == "Label" and "=" in val:
            lk, lv = val.split("=", 1)
            labels[lk.strip()] = unquote(lv.strip())
        elif key == "Volume" and val:
            volumes.append(val)

    return QuadletInfo(
        path=path,
        unit_name=f"{path.stem}.service",
        container_name=container_name,
        labels=labels,
        volumes=volumes,
        image=image,
    )


def discover_quadlets(units_dir: Path) -> list[QuadletInfo]:
    if not units_dir.is_dir():
        return []
    return [
        parse_quadlet_file(path)
        for path in sorted(units_dir.rglob("*.container"))
        if not any(part.startswith(".") for part in path.relative_to(units_dir).parts)
    ]


def parse_volume_name(vol_file: Path) -> str | None:
    if not vol_file.is_file():
        return None
    section = ""
    for raw_line in vol_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        if section == "Volume" and "=" in line:
            key, raw_val = line.split("=", 1)
            if key.strip() == "VolumeName":
                val = unquote(raw_val.strip())
                if val:
                    return val
    return None


def infer_quadlet_volume(quadlet: QuadletInfo, engine: str) -> str | None:
    if volume := quadlet.labels.get("backup.volume"):
        return volume
    if engine == "valkey":
        for vol_spec in quadlet.volumes:
            src = vol_spec.split(":", 1)[0]
            if src.endswith(".volume"):
                stem = src.removesuffix(".volume")
                vol_file = quadlet.path.parent / src
                return parse_volume_name(vol_file) or f"systemd-{stem}"
    return None


def load_target_json(path: Path) -> BackupTarget:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise BackupError(f"Invalid JSON in target definition {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise BackupError(f"Target definition {path} must be a JSON object.")

    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        raise BackupError(
            f"Target definition {path} is missing a non-empty string 'name'."
        )

    engine = data.get("engine")
    if not is_engine(engine):
        expected = ", ".join(repr(e) for e in VALID_ENGINES)
        raise BackupError(
            f"Invalid engine {engine!r} in {path} (expected one of: {expected})."
        )

    runner = data.get("runner", "podman")
    if not is_runner(runner):
        expected = ", ".join(repr(r) for r in VALID_RUNNERS)
        raise BackupError(
            f"Invalid runner {runner!r} in {path} (expected one of: {expected})."
        )

    dependents_raw = data.get("dependents", [])
    if not isinstance(dependents_raw, list) or not all(
        isinstance(d, str) for d in dependents_raw
    ):
        raise BackupError(f"'dependents' in {path} must be a list of strings.")

    return BackupTarget(
        name=name.strip(),
        engine=engine,
        runner=runner,
        container=str(data.get("container") or name).strip(),
        unit=data.get("unit"),
        volume=data.get("volume"),
        image=data.get("image"),
        superuser=data.get("superuser"),
        optional=bool(data.get("optional", False)),
        dependents=tuple(dependents_raw),
    )


def discover_targets(
    units_dir: Path,
    targets_d_dir: Path,
    *,
    quadlets: Sequence[QuadletInfo] | None = None,
) -> list[BackupTarget]:
    resolved_quadlets = discover_quadlets(units_dir) if quadlets is None else quadlets
    targets: dict[str, BackupTarget] = {}

    for q in resolved_quadlets:
        engine = q.labels.get("backup.engine")
        if not is_engine(engine):
            if engine:
                expected = ", ".join(repr(e) for e in VALID_ENGINES)
                raise BackupError(
                    f"Unsupported backup.engine {engine!r} in {q.path} (expected one of: {expected})."
                )
            continue
        name = q.labels.get("backup.name", q.container_name)
        optional = q.labels.get("backup.optional", "false").lower() in {
            "1",
            "true",
            "yes",
        }
        targets[name] = BackupTarget(
            name=name,
            engine=engine,
            runner="podman",
            container=q.container_name,
            unit=q.unit_name,
            volume=infer_quadlet_volume(q, engine),
            image=q.image,
            superuser=q.labels.get("backup.superuser"),
            optional=optional,
        )

    # Non-Quadlet/Docker targets are declared explicitly via targets.d/*.json
    # rather than discovered by querying the live Docker daemon. Unlike Quadlet .container
    # files (which are static and readable offline on a fresh host), Docker has no unified
    # unit directory, third-party compose stacks often cannot be labeled easily, and static
    # JSON drop-ins avoid invoking `sudo -n docker` during every discovery call.
    if targets_d_dir.is_dir():
        for path in sorted(targets_d_dir.glob("*.json")):
            target = load_target_json(path)
            targets[target.name] = target

    return [targets[k] for k in sorted(targets)]


# ---------------------------------------------------------------------------
# Database engines (dump, readiness, restore)
# ---------------------------------------------------------------------------


def safe_filename(name: str, label: str) -> str:
    if not name or "/" in name or "\\" in name or name in {".", ".."} or "\x00" in name:
        raise BackupError(f"Unsafe {label}: {name!r}")
    return name


def stop_dependents(step: RestorePlan, rt: ContainerRuntime) -> list[str]:
    stopped: list[str] = []
    for dep in step.active_dependents:
        logger.info("Stopping %s...", dep)
        rt.stop_dependent(dep)
        stopped.append(dep)
    return stopped


def start_dependents(deps: Sequence[str], rt: ContainerRuntime) -> None:
    for dep in deps:
        logger.info("Starting %s...", dep)
        rt.start_dependent(dep)


def warn_stopped_dependents(target_name: str, stopped: Sequence[str]) -> None:
    if stopped:
        logger.error(
            "Restore of '%s' failed; the following dependent service(s) were left stopped "
            "to avoid running against inconsistent data and must be restarted manually after recovery: %s",
            target_name,
            ", ".join(stopped),
        )


class DatabaseEngine(Protocol):
    def wait_ready(self, target: BackupTarget, rt: ContainerRuntime) -> None: ...
    def dump(
        self,
        target: BackupTarget,
        staging_dir: Path,
        rt: ContainerRuntime,
        *,
        only_db: str | None = None,
    ) -> dict[str, Any]: ...
    def restore(
        self,
        step: RestorePlan,
        target_meta: dict[str, Any],
        extract_dir: Path,
        rt: ContainerRuntime,
    ) -> None: ...
    def collect_step_files(
        self, target_meta: dict[str, Any], only_db: str | None
    ) -> tuple[list[dict[str, Any]], bool]: ...


class PostgresEngine:
    @staticmethod
    def _superuser(
        target: BackupTarget, rt: ContainerRuntime, fallback: str = "postgres"
    ) -> str:
        if target.superuser:
            return target.superuser
        script = (
            'if [ -n "${POSTGRES_USER_FILE:-}" ] && [ -r "${POSTGRES_USER_FILE}" ]; then '
            'cat "${POSTGRES_USER_FILE}"; '
            'else printf "%s" "${POSTGRES_USER:-postgres}"; fi'
        )
        user = run_text(rt.exec_cmd(target, "sh", "-c", script)).strip()
        return user or fallback

    @staticmethod
    def _psql_vars(
        target: BackupTarget,
        rt: ContainerRuntime,
        *,
        superuser: str,
        database: str,
        variables: dict[str, str],
        sql: str,
    ) -> None:
        cmd = rt.exec_cmd(
            target,
            "psql",
            "-U",
            superuser,
            "-d",
            database,
            "-v",
            "ON_ERROR_STOP=1",
            interactive=True,
        )
        for key, val in variables.items():
            cmd.extend(["-v", f"{key}={val}"])
        run(cmd, input_bytes=sql.encode("utf-8"), capture=True)

    def wait_ready(
        self,
        target: BackupTarget,
        rt: ContainerRuntime,
        *,
        superuser: str | None = None,
    ) -> None:
        user = superuser or self._superuser(target, rt)
        for _ in range(60):
            if (
                run(
                    rt.exec_cmd(target, "pg_isready", "-U", user),
                    quiet=True,
                    check=False,
                ).returncode
                == 0
            ):
                return
            time.sleep(1)
        raise BackupError(
            f"Timed out waiting for PostgreSQL container '{target.container}' to become ready."
        )

    def collect_step_files(
        self, target_meta: dict[str, Any], only_db: str | None
    ) -> tuple[list[dict[str, Any]], bool]:
        dbs: dict[str, Any] = target_meta.get("databases", {})
        if only_db is None:
            files = ([target_meta["globals"]] if "globals" in target_meta else []) + [
                dbs[name] for name in sorted(dbs)
            ]
            return files, "globals" in target_meta
        if only_db not in dbs:
            avail = ", ".join(sorted(dbs)) or "(none)"
            raise BackupError(
                f"Database '{only_db}' not found in snapshot. Available: {avail}"
            )
        return [dbs[only_db]], False

    def dump(
        self,
        target: BackupTarget,
        staging_dir: Path,
        rt: ContainerRuntime,
        *,
        only_db: str | None = None,
    ) -> dict[str, Any]:
        rel_base = Path("targets") / target.name
        out_dir = staging_dir / rel_base
        dbs_dir = out_dir / "dbs"
        dbs_dir.mkdir(parents=True, exist_ok=True)

        logger.info(
            "Dumping PostgreSQL cluster: %s (%s)", target.name, target.container
        )
        superuser = self._superuser(target, rt)
        version = run_text(
            rt.exec_cmd(
                target,
                "psql",
                "-U",
                superuser,
                "-d",
                "postgres",
                "-Atc",
                "SHOW server_version;",
            )
        ).strip()

        globals_meta: dict[str, Any] | None = None
        if only_db is None:
            globals_path = out_dir / "globals.sql"
            with globals_path.open("wb") as fh:
                run(
                    rt.exec_cmd(
                        target, "pg_dumpall", "-U", superuser, "--globals-only"
                    ),
                    stdout=fh,
                )
            globals_meta = {
                "path": str(rel_base / "globals.sql"),
                "bytes": globals_path.stat().st_size,
                "sha256": sha256_file(globals_path),
            }

        db_query = (
            "SELECT COALESCE(json_agg(json_build_object("
            "'name', d.datname, 'owner', pg_get_userbyid(d.datdba)"
            ") ORDER BY d.datname), '[]'::json) "
            "FROM pg_database d "
            "WHERE NOT d.datistemplate AND d.datallowconn;"
        )
        raw_dbs = run_text(
            rt.exec_cmd(
                target, "psql", "-U", superuser, "-d", "postgres", "-Atc", db_query
            )
        ).strip()
        db_entries: list[dict[str, str]] = json.loads(raw_dbs or "[]")

        if only_db is not None:
            matched = [e for e in db_entries if e["name"] == only_db]
            if not matched:
                avail = ", ".join(e["name"] for e in db_entries) or "(none)"
                raise BackupError(
                    f"Database '{only_db}' not found in '{target.name}'. Available: {avail}"
                )
            db_entries = matched

        databases: dict[str, dict[str, Any]] = {}
        for entry in db_entries:
            db_name = safe_filename(entry["name"], "PostgreSQL database name")
            owner = entry["owner"]
            logger.info("  -> %s/%s (owner: %s)", target.name, db_name, owner)
            dump_path = safe_subpath(dbs_dir, f"{db_name}.dump")
            with dump_path.open("wb") as fh:
                run(
                    rt.exec_cmd(target, "pg_dump", "-U", superuser, "-Fc", db_name),
                    stdout=fh,
                )
            databases[db_name] = {
                "owner": owner,
                "path": str(rel_base / "dbs" / f"{db_name}.dump"),
                "bytes": dump_path.stat().st_size,
                "sha256": sha256_file(dump_path),
            }

        meta: dict[str, Any] = {
            "engine": "postgres",
            "engine_version": version,
            "runner": target.runner,
            "container": target.container,
            "unit": target.unit,
            "superuser": superuser,
            "databases": databases,
        }
        if globals_meta is not None:
            meta["globals"] = globals_meta
        return meta

    def restore(
        self,
        step: RestorePlan,
        target_meta: dict[str, Any],
        extract_dir: Path,
        rt: ContainerRuntime,
    ) -> None:
        target = step.target
        stopped: list[str] = []
        try:
            stopped = stop_dependents(step, rt)
            rt.start(target)

            superuser = self._superuser(
                target, rt, fallback=target_meta.get("superuser", "postgres")
            )
            self.wait_ready(target, rt, superuser=superuser)

            if step.apply_globals and "globals" in target_meta:
                globals_file = safe_subpath(extract_dir, target_meta["globals"]["path"])
                logger.info("Restoring globals/roles into %s...", target.name)
                with globals_file.open("rb") as fh:
                    res = run(
                        rt.exec_cmd(
                            target,
                            "psql",
                            "-v",
                            "ON_ERROR_STOP=0",
                            "-U",
                            superuser,
                            "-d",
                            "postgres",
                            interactive=True,
                        ),
                        stdin=fh,
                        capture=True,
                        check=False,
                    )
                stderr_text = (
                    (res.stderr or b"").decode("utf-8", errors="replace").strip()
                )
                non_benign = [
                    line
                    for line in stderr_text.splitlines()
                    if "ERROR:" in line and "already exists" not in line
                ]
                if non_benign:
                    logger.warning(
                        "Warnings while restoring globals.sql into %s:\n%s",
                        target.name,
                        "\n".join(non_benign),
                    )

            dbs_meta: dict[str, Any] = target_meta.get("databases", {})
            db_names = [step.only_db] if step.only_db else sorted(dbs_meta)

            for db_name in db_names:
                info = dbs_meta[db_name]
                owner = info["owner"]
                dump_path = safe_subpath(extract_dir, info["path"])
                logger.info(
                    "Restoring %s/%s (owner: %s)...", target.name, db_name, owner
                )

                if db_name in {"postgres", superuser}:
                    self._psql_vars(
                        target,
                        rt,
                        superuser=superuser,
                        database="template1",
                        variables={"db": db_name},
                        sql="SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = :'db' AND pid <> pg_backend_pid();\n",
                    )
                    with dump_path.open("rb") as fh:
                        res = run(
                            rt.exec_cmd(
                                target,
                                "pg_restore",
                                "--clean",
                                "--if-exists",
                                "--no-owner",
                                "-U",
                                superuser,
                                "-d",
                                db_name,
                                interactive=True,
                            ),
                            stdin=fh,
                            capture=True,
                            check=False,
                        )
                    if res.returncode != 0:
                        detail = (
                            (res.stderr or b"")
                            .decode("utf-8", errors="replace")
                            .strip()
                        )
                        logger.warning(
                            "pg_restore exited %d for system DB %s/%s%s",
                            res.returncode,
                            target.name,
                            db_name,
                            f": {detail}" if detail else "",
                        )
                else:
                    self._psql_vars(
                        target,
                        rt,
                        superuser=superuser,
                        database="postgres",
                        variables={"db": db_name, "owner": owner},
                        sql='DROP DATABASE IF EXISTS :"db" WITH (FORCE);\n'
                        'CREATE DATABASE :"db" OWNER :"owner";\n',
                    )
                    with dump_path.open("rb") as fh:
                        run(
                            rt.exec_cmd(
                                target,
                                "pg_restore",
                                "--exit-on-error",
                                "--no-owner",
                                f"--role={owner}",
                                "-U",
                                superuser,
                                "-d",
                                db_name,
                                interactive=True,
                            ),
                            stdin=fh,
                        )
        except Exception:
            warn_stopped_dependents(target.name, stopped)
            raise

        start_dependents(stopped, rt)


class ValkeyEngine:
    _AUTH_SNIPPET = (
        'pass="$(printf "%s" "${VALKEY_EXTRA_FLAGS:-}" | '
        "sed -n 's/.*--requirepass[[:space:]]\\+\\([^[:space:]]\\+\\).*/\\1/p')\"; "
        '[ -n "${pass}" ] && export VALKEYCLI_AUTH="${pass}" REDISCLI_AUTH="${pass}"; '
    )

    @staticmethod
    def parse_keyspace(info_text: str) -> tuple[int, int]:
        """Return (total_keys, persistent_non_expiring_keys) from `INFO keyspace`."""
        total_keys = 0
        persistent_keys = 0
        for raw_line in info_text.splitlines():
            line = raw_line.strip()
            if not line.startswith("db") or ":" not in line:
                continue
            fields = dict(
                part.split("=", 1)
                for part in line.split(":", 1)[1].split(",")
                if "=" in part
            )
            keys = int(fields.get("keys", "0"))
            expires = int(fields.get("expires", "0"))
            total_keys += keys
            persistent_keys += max(0, keys - expires)
        return total_keys, persistent_keys

    def _query_keyspace(
        self, target: BackupTarget, rt: ContainerRuntime
    ) -> tuple[int, int]:
        raw = run_text(
            rt.exec_cmd(
                target, "sh", "-c", self._AUTH_SNIPPET + "valkey-cli -e INFO keyspace"
            ),
            check=False,
        )
        return self.parse_keyspace(raw)

    def _query_config(
        self, target: BackupTarget, rt: ContainerRuntime
    ) -> dict[str, str]:
        raw = run_text(
            rt.exec_cmd(
                target,
                "sh",
                "-c",
                self._AUTH_SNIPPET
                + "valkey-cli -e CONFIG GET dbfilename appenddirname appendonly aof-use-rdb-preamble",
            ),
            check=False,
        )
        lines = [
            line.strip() for line in raw.replace("\r", "").splitlines() if line.strip()
        ]
        return {lines[i].lower(): lines[i + 1] for i in range(0, len(lines) - 1, 2)}

    def wait_ready(self, target: BackupTarget, rt: ContainerRuntime) -> None:
        ping_script = (
            self._AUTH_SNIPPET
            + '[ "$(valkey-cli -e PING 2>/dev/null || true)" = "PONG" ]'
        )
        for _ in range(30):
            if (
                run(
                    rt.exec_cmd(target, "sh", "-c", ping_script),
                    quiet=True,
                    check=False,
                ).returncode
                == 0
            ):
                return
            time.sleep(1)
        raise BackupError(
            f"Timed out waiting for Valkey container '{target.container}' to become ready."
        )

    def collect_step_files(
        self, target_meta: dict[str, Any], only_db: str | None
    ) -> tuple[list[dict[str, Any]], bool]:
        if only_db is not None:
            raise BackupError("Valkey targets do not support ':db' sub-target syntax.")
        return [target_meta["rdb"]], False

    def dump(
        self,
        target: BackupTarget,
        staging_dir: Path,
        rt: ContainerRuntime,
        *,
        only_db: str | None = None,
    ) -> dict[str, Any]:
        if only_db is not None:
            raise BackupError("Valkey targets do not support ':db' sub-target syntax.")
        rel_base = Path("targets") / target.name
        out_dir = staging_dir / rel_base
        out_dir.mkdir(parents=True, exist_ok=True)

        logger.info("Dumping Valkey RDB snapshot (BGSAVE SCHEDULE): %s", target.name)
        raw_version = run_text(
            rt.exec_cmd(target, "valkey-server", "--version")
        ).strip()
        match = re.search(r"v=([^\s]+)", raw_version)
        version = match.group(1) if match else raw_version

        bgsave_script = (
            "set -eu\n"
            + self._AUTH_SNIPPET
            + r"""
rdb_dir="$(valkey-cli -e CONFIG GET dir | sed -n '2p' | tr -d '\r')"
rdb_file="$(valkey-cli -e CONFIG GET dbfilename | sed -n '2p' | tr -d '\r')"
before_saves="$(valkey-cli -e INFO persistence | tr -d '\r' | awk -F: '$1 == "rdb_saves" { print $2; exit }')"
if ! out="$(valkey-cli -e BGSAVE SCHEDULE 2>&1)"; then
    case "${out}" in
        *"Background saving already in progress"*) ;;
        *) echo "${out}" >&2; exit 1 ;;
    esac
fi
# Wait based on server state
idle_ticks=0
while :; do
    info="$(valkey-cli -e INFO persistence | tr -d '\r')"
    in_prog="$(printf '%s\n' "${info}" | awk -F: '$1 == "rdb_bgsave_in_progress" { print $2; exit }')"
    aof_prog="$(printf '%s\n' "${info}" | awk -F: '$1 == "aof_rewrite_in_progress" { print $2; exit }')"
    saves="$(printf '%s\n' "${info}" | awk -F: '$1 == "rdb_saves" { print $2; exit }')"
    status="$(printf '%s\n' "${info}" | awk -F: '$1 == "rdb_last_bgsave_status" { print $2; exit }')"
    if [ "${in_prog}" = "0" ] && [ "${saves}" != "${before_saves}" ]; then
        break
    fi
    if [ "${in_prog}" = "0" ] && [ "${aof_prog}" = "0" ]; then
        if [ "${status}" != "ok" ]; then
            echo "Valkey BGSAVE failed (rdb_last_bgsave_status=${status})" >&2
            exit 1
        fi
        idle_ticks=$((idle_ticks + 1))
        if [ "${idle_ticks}" -ge 20 ]; then
            echo "Valkey BGSAVE did not start or complete after 10s idle" >&2
            exit 1
        fi
    else
        idle_ticks=0
    fi
    sleep 0.5
done
[ "${status}" = "ok" ] || { echo "Valkey BGSAVE failed (rdb_last_bgsave_status=${status})" >&2; exit 1; }
cat "${rdb_dir:-/data}/${rdb_file:-dump.rdb}"
"""
        )
        rdb_path = out_dir / "dump.rdb"
        with rdb_path.open("wb") as fh:
            run(rt.exec_cmd(target, "sh", "-c", bgsave_script), stdout=fh)

        if rdb_path.stat().st_size == 0:
            raise BackupError(f"Valkey dump.rdb is empty for {target.name}.")

        cfg = self._query_config(target, rt)
        appendonly = cfg.get("appendonly", "yes").lower() != "no"
        aof_use_rdb_preamble = cfg.get("aof-use-rdb-preamble", "yes").lower() != "no"
        dbfilename = safe_filename(
            cfg.get("dbfilename") or "dump.rdb", "Valkey dbfilename"
        )
        appenddirname = safe_filename(
            cfg.get("appenddirname") or "appendonlydir", "Valkey appenddirname"
        )
        total_keys, persistent_keys = self._query_keyspace(target, rt)

        return {
            "engine": "valkey",
            "engine_version": version,
            "runner": target.runner,
            "container": target.container,
            "unit": target.unit,
            "image": target.image,
            "volume": target.volume or f"{target.name}-data",
            "dbfilename": dbfilename,
            "appenddirname": appenddirname,
            "appendonly": appendonly,
            "aof_use_rdb_preamble": aof_use_rdb_preamble,
            "keys": total_keys,
            "persistent_keys": persistent_keys,
            "rdb": {
                "path": str(rel_base / "dump.rdb"),
                "bytes": rdb_path.stat().st_size,
                "sha256": sha256_file(rdb_path),
            },
        }

    def restore(
        self,
        step: RestorePlan,
        target_meta: dict[str, Any],
        extract_dir: Path,
        rt: ContainerRuntime,
    ) -> None:
        target = step.target
        rdb_path = safe_subpath(extract_dir, target_meta["rdb"]["path"])
        volume = target.volume or target_meta.get("volume") or f"{target.name}-data"

        if not rt.is_present(target):
            raise BackupError(
                f"Target '{target.container}' is not present on this host. "
                f"Install/start it once so its volume exists, then re-run restore."
            )

        image = target.image or target_meta.get("image") or rt.inspect_image(target)
        if not image:
            raise BackupError(
                f"Could not determine container image for Valkey target '{target.name}'."
            )

        dbfilename = safe_filename(
            str(target_meta.get("dbfilename") or "dump.rdb"), "Valkey dbfilename"
        )
        appenddirname = safe_filename(
            str(target_meta.get("appenddirname") or "appendonlydir"),
            "Valkey appenddirname",
        )
        aof_preamble = "yes" if target_meta.get("aof_use_rdb_preamble", True) else "no"

        stopped: list[str] = []
        try:
            stopped = stop_dependents(step, rt)
            if rt.is_running(target):
                logger.info(
                    "Stopping %s...",
                    target.unit_name if target.runner == "podman" else target.container,
                )
                rt.stop(target)

            logger.info(
                "Streaming %s into volume '%s' via image '%s'...",
                dbfilename,
                volume,
                image,
            )
            copy_script = (
                "set -eu; "
                'dbfile="$1"; aofdir="$2"; '
                "owner=\"$(stat -c '%u:%g' /data)\"; "
                'rm -rf "/data/${aofdir}"; '
                'cat > "/data/${dbfile}"; '
                'chown "$owner" "/data/${dbfile}"; '
                'chmod 600 "/data/${dbfile}"'
            )
            with rdb_path.open("rb") as fh:
                run(
                    rt.run_volume_cmd(
                        volume,
                        image,
                        "sh",
                        "-c",
                        copy_script,
                        "_",
                        dbfilename,
                        appenddirname,
                        interactive=True,
                    ),
                    stdin=fh,
                )

            if target_meta.get("appendonly", True):
                logger.info(
                    "Regenerating Valkey AOF state (%s) in volume '%s'...",
                    appenddirname,
                    volume,
                )
                aof_script = r"""
set -eu
dbfile="$1"
aofdir="$2"
preamble="$3"
sock="/tmp/valkey-restore.sock"
owner="$(stat -c '%u:%g' /data)"

valkey-server \
    --dir /data \
    --dbfilename "${dbfile}" \
    --appenddirname "${aofdir}" \
    --aof-use-rdb-preamble "${preamble}" \
    --appendonly no \
    --save "" \
    --port 0 \
    --unixsocket "${sock}" \
    --daemonize yes

# Wait until socket is ready AND RDB finished loading (PING returns PONG, not LOADING)
i=0
while [ "$i" -lt 120 ]; do
    if [ "$(valkey-cli -e -s "${sock}" PING 2>/dev/null || true)" = "PONG" ]; then
        break
    fi
    sleep 0.5
    i=$((i + 1))
done
[ "$(valkey-cli -e -s "${sock}" PING)" = "PONG" ]

valkey-cli -e -s "${sock}" CONFIG SET appendonly yes >/dev/null

# Per Valkey Persistence docs: wait for in_progress=0, scheduled=0, and rewrites>=1
# without an arbitrary duration cap while the rewrite is actively running.
idle_ticks=0
while :; do
    info="$(valkey-cli -e -s "${sock}" INFO persistence | tr -d '\r')"
    prog="$(printf '%s\n' "${info}" | awk -F: '$1 == "aof_rewrite_in_progress" { print $2; exit }')"
    sched="$(printf '%s\n' "${info}" | awk -F: '$1 == "aof_rewrite_scheduled" { print $2; exit }')"
    rewrites="$(printf '%s\n' "${info}" | awk -F: '$1 == "aof_rewrites" { print $2; exit }')"
    status="$(printf '%s\n' "${info}" | awk -F: '$1 == "aof_last_bgrewrite_status" { print $2; exit }')"
    if [ "${prog}" = "0" ] && [ "${sched}" = "0" ] && [ "${rewrites:-0}" -ge 1 ]; then
        break
    fi
    if [ "${prog}" = "0" ] && [ "${sched}" = "0" ]; then
        if [ "${status}" != "ok" ]; then
            echo "Valkey AOF rewrite failed (aof_last_bgrewrite_status=${status})" >&2
            exit 1
        fi
        idle_ticks=$((idle_ticks + 1))
        if [ "${idle_ticks}" -ge 20 ]; then
            echo "Valkey initial AOF rewrite did not start after 10s idle" >&2
            exit 1
        fi
    else
        idle_ticks=0
    fi
    sleep 0.5
done
[ "${status}" = "ok" ] \
    || { echo "Valkey AOF rewrite failed (aof_last_bgrewrite_status=${status})" >&2; exit 1; }

# Do not swallow SHUTDOWN errors: Valkey refuses SHUTDOWN if initial AOF rewrite is unsafe to abort
valkey-cli -e -s "${sock}" SHUTDOWN NOSAVE

if [ -d "/data/${aofdir}" ]; then
    chown -R "$owner" "/data/${aofdir}"
fi
"""
                run(
                    rt.run_volume_cmd(
                        volume,
                        image,
                        "sh",
                        "-c",
                        aof_script,
                        "_",
                        dbfilename,
                        appenddirname,
                        aof_preamble,
                    )
                )
            else:
                logger.info(
                    "Skipping Valkey AOF regeneration (appendonly=no in snapshot manifest)."
                )

            logger.info(
                "Starting %s...",
                target.unit_name if target.runner == "podman" else target.container,
            )
            rt.start(target)
            self.wait_ready(target, rt)

            restored_keys, _ = self._query_keyspace(target, rt)
            if "keys" in target_meta:
                snap_keys = int(target_meta["keys"])
                snap_persistent = int(target_meta.get("persistent_keys", 0))
                logger.info(
                    "Valkey '%s' post-restore key count: %d (snapshot had %d total, %d non-expiring).",
                    target.name,
                    restored_keys,
                    snap_keys,
                    snap_persistent,
                )
                if snap_persistent > 0 and restored_keys == 0:
                    logger.warning(
                        "Valkey '%s' restored 0 keys although snapshot recorded %d non-expiring key(s); verify persistence config.",
                        target.name,
                        snap_persistent,
                    )
        except Exception:
            warn_stopped_dependents(target.name, stopped)
            raise

        start_dependents(stopped, rt)


_ENGINES: dict[Engine, DatabaseEngine] = {
    "postgres": PostgresEngine(),
    "valkey": ValkeyEngine(),
}


def get_engine(engine: str) -> DatabaseEngine:
    if engine in _ENGINES:
        return _ENGINES[engine]  # type: ignore[index]
    raise BackupError(f"Unsupported database engine: {engine!r}")


# ---------------------------------------------------------------------------
# Staging dump & cleanup
# ---------------------------------------------------------------------------


def do_dump(
    backup_dir: Path,
    *,
    start_stopped: bool = False,
    target_spec: str = "all",
    staging_dir: Path | None = None,
) -> dict[str, Any]:
    targets = discover_targets(UNITS_DIR, TARGETS_D_DIR)
    if not targets:
        raise BackupError(
            "No database backup targets discovered "
            "(add Label=backup.engine=... to .container units or backups/targets.d/*.json)."
        )

    only_db: str | None = None
    if target_spec != "all":
        tname, _, raw_db = target_spec.partition(":")
        only_db = raw_db or None
        matched = [t for t in targets if t.name == tname]
        if not matched:
            avail = ", ".join(t.name for t in targets)
            raise BackupError(f"Target '{tname}' not found. Available targets: {avail}")
        targets = matched

    for runner in {t.runner for t in targets}:
        get_runtime(runner).require_available()

    # Preflight: validate all targets before touching staging or dumping anything.
    running_map = {t.name: get_runtime(t.runner).is_running(t) for t in targets}
    if not start_stopped:
        stopped_required = [
            t.name for t in targets if not running_map[t.name] and not t.optional
        ]
        if stopped_required:
            raise BackupError(
                f"Required target(s) not running: {', '.join(stopped_required)} "
                f"(re-run with --start-stopped to temporarily start stopped DB targets)."
            )

    if staging_dir is None:
        target_staging = get_staging_dir(backup_dir)
        backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        backup_dir.chmod(0o700)
        if target_staging.exists():
            shutil.rmtree(target_staging)
        target_staging.mkdir(parents=True, exist_ok=True, mode=0o700)
        target_staging.chmod(0o700)
    else:
        target_staging = staging_dir
        target_staging.mkdir(parents=True, exist_ok=True)

    manifest_targets: dict[str, Any] = {}
    temporarily_started: list[BackupTarget] = []
    try:
        for target in targets:
            rt = get_runtime(target.runner)
            engine = get_engine(target.engine)
            if not running_map[target.name]:
                if start_stopped and (not target.optional or rt.is_present(target)):
                    logger.info(
                        "Temporarily starting stopped target '%s' for dump...",
                        target.name,
                    )
                    rt.start(target)
                    temporarily_started.append(target)
                    engine.wait_ready(target, rt)
                else:
                    logger.warning(
                        "Skipping optional target '%s' (container '%s' not running).",
                        target.name,
                        target.container,
                    )
                    continue
            manifest_targets[target.name] = engine.dump(
                target, target_staging, rt, only_db=only_db
            )
    finally:
        for target in reversed(temporarily_started):
            logger.info("Stopping temporarily started target '%s'...", target.name)
            get_runtime(target.runner).stop(target, check=False)

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "created_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "hostname": platform.node(),
        "arch": platform.machine(),
        "targets": manifest_targets,
    }
    (target_staging / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    logger.info(
        "Staged database dumps in %s (%d target(s)).",
        target_staging,
        len(manifest_targets),
    )
    return manifest


def do_cleanup(backup_dir: Path) -> None:
    staging_dir = get_staging_dir(backup_dir)
    if staging_dir.exists():
        shutil.rmtree(staging_dir)


# ---------------------------------------------------------------------------
# Restore planning & verification
# ---------------------------------------------------------------------------


def collect_step_files(
    target_meta: dict[str, Any], only_db: str | None
) -> tuple[list[dict[str, Any]], bool]:
    return get_engine(target_meta["engine"]).collect_step_files(target_meta, only_db)


def verify_extracted_files(extract_dir: Path, steps: Sequence[RestorePlan]) -> None:
    # Decision: Keep SHA-256 verification against manifest.json even though restic
    # verifies chunks cryptographically. For DB dumps the extra read is cheap, and
    # it guards against local staging corruption, partial restores, or manifest
    # mismatches before stopping any live database or dependent service.
    logger.info("Verifying SHA-256 checksums before touching live services...")
    checked = 0
    for step in steps:
        for entry in step.files:
            file_path = safe_subpath(extract_dir, entry["path"])
            if not file_path.is_file():
                raise BackupError(
                    f"Expected file missing from extracted snapshot: {entry['path']}"
                )
            if expected_sha := entry.get("sha256"):
                actual_sha = sha256_file(file_path)
                if actual_sha != expected_sha:
                    raise BackupError(
                        f"Checksum mismatch for {entry['path']} "
                        f"(expected {expected_sha[:12]}..., got {actual_sha[:12]}...)"
                    )
            checked += 1
    logger.info("Verified %d file(s) successfully.", checked)


def build_restore_plan(
    manifest: dict[str, Any],
    target_spec: str,
    live_targets: dict[str, BackupTarget],
    quadlets: Sequence[QuadletInfo],
) -> list[RestorePlan]:
    manifest_targets: dict[str, Any] = manifest["targets"]
    requested: list[tuple[str, str | None]] = []

    if target_spec == "all":
        for name in sorted(manifest_targets):
            live = live_targets.get(name)
            if live and live.optional and not get_runtime(live.runner).is_present(live):
                logger.warning(
                    "Skipping optional target '%s' (container '%s' not present on host).",
                    name,
                    live.container,
                )
                continue
            requested.append((name, None))
    else:
        tname, _, only_db = target_spec.partition(":")
        if tname not in manifest_targets:
            avail = ", ".join(sorted(manifest_targets))
            raise BackupError(
                f"Target '{tname}' not found in snapshot. Available: {avail}"
            )
        requested.append((tname, only_db or None))

    steps: list[RestorePlan] = []
    for tname, only_db in requested:
        tmeta = manifest_targets[tname]
        files, apply_globals = collect_step_files(tmeta, only_db)
        runner: Runner = tmeta.get("runner", "podman")
        container = tmeta.get("container", tname)
        target_obj = live_targets.get(tname) or BackupTarget(
            name=tname,
            engine=tmeta["engine"],
            runner=runner,
            container=container,
            unit=tmeta.get("unit")
            or (f"{container}.service" if runner == "podman" else None),
            volume=tmeta.get("volume"),
            image=tmeta.get("image"),
            superuser=tmeta.get("superuser"),
        )
        rt = get_runtime(target_obj.runner)
        deps = rt.resolve_dependents(target_obj, only_db, quadlets)
        active = [dep for dep in deps if rt.is_dependent_active(dep)]
        steps.append(
            RestorePlan(
                target=target_obj,
                only_db=only_db,
                files=files,
                total_bytes=sum(int(f.get("bytes", 0)) for f in files),
                apply_globals=apply_globals,
                dependent_services=deps,
                active_dependents=active,
            )
        )
    return steps


def print_restore_plan(
    repo: RepoConfig,
    snap: dict[str, Any],
    manifest: dict[str, Any],
    steps: Sequence[RestorePlan],
) -> None:
    snap_id = snap.get("short_id") or snap["id"]
    print("\n=== Restore Plan ===")
    print(f"  Repository : {repo.name} ({repo.display_repository})")
    print(
        f"  Snapshot   : {snap_id} (created {manifest.get('created_at', snap.get('time', '?'))})"
    )
    print(
        f"  Host/Arch  : {manifest.get('hostname', '?')} ({manifest.get('arch', '?')})\n"
    )

    any_globals = False
    for step in steps:
        label = (
            f"{step.target.name}:{step.only_db}" if step.only_db else step.target.name
        )
        print(f"  * Target   : {label} [{step.target.engine} via {step.target.runner}]")
        print(
            f"    Payload  : {len(step.files)} file(s), {format_bytes(step.total_bytes)}"
        )
        if step.apply_globals:
            any_globals = True
            print(
                "    Globals  : globals.sql WILL be applied (roles/passwords as of snapshot)"
            )
        if step.dependent_services:
            active_str = (
                ", ".join(step.active_dependents)
                if step.active_dependents
                else "none currently active"
            )
            print(
                f"    Stop/Run : {', '.join(step.dependent_services)} (currently active: {active_str})"
            )
        else:
            print("    Stop/Run : none")

    if any_globals:
        print(
            "\n  NOTE: globals.sql restores Postgres role passwords as of snapshot time."
        )
        print(
            "        If any role password changed since then, re-apply it via ALTER ROLE."
        )
    print()


# ---------------------------------------------------------------------------
# Interactive UI & formatting
# ---------------------------------------------------------------------------


def prompt_choice[T](title: str, options: Sequence[tuple[str, T]]) -> T:
    print(f"\n{title}")
    for idx, (label, _) in enumerate(options, start=1):
        marker = " (default)" if idx == 1 else ""
        print(f"  [{idx}] {label}{marker}")
    while True:
        try:
            raw = input(f"Select [1-{len(options)}] (default 1): ").strip()
        except EOFError as exc:
            raise BackupError(
                "Input closed while waiting for selection (use CLI flags for non-interactive mode)."
            ) from exc
        if not raw:
            return options[0][1]
        if raw.isdigit() and 1 <= (n := int(raw)) <= len(options):
            return options[n - 1][1]
        print(f"Please enter a number between 1 and {len(options)}.")


def format_manifest_summary(manifest: dict[str, Any]) -> str:
    lines = [
        f"Manifest (schema v{manifest.get('schema_version')})",
        f"  Created : {manifest.get('created_at', '?')}",
        f"  Host    : {manifest.get('hostname', '?')} ({manifest.get('arch', '?')})",
        "",
    ]
    targets: dict[str, Any] = manifest.get("targets", {})
    for name in sorted(targets):
        meta = targets[name]
        engine = meta.get("engine", "?")
        lines.append(
            f"  [{name}]  engine={engine} ({meta.get('engine_version', '?')})  runner={meta.get('runner', '?')}"
        )
        if engine == "postgres":
            if g := meta.get("globals"):
                lines.append(
                    f"    globals.sql    {format_bytes(int(g.get('bytes', 0))):>10}  sha256:{str(g.get('sha256', ''))[:12]}"
                )
            for db_name, info in sorted(meta.get("databases", {}).items()):
                lines.append(
                    f"    {name}:{db_name:<18} owner={info.get('owner', '?'):<14} "
                    f"{format_bytes(int(info.get('bytes', 0))):>10}  sha256:{str(info.get('sha256', ''))[:12]}"
                )
        elif engine == "valkey":
            rdb = meta.get("rdb", {})
            lines.append(
                f"    dump.rdb       {format_bytes(int(rdb.get('bytes', 0))):>10}  "
                f"volume={meta.get('volume', '?')}  sha256:{str(rdb.get('sha256', ''))[:12]}"
            )
    return "\n".join(lines)


def pick_restore_target(manifest: dict[str, Any]) -> str:
    options: list[tuple[str, str]] = [("all (restore every target in snapshot)", "all")]
    for tname in sorted(manifest["targets"]):
        tmeta = manifest["targets"][tname]
        if tmeta["engine"] == "postgres":
            total = int(tmeta.get("globals", {}).get("bytes", 0)) + sum(
                int(d.get("bytes", 0)) for d in tmeta.get("databases", {}).values()
            )
            options.append(
                (f"{tname}  (full cluster + globals, {format_bytes(total)})", tname)
            )
            for db_name, info in sorted(tmeta.get("databases", {}).items()):
                options.append(
                    (
                        f"  {tname}:{db_name}  (single DB, owner={info['owner']}, {format_bytes(int(info['bytes']))})",
                        f"{tname}:{db_name}",
                    )
                )
        else:
            rdb_bytes = int(tmeta.get("rdb", {}).get("bytes", 0))
            options.append(
                (f"{tname}  ({tmeta['engine']}, {format_bytes(rdb_bytes)})", tname)
            )
    return prompt_choice("Select target to restore:", options)


def resolve_restore_inputs(
    args: argparse.Namespace,
    *,
    restic_bin: str,
    is_tty: bool,
) -> tuple[RepoConfig, ResticClient, dict[str, Any], dict[str, Any], str]:
    non_interactive_cli = bool(args.target and (args.dry_run or args.yes))

    # 1. Pick repository
    if args.repo:
        repo = select_repos([args.repo], repo_dir=REPO_ENVS_DIR)[0]
    else:
        repos = select_repos(repo_dir=REPO_ENVS_DIR)
        if len(repos) == 1 or not is_tty or non_interactive_cli:
            repo = repos[0]
        else:
            repo = prompt_choice(
                "Select repository:",
                [(f"{r.name} ({r.display_repository})", r) for r in repos],
            )

    client = ResticClient(repo, binary=restic_bin)

    # 2. Pick snapshot
    if args.snapshot:
        snap = client.resolve_snapshot(args.snapshot)
    elif is_tty and not non_interactive_cli:
        snaps = client.snapshots_json()
        if not snaps:
            raise BackupError(f"No snapshots found in repository '{repo.name}'.")
        recent = list(reversed(snaps[-15:]))
        snap_opts = [
            (
                (
                    f"{s.get('short_id') or s['id'][:8]}  {s.get('time', '?')[:19].replace('T', ' ')}  "
                    f"host={s.get('hostname', '?')}  tags={','.join(s.get('tags') or [])}"
                ),
                s,
            )
            for s in recent
        ]
        snap = prompt_choice(f"Select snapshot from '{repo.name}':", snap_opts)
    else:
        snap = client.resolve_snapshot("latest")

    # 3. Fast-read manifest before downloading snapshot payload
    manifest = client.read_manifest(snap)

    # 4. Pick target
    target_spec = args.target
    if not target_spec:
        if not is_tty:
            raise BackupError(
                "Specify --target <all|target|target:db> in non-interactive mode."
            )
        target_spec = pick_restore_target(manifest)

    return repo, client, snap, manifest, target_spec


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------


def cmd_repos(_args: argparse.Namespace) -> int:
    repos = discover_repos(REPO_ENVS_DIR)
    if not repos:
        print(f"No repositories found in {REPO_ENVS_DIR}/*.env")
        return 0
    print(f"{'NAME':<16} {'STATUS':<10} {'REPOSITORY'}")
    print(f"{'-' * 16} {'-' * 10} {'-' * 48}")
    for r in repos:
        print(
            f"{r.name:<16} {'enabled' if r.enabled else 'disabled':<10} {r.display_repository}"
        )
    return 0


def cmd_targets(_args: argparse.Namespace) -> int:
    quadlets = discover_quadlets(UNITS_DIR)
    targets = discover_targets(UNITS_DIR, TARGETS_D_DIR, quadlets=quadlets)
    if not targets:
        print("No database targets discovered.")
        return 0
    print(f"{'TARGET':<20} {'ENGINE':<10} {'RUNNER':<12} {'STATE':<10} {'DEPENDENTS'}")
    print(f"{'-' * 20} {'-' * 10} {'-' * 12} {'-' * 10} {'-' * 36}")
    for t in targets:
        rt = get_runtime(t.runner)
        state = (
            "running" if rt.is_running(t) else ("optional" if t.optional else "stopped")
        )
        deps = rt.resolve_dependents(t, None, quadlets)
        print(
            f"{t.name:<20} {t.engine:<10} {t.runner:<12} {state:<10} {', '.join(deps) or '-'}"
        )
    return 0


def cmd_dump(args: argparse.Namespace) -> int:
    backup_dir = get_backup_dir()
    with backup_lock(backup_dir):
        do_dump(backup_dir, start_stopped=args.start_stopped)
    return 0


def cmd_cleanup(_args: argparse.Namespace) -> int:
    backup_dir = get_backup_dir()
    with backup_lock(backup_dir):
        do_cleanup(backup_dir)
    return 0


def cmd_backup(args: argparse.Namespace) -> int:
    repos = select_repos(args.repo, repo_dir=REPO_ENVS_DIR)
    restic_bin = find_restic()
    backup_dir = get_backup_dir()
    staging_dir = get_staging_dir(backup_dir)
    succeeded: list[str] = []
    failed: list[str] = []

    with backup_lock(backup_dir):
        try:
            do_dump(backup_dir, start_stopped=args.start_stopped)
            for repo in repos:
                logger.info(
                    "Backing up to repo '%s' (%s)...",
                    repo.name,
                    repo.display_repository,
                )
                try:
                    ResticClient(repo, binary=restic_bin).backup(staging_dir)
                    succeeded.append(repo.name)
                except BackupError as exc:
                    logger.error("Backup failed for repo '%s': %s", repo.name, exc)
                    failed.append(repo.name)
        finally:
            do_cleanup(backup_dir)

    if failed:
        summary = f"succeeded: {', '.join(succeeded)}; " if succeeded else ""
        raise BackupError(
            f"Database backup failed ({summary}failed: {', '.join(failed)})."
        )
    logger.info("Database backup completed (%s).", ", ".join(succeeded))
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    repos = select_repos(args.repo, repo_dir=REPO_ENVS_DIR)
    restic_bin = find_restic()
    failed: list[str] = []
    for repo in repos:
        print(f"=== {repo.name} ({repo.display_repository}) ===")
        try:
            ResticClient(repo, binary=restic_bin).print_snapshots()
        except BackupError as exc:
            logger.error("Could not list snapshots for repo '%s': %s", repo.name, exc)
            failed.append(repo.name)
    if failed:
        raise BackupError(f"Failed to list snapshots for: {', '.join(failed)}")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    repos = select_repos(args.repo, repo_dir=REPO_ENVS_DIR)
    restic_bin = find_restic()
    failed: list[str] = []
    for repo in repos:
        logger.info(
            "Verifying repository '%s' (%s)...", repo.name, repo.display_repository
        )
        try:
            ResticClient(repo, binary=restic_bin).check()
        except BackupError as exc:
            logger.error("Verification failed for repository '%s': %s", repo.name, exc)
            failed.append(repo.name)
    if failed:
        raise BackupError(f"Repository verification failed for: {', '.join(failed)}")
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    restic_bin = find_restic()
    if args.repo:
        repo = select_repos([args.repo], repo_dir=REPO_ENVS_DIR)[0]
    else:
        repos = select_repos(repo_dir=REPO_ENVS_DIR)
        repo = (
            repos[0]
            if len(repos) == 1 or not sys.stdin.isatty()
            else prompt_choice(
                "Select repository to inspect:",
                [(f"{r.name} ({r.display_repository})", r) for r in repos],
            )
        )
    client = ResticClient(repo, binary=restic_bin)
    snap = client.resolve_snapshot(args.snapshot)
    manifest = client.read_manifest(snap)
    snap_id = snap.get("short_id") or snap["id"]
    print(f"=== {repo.name} / snapshot {snap_id} ===")
    print(format_manifest_summary(manifest))
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    restic_bin = find_restic()
    is_tty = sys.stdin.isatty()

    repo, client, snap, manifest, target_spec = resolve_restore_inputs(
        args, restic_bin=restic_bin, is_tty=is_tty
    )

    quadlets = discover_quadlets(UNITS_DIR)
    live_targets = {
        t.name: t for t in discover_targets(UNITS_DIR, TARGETS_D_DIR, quadlets=quadlets)
    }
    steps = build_restore_plan(manifest, target_spec, live_targets, quadlets)
    print_restore_plan(repo, snap, manifest, steps)

    if args.dry_run:
        logger.info("Dry run complete. No changes were made.")
        return 0

    if not args.yes:
        if not is_tty:
            raise BackupError("Pass --yes to confirm restore in non-interactive mode.")
        ans = input(
            "Proceed with restore? This will overwrite live database state. [y/N] "
        ).strip()
        if ans.lower() != "y":
            print("Aborted.")
            return 0

    for runner in {step.target.runner for step in steps}:
        get_runtime(runner).require_available()

    backup_dir = get_backup_dir()
    include_paths = [entry["path"] for step in steps for entry in step.files]
    with (
        backup_lock(backup_dir),
        tempfile.TemporaryDirectory(
            prefix="quadlets-restore-", dir=backup_dir
        ) as tmp_str,
    ):
        restore_tmp = Path(tmp_str)
        client.extract(snap, restore_tmp, include_paths=include_paths)
        verify_extracted_files(restore_tmp, steps)
        for step in steps:
            get_engine(step.target.engine).restore(
                step,
                manifest["targets"][step.target.name],
                restore_tmp,
                get_runtime(step.target.runner),
            )

    print("\n=== Post-Restore Status ===")
    for step in steps:
        rt = get_runtime(step.target.runner)
        db_state = "running" if rt.is_running(step.target) else "NOT RUNNING"
        print(f"  {step.target.container}: {db_state}")
        for dep in step.active_dependents:
            state = "active" if rt.is_dependent_active(dep) else "INACTIVE"
            print(f"    -> {dep}: {state}")
    logger.info("Restore completed for target: %s", target_spec)
    return 0


ExportMode = Literal["tar", "raw", "dir"]


def detect_export_mode(output_path: Path) -> ExportMode:
    name_lower = output_path.name.lower()
    if name_lower.endswith((".tar.gz", ".tgz")):
        return "tar"
    if name_lower.endswith((".dump", ".rdb")):
        return "raw"
    return "dir"


def validate_export_destination(
    output_path: Path, mode: ExportMode, *, force: bool
) -> None:
    if mode in {"tar", "raw"}:
        if output_path.is_dir():
            raise BackupError(
                f"Output path '{output_path}' is a directory; expected a file path."
            )
        if output_path.exists() and not force:
            raise BackupError(
                f"Output file already exists: {output_path} (pass --force to overwrite)."
            )
    else:
        if output_path.exists() and not output_path.is_dir():
            raise BackupError(
                f"Output path '{output_path}' exists and is not a directory."
            )
        if output_path.is_dir() and any(output_path.iterdir()) and not force:
            raise BackupError(
                f"Output directory is not empty: {output_path} (pass --force to overwrite)."
            )


def select_export_targets(
    manifest: dict[str, Any], target_spec: str
) -> list[tuple[str, str | None]]:
    manifest_targets: dict[str, Any] = manifest.get("targets", {})
    if target_spec == "all":
        return [(name, None) for name in sorted(manifest_targets)]
    tname, _, only_db = target_spec.partition(":")
    if tname not in manifest_targets:
        avail = ", ".join(sorted(manifest_targets)) or "(none)"
        raise BackupError(f"Target '{tname}' not found. Available: {avail}")
    return [(tname, only_db or None)]


def filter_manifest_for_export(
    manifest: dict[str, Any], selected: Sequence[tuple[str, str | None]]
) -> dict[str, Any]:
    filtered_targets: dict[str, Any] = {}
    manifest_targets: dict[str, Any] = manifest.get("targets", {})
    for tname, only_db in selected:
        tmeta = dict(manifest_targets[tname])
        if only_db is not None and tmeta.get("engine") == "postgres":
            dbs = tmeta.get("databases", {})
            tmeta["databases"] = {only_db: dbs[only_db]}
            tmeta.pop("globals", None)
        filtered_targets[tname] = tmeta
    return {
        "schema_version": manifest.get("schema_version", SCHEMA_VERSION),
        "created_at": manifest.get("created_at"),
        "hostname": manifest.get("hostname"),
        "arch": manifest.get("arch"),
        "targets": filtered_targets,
    }


def materialize_export(
    source_dir: Path,
    manifest: dict[str, Any],
    files: Sequence[dict[str, Any]],
    output_path: Path,
    mode: ExportMode,
) -> None:
    if mode == "raw":
        if len(files) != 1:
            raise BackupError(
                f"Raw file export ({output_path.name}) requires exactly 1 file, "
                f"but target resolved to {len(files)} file(s). "
                "Use a directory or .tar.gz output instead."
            )
        src_file = safe_subpath(source_dir, files[0]["path"])
        output_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{output_path.name}.", dir=output_path.parent
        )
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            shutil.copyfile(src_file, tmp_path)
            os.replace(tmp_path, output_path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        return

    manifest_json = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    if mode == "tar":
        output_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{output_path.name}.", dir=output_path.parent
        )
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            manifest_src = source_dir / "manifest.json"
            manifest_src.write_text(manifest_json, encoding="utf-8")
            with tarfile.open(tmp_path, "w:gz") as tf:
                tf.add(manifest_src, arcname="manifest.json")
                for entry in files:
                    src_file = safe_subpath(source_dir, entry["path"])
                    tf.add(src_file, arcname=entry["path"])
            os.replace(tmp_path, output_path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        return

    output_path.mkdir(parents=True, exist_ok=True)
    (output_path / "manifest.json").write_text(manifest_json, encoding="utf-8")
    for entry in files:
        src_file = safe_subpath(source_dir, entry["path"])
        dst_file = safe_subpath(output_path, entry["path"])
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src_file, dst_file)


def cmd_export(args: argparse.Namespace) -> int:
    if args.live and (args.repo or args.snapshot):
        raise BackupError("--live cannot be combined with --repo or --snapshot.")
    if args.start_stopped and not args.live:
        raise BackupError("--start-stopped is only valid with --live.")

    is_tty = sys.stdin.isatty()
    if args.live:
        target_spec = args.target
        if not target_spec:
            discovered = discover_targets(UNITS_DIR, TARGETS_D_DIR)
            if not discovered:
                raise BackupError(
                    "No database backup targets discovered "
                    "(add Label=backup.engine=... to .container units or backups/targets.d/*.json)."
                )
            if is_tty and len(discovered) > 1:
                choices: list[tuple[str, str]] = [
                    ("all (every database target)", "all")
                ]
                for t in discovered:
                    choices.append((f"{t.name} ({t.engine})", t.name))
                target_spec = prompt_choice("Select target to export:", choices)
            else:
                target_spec = "all"

        ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        output_path = (
            Path(args.output) if args.output else Path(f"quadlets-export-{ts}")
        )
        mode = detect_export_mode(output_path)
        validate_export_destination(output_path, mode, force=args.force)

        backup_dir = get_backup_dir()
        backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(
            prefix="quadlets-export-", dir=backup_dir
        ) as tmp_str:
            tmp_dir = Path(tmp_str)
            manifest = do_dump(
                backup_dir,
                start_stopped=args.start_stopped,
                target_spec=target_spec,
                staging_dir=tmp_dir,
            )
            selected = select_export_targets(manifest, target_spec)
            files: list[dict[str, Any]] = []
            for tname, only_db in selected:
                tfiles, _ = collect_step_files(manifest["targets"][tname], only_db)
                files.extend(tfiles)
            if mode == "raw" and len(files) != 1:
                raise BackupError(
                    f"Raw file export ({output_path.name}) requires exactly 1 file, "
                    f"but target '{target_spec}' resolved to {len(files)} file(s). "
                    "Use a directory or .tar.gz output instead."
                )
            filtered = filter_manifest_for_export(manifest, selected)
            materialize_export(tmp_dir, filtered, files, output_path, mode)
    else:
        restic_bin = find_restic()
        restore_ns = argparse.Namespace(
            repo=args.repo,
            snapshot=args.snapshot,
            target=args.target,
            dry_run=False,
            yes=bool(args.target),
        )
        _repo, client, snap, manifest, target_spec = resolve_restore_inputs(
            restore_ns, restic_bin=restic_bin, is_tty=is_tty
        )
        selected = select_export_targets(manifest, target_spec)
        files = []
        verify_plans: list[RestorePlan] = []
        for tname, only_db in selected:
            tmeta = manifest["targets"][tname]
            tfiles, apply_globals = collect_step_files(tmeta, only_db)
            files.extend(tfiles)
            verify_plans.append(
                RestorePlan(
                    target=BackupTarget(
                        name=tname,
                        engine=tmeta["engine"],
                        runner=tmeta.get("runner", "podman"),
                        container=tmeta.get("container", tname),
                    ),
                    only_db=only_db,
                    files=tfiles,
                    total_bytes=sum(int(f.get("bytes", 0)) for f in tfiles),
                    apply_globals=apply_globals,
                    dependent_services=[],
                    active_dependents=[],
                )
            )

        snap_id = snap.get("short_id") or snap["id"][:8]
        output_path = (
            Path(args.output) if args.output else Path(f"quadlets-export-{snap_id}")
        )
        mode = detect_export_mode(output_path)
        validate_export_destination(output_path, mode, force=args.force)
        if mode == "raw" and len(files) != 1:
            raise BackupError(
                f"Raw file export ({output_path.name}) requires exactly 1 file, "
                f"but target '{target_spec}' resolved to {len(files)} file(s). "
                "Use a directory or .tar.gz output instead."
            )

        backup_dir = get_backup_dir()
        backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        include_paths = [entry["path"] for entry in files]
        with tempfile.TemporaryDirectory(
            prefix="quadlets-export-", dir=backup_dir
        ) as tmp_str:
            tmp_dir = Path(tmp_str)
            client.extract(snap, tmp_dir, include_paths=include_paths)
            verify_extracted_files(tmp_dir, verify_plans)
            filtered = filter_manifest_for_export(manifest, selected)
            materialize_export(tmp_dir, filtered, files, output_path, mode)

    total_bytes = sum(int(f.get("bytes", 0)) for f in files)
    print(
        f"Exported {len(files)} file(s) ({format_bytes(total_bytes)}) to {output_path}"
    )
    return 0


def cmd_schedule(args: argparse.Namespace) -> int:
    systemd_dir = systemd_user_dir()
    rendered_units = (
        ("quadlets-backup.service.in", "quadlets-backup.service"),
        ("quadlets-backup-verify.service.in", "quadlets-backup-verify.service"),
    )
    linked_units = (
        Path("quadlets-backup.timer"),
        Path("quadlets-backup-verify.timer"),
        Path("podman-auto-update.timer.d/schedule.conf"),
        Path("podman-auto-update.service.d/order.conf"),
    )

    if args.disable:
        run(
            [
                "systemctl",
                "--user",
                "disable",
                "--now",
                "quadlets-backup.timer",
                "quadlets-backup-verify.timer",
            ],
            check=False,
        )
        for _, out_name in rendered_units:
            (systemd_dir / out_name).unlink(missing_ok=True)
        for rel in linked_units:
            (systemd_dir / rel).unlink(missing_ok=True)
        run(["systemctl", "--user", "daemon-reload"])
        logger.info("Disabled and removed automatic database backup timers.")
        return 0

    (systemd_dir / "podman-auto-update.timer.d").mkdir(parents=True, exist_ok=True)
    (systemd_dir / "podman-auto-update.service.d").mkdir(parents=True, exist_ok=True)

    for tmpl_name, out_name in rendered_units:
        rendered = (
            (SYSTEMD_SRC_DIR / tmpl_name)
            .read_text(encoding="utf-8")
            .replace("@REPO_DIR@", str(REPO_DIR))
            .replace("@MANAGER_DIR@", str(MANAGER_DIR))
        )
        (systemd_dir / out_name).write_text(rendered, encoding="utf-8")

    for rel in linked_units:
        dst = systemd_dir / rel
        dst.unlink(missing_ok=True)
        dst.symlink_to(SYSTEMD_SRC_DIR / rel)

    run(["systemctl", "--user", "daemon-reload"])
    enable_cmd = ["systemctl", "--user", "enable"] + (
        [] if args.no_start else ["--now"]
    )
    run([*enable_cmd, "quadlets-backup.timer", "quadlets-backup-verify.timer"])
    run(
        [
            "systemctl",
            "--user",
            "list-timers",
            "quadlets-backup.timer",
            "quadlets-backup-verify.timer",
            "--no-pager",
        ]
    )
    return 0


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="quadlets backup",
        description="Database backup management for Podman Quadlets using restic.",
    )
    sub = parser.add_subparsers(dest="command", metavar="<command>", required=True)

    sub.add_parser("repos", help="List discovered restic repositories.")
    sub.add_parser(
        "targets",
        help="List discovered database targets and resolved dependent services.",
    )

    for name, help_text in (
        ("backup", "Run single-pass dump and back up to enabled repositories."),
        ("list", "List snapshots across enabled repositories."),
        ("verify", "Run `restic check` across enabled repositories."),
    ):
        aliases = ["run"] if name == "backup" else []
        p = sub.add_parser(name, aliases=aliases, help=help_text)
        p.add_argument(
            "--repo",
            action="append",
            help="Specific repository name (repeatable; default: all enabled).",
        )
        if name == "backup":
            p.add_argument(
                "--start-stopped",
                action="store_true",
                help="Temporarily start stopped DB targets for dumping, then stop them again.",
            )

    p_inspect = sub.add_parser(
        "inspect", help="Inspect structured manifest.json inside a snapshot."
    )
    p_inspect.add_argument(
        "--repo", help="Repository name (default: first enabled or interactive prompt)."
    )
    p_inspect.add_argument(
        "--snapshot",
        default="latest",
        help="Snapshot ID or 'latest' (default: latest).",
    )

    p_restore = sub.add_parser(
        "restore", help="Restore database target(s) interactively or via CLI flags."
    )
    p_restore.add_argument("--repo", help="Repository name.")
    p_restore.add_argument("--snapshot", help="Snapshot ID or 'latest'.")
    p_restore.add_argument("--target", help="Target: all, <target>, or <target>:<db>.")
    p_restore.add_argument(
        "--dry-run",
        action="store_true",
        help="Show restore plan without modifying live state.",
    )
    p_restore.add_argument(
        "--yes", "-y", action="store_true", help="Skip interactive confirmation prompt."
    )

    p_export = sub.add_parser(
        "export",
        help="Export database dump(s) from a restic snapshot or live containers (--live).",
    )
    p_export.add_argument(
        "--live",
        action="store_true",
        help="Dump directly from live containers instead of a restic snapshot.",
    )
    p_export.add_argument("--repo", help="Repository name (snapshot mode).")
    p_export.add_argument("--snapshot", help="Snapshot ID or 'latest' (snapshot mode).")
    p_export.add_argument("--target", help="Target: all, <target>, or <target>:<db>.")
    p_export.add_argument(
        "-o",
        "--output",
        help="Output path (.tar.gz/.tgz archive, .dump/.rdb raw file, or directory).",
    )
    p_export.add_argument(
        "--start-stopped",
        action="store_true",
        help="Temporarily start stopped DB targets during --live export.",
    )
    p_export.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="Overwrite an existing output file or non-empty directory.",
    )

    p_sched = sub.add_parser(
        "schedule",
        help="Install or disable daily backup and weekly verify systemd timers.",
    )
    sched_group = p_sched.add_mutually_exclusive_group()
    sched_group.add_argument(
        "--no-start",
        action="store_true",
        help="Enable timers without starting them immediately.",
    )
    sched_group.add_argument(
        "--disable",
        action="store_true",
        help="Disable and remove automatic database backup and verify timers.",
    )

    p_dump = sub.add_parser(
        "dump", help="Stage database dumps and manifest.json without running restic."
    )
    p_dump.add_argument(
        "--start-stopped",
        action="store_true",
        help="Temporarily start stopped DB targets for dumping, then stop them again.",
    )
    sub.add_parser("cleanup", help="Remove staging directory.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    configure_logging()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    if not raw_argv:
        parser._action_groups.reverse()
        parser.print_help()
        return 0
    args = parser.parse_args(raw_argv)
    handlers = {
        "repos": cmd_repos,
        "targets": cmd_targets,
        "backup": cmd_backup,
        "run": cmd_backup,
        "list": cmd_list,
        "verify": cmd_verify,
        "inspect": cmd_inspect,
        "restore": cmd_restore,
        "export": cmd_export,
        "schedule": cmd_schedule,
        "dump": cmd_dump,
        "cleanup": cmd_cleanup,
    }
    try:
        return handlers[args.command](args)
    except BackupError as exc:
        logger.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        print("\nAborted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
