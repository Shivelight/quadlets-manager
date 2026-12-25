"""Read-only diagnostics (`quadlets doctor`) for host, tools, symlinks, secrets, and backups."""

from __future__ import annotations

import argparse
import dataclasses
import getpass
import os
import re
import shutil
import stat
import sys
import time
from typing import Literal

import _common
import _secrets
import _setup

BACKUP_STALE_HOURS = 26
QUADLET_INFO_RE = re.compile(r"^quadlet-generator\[\d+\]: Loading source ")

Status = Literal["OK", "WARN", "FAIL"]


@dataclasses.dataclass(frozen=True)
class CheckResult:
    """Single diagnostic check outcome for `quadlets doctor`."""

    status: Status
    label: str
    detail: str
    hint: str | None = None


def fmt_semver(ver: tuple[int, int, int]) -> str:
    return f"{ver[0]}.{ver[1]}.{ver[2]}"


def is_unit_enabled(unit: str) -> bool:
    res = _common.run(
        ["systemctl", "--user", "is-enabled", unit], capture=True, check=False
    )
    return res.returncode == 0


def is_unit_active(unit: str) -> bool:
    res = _common.run(
        ["systemctl", "--user", "is-active", unit], capture=True, check=False
    )
    return res.returncode == 0


def check_timer(unit: str, hint: str) -> CheckResult:
    enabled = is_unit_enabled(unit)
    active = is_unit_active(unit)
    if enabled and active:
        return CheckResult("OK", unit, "enabled and active")
    if enabled:
        return CheckResult("WARN", unit, "enabled but inactive", hint=hint)
    if active:
        return CheckResult("WARN", unit, "active but disabled", hint=hint)
    return CheckResult("WARN", unit, "disabled", hint=hint)


def format_age(seconds: float) -> str:
    secs = max(0, int(seconds))
    if secs < 60:
        return f"{secs}s"
    mins = secs // 60
    if mins < 60:
        return f"{mins}m"
    hours = mins // 60
    rem_mins = mins % 60
    if hours < 48:
        return f"{hours}h {rem_mins}m" if rem_mins else f"{hours}h"
    days = hours // 24
    return f"{days}d"


def check_prerequisites() -> list[CheckResult]:
    results: list[CheckResult] = []

    # Python version
    py_ver = (sys.version_info.major, sys.version_info.minor, sys.version_info.micro)
    if py_ver >= _common.MIN_PYTHON_VERSION:
        results.append(CheckResult("OK", "python3", fmt_semver(py_ver)))
    else:
        results.append(
            CheckResult(
                "FAIL",
                "python3",
                f"{fmt_semver(py_ver)} (requires >= {fmt_semver(_common.MIN_PYTHON_VERSION)})",
            )
        )

    # Podman version
    podman_bin = shutil.which("podman")
    if not podman_bin:
        results.append(CheckResult("FAIL", "podman", "not installed"))
    else:
        res = _common.run([podman_bin, "--version"], capture=True, check=False)
        out = (res.stdout or b"").decode("utf-8", errors="replace").strip()
        pod_ver = _common.extract_semver(out)
        if pod_ver and pod_ver >= _common.MIN_PODMAN_VERSION:
            results.append(CheckResult("OK", "podman", fmt_semver(pod_ver)))
        elif pod_ver:
            results.append(
                CheckResult(
                    "FAIL",
                    "podman",
                    f"{fmt_semver(pod_ver)} (requires >= {fmt_semver(_common.MIN_PODMAN_VERSION)})",
                )
            )
        else:
            results.append(
                CheckResult("WARN", "podman", f"could not parse version ({out!r})")
            )

    # systemd --user
    if not shutil.which("systemctl"):
        results.append(CheckResult("FAIL", "systemd --user", "systemctl not installed"))
    else:
        res = _common.run(
            ["systemctl", "--user", "show-environment"], capture=True, check=False
        )
        if res.returncode == 0:
            results.append(CheckResult("OK", "systemd --user", "reachable"))
        else:
            results.append(
                CheckResult(
                    "FAIL",
                    "systemd --user",
                    "unreachable (check XDG_RUNTIME_DIR / user session)",
                )
            )

    # User lingering
    user = getpass.getuser()
    if shutil.which("loginctl"):
        res = _common.run(
            ["loginctl", "show-user", user, "--property=Linger"],
            capture=True,
            check=False,
        )
        out = (res.stdout or b"").decode("utf-8", errors="replace").strip()
        if out == "Linger=yes":
            results.append(CheckResult("OK", "lingering", f"enabled for {user}"))
        else:
            results.append(
                CheckResult(
                    "WARN",
                    "lingering",
                    f"disabled for {user}",
                    hint=f"sudo loginctl enable-linger {user}",
                )
            )

    # git
    if shutil.which("git"):
        results.append(CheckResult("OK", "git", "installed"))
    else:
        results.append(CheckResult("WARN", "git", "not installed"))

    # ~/.local/bin in PATH
    bin_dir = _common.bin_install_dir()
    path_entries = os.environ.get("PATH", "").split(os.pathsep)
    if str(bin_dir) in path_entries:
        results.append(CheckResult("OK", "PATH", f"{bin_dir} present"))
    else:
        results.append(
            CheckResult(
                "WARN",
                "PATH",
                f"{bin_dir} not in PATH",
                hint=f'export PATH="{bin_dir}:$PATH"',
            )
        )

    return results


def check_pinned_tools() -> list[CheckResult]:
    req_tools = _common.required_tools()
    if not req_tools:
        return [CheckResult("OK", "pinned tools", "none required by this repo")]
    results: list[CheckResult] = []
    for tool in req_tools:
        pinned_str = _common.pinned_tool_version(tool)
        pinned_ver = _common.parse_semver(pinned_str)
        bin_path = _common.find_binary(tool)
        if not bin_path:
            results.append(
                CheckResult(
                    "WARN",
                    tool,
                    f"not installed (pinned: v{pinned_str})",
                    hint=f"quadlets setup tools {tool}",
                )
            )
            continue

        line = _setup.binary_version_line(bin_path)
        found_ver = _common.extract_semver(line)
        if found_ver and pinned_ver and found_ver < pinned_ver:
            results.append(
                CheckResult(
                    "WARN",
                    tool,
                    f"v{fmt_semver(found_ver)} < pinned v{pinned_str} ({bin_path})",
                    hint=f"quadlets setup tools {tool}",
                )
            )
        elif found_ver:
            results.append(
                CheckResult("OK", tool, f"v{fmt_semver(found_ver)} ({bin_path})")
            )
        else:
            results.append(
                CheckResult(
                    "WARN",
                    tool,
                    f"installed at {bin_path} (could not parse version)",
                )
            )

        if tool == "age" and not _common.find_binary("age-keygen"):
            results.append(
                CheckResult(
                    "WARN",
                    "age-keygen",
                    "not installed",
                    hint="quadlets setup tools age --force",
                )
            )
    return results


def check_symlinks_and_systemd() -> list[CheckResult]:
    results: list[CheckResult] = []
    sdir = _common.systemd_containers_dir()
    link_path = _common.systemd_link()
    expected_units = _common.UNITS_DIR.resolve()

    if sdir.is_symlink():
        results.append(
            CheckResult(
                "WARN",
                "quadlets symlink",
                f"legacy top-level symlink {sdir} -> {os.readlink(sdir)}",
                hint="quadlets setup link",
            )
        )
    elif link_path.is_symlink() and link_path.resolve() == expected_units:
        results.append(
            CheckResult("OK", "quadlets symlink", f"{link_path} -> {_common.UNITS_DIR}")
        )
    elif link_path.exists() or link_path.is_symlink():
        results.append(
            CheckResult(
                "FAIL",
                "quadlets symlink",
                f"{link_path} points to {link_path.resolve()} (expected {_common.UNITS_DIR})",
                hint="quadlets setup link",
            )
        )
    else:
        results.append(
            CheckResult(
                "FAIL",
                "quadlets symlink",
                f"{link_path} missing",
                hint="quadlets setup link",
            )
        )

    # quadlets.target
    user_dir = _common.systemd_user_dir()
    target_link = user_dir / "quadlets.target"
    expected_target = (_common.SYSTEMD_SRC_DIR / "quadlets.target").resolve()
    if target_link.is_symlink() and target_link.resolve() == expected_target:
        if is_unit_enabled("quadlets.target"):
            results.append(CheckResult("OK", "quadlets.target", "linked and enabled"))
        else:
            results.append(
                CheckResult(
                    "WARN",
                    "quadlets.target",
                    "linked but not enabled",
                    hint="quadlets setup link",
                )
            )
    else:
        results.append(
            CheckResult(
                "FAIL",
                "quadlets.target",
                f"{target_link} missing or pointing elsewhere",
                hint="quadlets setup link",
            )
        )

    # CLI symlinks for non-underscore files in manager/bin/
    bin_dir = _common.bin_install_dir()
    for src in _common.public_bin_files():
        dst = bin_dir / src.name
        if dst.is_symlink() and dst.resolve() == src.resolve():
            results.append(CheckResult("OK", f"bin/{src.name}", f"{dst} -> {src}"))
        else:
            results.append(
                CheckResult(
                    "WARN",
                    f"bin/{src.name}",
                    f"{dst} missing or not linked to {src}",
                    hint="quadlets setup link",
                )
            )

    # Bash completion
    comp = _common.completion_file()
    if comp.is_file():
        results.append(CheckResult("OK", "bash completion", str(comp)))
    else:
        results.append(
            CheckResult(
                "WARN",
                "bash completion",
                f"{comp} missing",
                hint="quadlets setup completion",
            )
        )

    # podman-auto-update.timer
    results.append(
        check_timer(
            "podman-auto-update.timer",
            "systemctl --user enable --now podman-auto-update.timer",
        )
    )

    # Quadlet syntax validation via dryrun
    try:
        quadlet_bin = _common.find_quadlet_bin()
    except _common.CLIError:
        results.append(
            CheckResult("WARN", "quadlet syntax", "quadlet binary not found")
        )
    else:
        res = _common.run([quadlet_bin, "-dryrun", "-user"], capture=True, check=False)
        err_lines = [
            line.strip()
            for line in (res.stderr or b"")
            .decode("utf-8", errors="replace")
            .splitlines()
            if line.strip() and not QUADLET_INFO_RE.match(line.strip())
        ]
        if res.returncode == 0 and not err_lines:
            results.append(CheckResult("OK", "quadlet syntax", "valid"))
        else:
            first_err = err_lines[0] if err_lines else f"exit {res.returncode}"
            results.append(
                CheckResult(
                    "FAIL",
                    "quadlet syntax",
                    first_err,
                    hint="quadlets dryrun --errors",
                )
            )

    return results


def check_repo_and_secrets() -> list[CheckResult]:
    results: list[CheckResult] = []

    if _common.UNITS_DIR.is_dir():
        results.append(CheckResult("OK", "units/", str(_common.UNITS_DIR)))
    else:
        results.append(CheckResult("FAIL", "units/", f"{_common.UNITS_DIR} missing"))

    target_conf = _common.UNITS_DIR / "container.d" / "target.conf"
    if target_conf.is_file():
        results.append(CheckResult("OK", "target.conf", str(target_conf)))
    else:
        results.append(
            CheckResult(
                "WARN",
                "target.conf",
                "units/container.d/target.conf missing (containers won't join quadlets.target automatically)",
                hint="quadlets init",
            )
        )

    # secrets/ strategy
    if not _common.repo_uses_secrets():
        results.append(CheckResult("OK", "secrets", "not used by this repo"))
        return results

    sec_dir = _common.SECRETS_DIR
    if sec_dir.is_symlink() and not sec_dir.is_dir():
        results.append(
            CheckResult(
                "FAIL",
                "secrets/",
                f"broken symlink -> {os.readlink(sec_dir)}",
                hint="Restore/clone the secrets target directory or update the symlink",
            )
        )
    elif sec_dir.is_symlink():
        results.append(
            CheckResult("OK", "secrets/", f"symlink -> {os.readlink(sec_dir)}")
        )
    elif sec_dir.is_dir():
        mode = "submodule" if (sec_dir / ".git").is_file() else "directory"
        results.append(CheckResult("OK", "secrets/", mode))
    else:
        results.append(
            CheckResult("WARN", "secrets/", "not configured", hint="quadlets init")
        )

    if sec_dir.is_dir():
        if _common.SOPS_CONFIG.is_file():
            results.append(CheckResult("OK", "secrets/.sops.yaml", "present"))
        else:
            results.append(
                CheckResult(
                    "WARN",
                    "secrets/.sops.yaml",
                    "missing",
                    hint="quadlets init",
                )
            )

        keys_file = _common.age_keys_file()
        if not keys_file.is_file():
            results.append(CheckResult("WARN", "age key", f"{keys_file} missing"))
        else:
            perm = stat.S_IMODE(keys_file.stat().st_mode)
            if perm & 0o077:
                results.append(
                    CheckResult(
                        "WARN",
                        "age key",
                        f"{keys_file} permissions {oct(perm)} (should be 0600)",
                        hint=f"chmod 600 {keys_file}",
                    )
                )
            else:
                results.append(CheckResult("OK", "age key", f"{keys_file} (0600)"))

    if not _common.ENV_FILE.is_file():
        results.append(
            CheckResult(
                "WARN",
                ".env",
                "missing",
                hint="quadlets setup all (or quadlets secrets decrypt)",
            )
        )
    else:
        sentinel = None
        for line in _common.ENV_FILE.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s.startswith("SECRET_CONFIGURED="):
                sentinel = s.split("=", 1)[1].strip()
        if sentinel == "0":
            results.append(
                CheckResult(
                    "WARN",
                    ".env",
                    "SECRET_CONFIGURED=0 (placeholder credentials)",
                    hint="Edit .env and set SECRET_CONFIGURED=1, then run: quadlets secrets sync",
                )
            )
        else:
            results.append(CheckResult("OK", ".env", "configured"))

    # Secrets audit summary
    sops_bin = _common.find_binary("sops")
    if sops_bin and sec_dir.is_dir():
        findings = _secrets.audit_secrets(str(sops_bin))
        backed_up = [f for f in findings if f.kind == "BACKED UP"]
        critical = [
            f
            for f in findings
            if f.kind in {"TRACKED SECRET", "UNENCRYPTABLE", "BROKEN SYMLINK"}
        ]
        warnings = [
            f
            for f in findings
            if f.kind
            in {
                "LOCAL EDITS",
                "DRIFTED",
                "NOT BACKED UP",
                "MISSING PLAINTEXT",
                "UNDECRYPTABLE",
            }
        ]
        if critical:
            summary = ", ".join(f"{f.kind}: {f.path}" for f in critical[:3])
            results.append(
                CheckResult(
                    "FAIL",
                    "secrets audit",
                    f"{len(critical)} critical ({summary})",
                    hint="quadlets secrets audit",
                )
            )
        elif warnings:
            summary = ", ".join(f"{f.kind}: {f.path}" for f in warnings[:3])
            results.append(
                CheckResult(
                    "WARN",
                    "secrets audit",
                    f"{len(warnings)} issue(s) ({summary})",
                    hint="quadlets secrets audit",
                )
            )
        else:
            results.append(
                CheckResult(
                    "OK",
                    "secrets audit",
                    f"{len(backed_up)} file(s) backed up, 0 issues",
                )
            )

    return results


def check_backups() -> list[CheckResult]:
    results: list[CheckResult] = []
    if not _common.repo_uses_backups():
        return [CheckResult("OK", "backups", "not used (no backup targets)")]
    if not _common.has_configured_backup_repos():
        results.append(
            CheckResult(
                "WARN",
                "backup repos",
                "none configured in backups/repo/",
                hint="quadlets init (or quadlets setup all)",
            )
        )
        return results

    repo_files = sorted(
        [
            *_common.BACKUPS_REPO_DIR.glob("*.env"),
            *_common.BACKUPS_REPO_DIR.glob("*.env.local"),
        ]
    )
    results.append(
        CheckResult(
            "OK",
            "backup repos",
            f"{len(repo_files)} configured ({', '.join(p.name for p in repo_files)})",
        )
    )

    user_dir = _common.systemd_user_dir()
    expected_exec = str(_common.BIN_DIR / "quadlets")
    for svc in ("quadlets-backup.service", "quadlets-backup-verify.service"):
        svc_path = user_dir / svc
        if not svc_path.is_file():
            results.append(
                CheckResult(
                    "WARN",
                    svc,
                    "not installed",
                    hint="quadlets backup schedule",
                )
            )
        elif expected_exec not in svc_path.read_text(encoding="utf-8"):
            results.append(
                CheckResult(
                    "WARN",
                    svc,
                    f"stale ExecStart (expected {expected_exec})",
                    hint="quadlets backup schedule",
                )
            )
        else:
            results.append(CheckResult("OK", svc, "up to date"))

    for timer in ("quadlets-backup.timer", "quadlets-backup-verify.timer"):
        results.append(check_timer(timer, "quadlets backup schedule"))

    # Backup last run status and freshness
    res = _common.run(
        [
            "systemctl",
            "--user",
            "show",
            "--timestamp=unix",
            "-p",
            "ActiveState,Result,ExecMainStatus,ExecMainExitTimestamp",
            "quadlets-backup.service",
        ],
        capture=True,
        check=False,
    )
    if res.returncode == 0:
        props: dict[str, str] = {}
        for line in (res.stdout or b"").decode("utf-8", errors="replace").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                props[k.strip()] = v.strip()
        active = props.get("ActiveState", "")
        result = props.get("Result", "")
        exit_status = props.get("ExecMainStatus", "")
        exit_ts_raw = props.get("ExecMainExitTimestamp", "")
        if active == "activating":
            results.append(CheckResult("OK", "backup last run", "running now"))
        elif not exit_ts_raw or exit_ts_raw == "n/a":
            results.append(
                CheckResult(
                    "WARN",
                    "backup last run",
                    "never run yet",
                    hint="quadlets backup run",
                )
            )
        elif result != "success" or exit_status not in {"", "0"}:
            results.append(
                CheckResult(
                    "FAIL",
                    "backup last run",
                    f"failed (result={result or 'unknown'}, exit={exit_status or '?'})",
                    hint="quadlets logs quadlets-backup",
                )
            )
        elif exit_ts_raw.startswith("@"):
            try:
                exit_ts = float(exit_ts_raw[1:])
            except ValueError:
                results.append(
                    CheckResult("OK", "backup last run", f"success ({exit_ts_raw})")
                )
            else:
                age_secs = max(0.0, time.time() - exit_ts)
                age_str = format_age(age_secs)
                if age_secs > BACKUP_STALE_HOURS * 3600:
                    results.append(
                        CheckResult(
                            "WARN",
                            "backup last run",
                            f"success ({age_str} ago, stale >{BACKUP_STALE_HOURS}h)",
                            hint="quadlets backup run",
                        )
                    )
                else:
                    results.append(
                        CheckResult("OK", "backup last run", f"success ({age_str} ago)")
                    )

    return results


def cmd_doctor(_args: argparse.Namespace) -> int:
    sections: list[tuple[str, list[CheckResult]]] = [
        ("Prerequisites", check_prerequisites()),
        ("Pinned Tools", check_pinned_tools()),
        ("Symlinks & Systemd", check_symlinks_and_systemd()),
        ("Repository & Secrets", check_repo_and_secrets()),
        ("Backups", check_backups()),
    ]

    ok_count = 0
    warn_count = 0
    fail_count = 0
    tag_colors = {
        "OK": _common.GREEN,
        "WARN": _common.YELLOW,
        "FAIL": _common.RED,
    }

    for title, checks in sections:
        print(f"==> {title}")
        for item in checks:
            if item.status == "OK":
                ok_count += 1
            elif item.status == "WARN":
                warn_count += 1
            else:
                fail_count += 1
            color = tag_colors[item.status]
            print(
                f"  {color}[{item.status:^4}]{_common.RESET} {item.label:<26} {item.detail}"
            )
            if item.hint:
                print(f"         {_common.CYAN}-> {item.hint}{_common.RESET}")

    print(f"\nSummary: {ok_count} ok, {warn_count} warning(s), {fail_count} failure(s)")
    return 1 if fail_count > 0 else 0
