"""SOPS + age secrets management and Podman secrets vault syncing."""

from __future__ import annotations

import argparse
import dataclasses
import difflib
import hashlib
import os
import re
import shlex
import shutil
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

import _common

EXPOSED_SECRET_RE = re.compile(r"secret|token|key|pass|cert|\.pem|\.env", re.IGNORECASE)
EXPOSED_EXCLUDE_RE = re.compile(r"^secrets/|\.example$")


@dataclasses.dataclass(frozen=True)
class AuditFinding:
    """Single secret file or git hygiene finding from `audit_secrets()`."""

    kind: str
    path: str
    detail: str = ""


def tracked_secret_files() -> list[Path]:
    if not _common.SECRETS_DIR.is_dir():
        return []
    resolved = _common.SECRETS_DIR.resolve()
    files: list[Path] = []
    for path in sorted(resolved.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(resolved)
        if ".git" in rel.parts or path.name == ".sops.yaml":
            continue
        files.append(_common.SECRETS_DIR / rel)
    return files


def is_separate_secrets_repo() -> bool:
    if not _common.SECRETS_DIR.is_dir() or not shutil.which("git"):
        return False
    res = _common.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=_common.SECRETS_DIR.resolve(),
        capture=True,
        check=False,
    )
    if res.returncode != 0:
        return False
    sec_top = Path(
        (res.stdout or b"").decode("utf-8", errors="replace").strip()
    ).resolve()
    return sec_top != _common.REPO_DIR.resolve()


def sops_encrypt_to(sops_bin: str, src: Path, dst: Path) -> tuple[bool, str]:
    res = _common.run(
        [sops_bin, "--config", str(_common.SOPS_CONFIG), "-e", str(src)],
        cwd=_common.REPO_DIR,
        capture=True,
        check=False,
    )
    if res.returncode != 0:
        err = (res.stderr or b"").decode("utf-8", errors="replace").strip()
        first = err.splitlines()[0] if err else "unknown error"
        cleaned = re.sub(r"^Error (?:unmarshalling|encrypting)[^:]*:\s*", "", first)
        return False, cleaned
    dst.write_bytes(res.stdout or b"")
    return True, ""


def sops_decrypt_bytes(sops_bin: str, enc_file: Path) -> bytes | None:
    cmd = [sops_bin]
    if _common.SOPS_CONFIG.is_file():
        cmd.extend(["--config", str(_common.SOPS_CONFIG)])
    cmd.extend(["-d", str(enc_file)])
    res = _common.run(cmd, cwd=_common.REPO_DIR, capture=True, check=False)
    if res.returncode != 0:
        return None
    return res.stdout or b""


def resolve_repo_relative(file_arg: str) -> Path:
    raw = Path(file_arg)
    repo_resolved = _common.REPO_DIR.resolve()
    candidates = (
        [raw.resolve()]
        if raw.is_absolute()
        else [(repo_resolved / raw).resolve(), (Path.cwd() / raw).resolve()]
    )
    for candidate in candidates:
        if candidate.is_file() and candidate.is_relative_to(repo_resolved):
            return candidate.relative_to(repo_resolved)
    raise _common.CLIError(
        f"File '{file_arg}' does not exist inside {_common.REPO_DIR}."
    )


def gitignore_section_patterns(
    section_prefix: str, *, until_eof: bool = False
) -> list[str]:
    """Return patterns under a `# <section_prefix>...` header in .gitignore."""
    if not _common.GITIGNORE_FILE.is_file():
        return []
    patterns: list[str] = []
    in_section = False
    prefix_lower = f"# {section_prefix.lower()}"
    for raw_line in _common.GITIGNORE_FILE.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if line.startswith("#"):
            if in_section:
                if not until_eof:
                    break
            elif line.lower().startswith(prefix_lower):
                in_section = True
            continue
        if in_section and line:
            patterns.append(line)
    return patterns


def git_ignored_by_patterns(patterns: Sequence[str]) -> set[str]:
    """List untracked files matched ONLY by the given .gitignore patterns."""
    if not patterns or not _common.is_git_repo():
        return set()
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as tf:
        tf.write("\n".join(patterns) + "\n")
        pat_path = Path(tf.name)
    try:
        res = _common.run(
            ["git", "ls-files", "--others", "--ignored", f"--exclude-from={pat_path}"],
            cwd=_common.REPO_DIR,
            capture=True,
        )
    finally:
        pat_path.unlink(missing_ok=True)
    return {
        line
        for line in (res.stdout or b"").decode("utf-8", errors="replace").splitlines()
        if line
    }


def discover_secret_section_files() -> list[str]:
    """List untracked files matched by `# Secrets` in .gitignore, excluding `# Local` overrides."""
    secret_files = git_ignored_by_patterns(
        gitignore_section_patterns("secrets", until_eof=True)
    )
    local_files = git_ignored_by_patterns(gitignore_section_patterns("local"))
    return sorted(secret_files - local_files)


def append_to_gitignore_secrets(rel: Path) -> None:
    entry = f"/{rel}"
    existing = (
        _common.GITIGNORE_FILE.read_text(encoding="utf-8")
        if _common.GITIGNORE_FILE.is_file()
        else ""
    )
    has_section = any(
        line.strip().lower().startswith("# secrets") for line in existing.splitlines()
    )
    if has_section:
        prefix = "" if not existing or existing.endswith("\n") else "\n"
        addition = f"{prefix}{entry}\n"
    else:
        prefix = "\n" if existing and not existing.endswith("\n\n") else ""
        if existing and not existing.endswith("\n"):
            prefix = "\n\n"
        addition = f"{prefix}# Secrets (keep last)\n{entry}\n"
    with _common.GITIGNORE_FILE.open("a", encoding="utf-8") as fh:
        fh.write(addition)


def sync_env_to_podman(*, list_secrets: bool = True) -> None:
    if not _common.ENV_FILE.is_file():
        raise _common.CLIError(
            ".env file not found. Run 'quadlets setup all' to create it, "
            "or 'quadlets secrets decrypt' to restore it from secrets/."
        )

    lines = _common.ENV_FILE.read_text(encoding="utf-8").splitlines()
    sentinel_val: str | None = None
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("SECRET_CONFIGURED="):
            sentinel_val = stripped.split("=", 1)[1].strip()
    if sentinel_val == "0":
        raise _common.CLIError(
            ".env is not configured (SECRET_CONFIGURED=0).\n"
            f"       Edit {_common.ENV_FILE}, set real credentials, then set SECRET_CONFIGURED=1\n"
            "       (or delete that line) and re-run. Nothing has been synced."
        )

    print("==> Syncing secrets from .env into Podman secrets vault...")
    for raw_line in lines:
        if (
            not raw_line.strip()
            or raw_line.lstrip().startswith("#")
            or "=" not in raw_line
        ):
            continue
        key, val = raw_line.split("=", 1)
        key = key.strip()
        if not key or key == "SECRET_CONFIGURED":
            continue
        _common.run(
            ["podman", "secret", "create", "--replace", key, "-"],
            input_bytes=val.encode("utf-8"),
            capture=True,
        )

    if list_secrets:
        print("Secrets synced. Current Podman secrets:")
        _common.run(["podman", "secret", "ls"])
    else:
        print("Podman secrets synced successfully.")


def restore_missing_secrets() -> None:
    """Restore missing plaintext files from secrets/ during host setup."""
    sops_bin = _common.find_binary("sops")
    keys_file = _common.age_keys_file()
    if not (sops_bin and keys_file.is_file()):
        print(
            f"WARN: secrets/ found, but sops or {keys_file} is missing.",
        )
        if not sops_bin:
            print("      Install tools automatically: quadlets setup tools")
        print("      Then restore secrets:        quadlets secrets decrypt")
        return

    print("==> Restoring missing secrets from secrets/ (SOPS + age)...")
    for enc_file in tracked_secret_files():
        rel = enc_file.relative_to(_common.SECRETS_DIR)
        dest = _common.REPO_DIR / rel
        if dest.exists():
            print(f"  Exists, not overwriting: {rel}")
            continue
        decrypted = sops_decrypt_bytes(str(sops_bin), enc_file)
        if decrypted is None:
            print(f"  {_common.YELLOW}[SKIP]{_common.RESET} {rel} (cannot decrypt)")
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(decrypted)
        print(f"  Restored: {rel}")


def cmd_secrets_sync(_args: argparse.Namespace) -> int:
    sync_env_to_podman(list_secrets=True)
    return 0


def cmd_secrets_encrypt(args: argparse.Namespace) -> int:
    if not _common.SOPS_CONFIG.is_file():
        raise _common.CLIError(
            "secrets/.sops.yaml not found. Configure age public key first."
        )
    sops_bin = _common.find_sops()

    print("==> Encrypting plaintext secrets into secrets/...")
    encrypted_any = False
    for dest in tracked_secret_files():
        rel = dest.relative_to(_common.SECRETS_DIR)
        plain_path = _common.REPO_DIR / rel
        if not plain_path.is_file():
            print(
                f"  {_common.YELLOW}[SKIP]{_common.RESET} {rel} (plaintext missing, run: quadlets secrets decrypt)"
            )
            continue

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp_enc = Path(tmp_str) / plain_path.name
            ok, err = sops_encrypt_to(sops_bin, plain_path, tmp_enc)
            if not ok:
                print(
                    f"  {_common.RED}[UNENCRYPTABLE]{_common.RESET} {rel} (sops failed to parse, nothing written)"
                )
                print(f"      {err}")
                print(f"      {_common.CYAN}Fix the error then re-run{_common.RESET}")
                continue

            norm_plain = sops_decrypt_bytes(sops_bin, tmp_enc)
            norm_enc = sops_decrypt_bytes(sops_bin, dest)
            if (
                norm_plain is not None
                and norm_enc is not None
                and norm_plain == norm_enc
            ):
                print(f"  [UP TO DATE] {rel}")
                continue

            if dest.stat().st_mtime > plain_path.stat().st_mtime and not args.force:
                print(f"  {_common.RED}[CONFLICT]{_common.RESET} {rel}")
                print(
                    "      The encrypted copy differs from your plaintext file and is newer"
                )
                print("      (git pull/checkout, or an earlier encrypt touched it).")
                print(
                    "        keep encrypted:  quadlets secrets decrypt --force   (discards your plaintext edit)"
                )
                print(
                    "        keep plaintext:  quadlets secrets encrypt --force   (discards encrypted change)"
                )
                print(
                    f"        inspect first:   quadlets secrets audit && diff <(sops -d secrets/{rel}) {rel}"
                )
                continue

            shutil.copyfile(tmp_enc, dest)
            encrypted_any = True
            print(f"  {_common.GREEN}[ENCRYPTED]{_common.RESET} {rel} -> secrets/{rel}")
    if encrypted_any and is_separate_secrets_repo():
        print(
            f"Note: secrets/ points to a separate git repo ({_common.SECRETS_DIR.resolve()}). Remember to commit and push changes there."
        )
    print("Done.")
    return 0


def cmd_secrets_decrypt(args: argparse.Namespace) -> int:
    if not _common.SECRETS_DIR.is_dir():
        raise _common.CLIError("secrets/ directory not found.")
    sops_bin = _common.find_sops()

    print("==> Decrypting encrypted copies from secrets/...")
    for enc_file in tracked_secret_files():
        rel = enc_file.relative_to(_common.SECRETS_DIR)
        plain_path = _common.REPO_DIR / rel
        decrypted = sops_decrypt_bytes(sops_bin, enc_file)
        if decrypted is None:
            print(f"  {_common.YELLOW}[SKIP]{_common.RESET} {rel} (cannot decrypt)")
            continue

        plain_path.parent.mkdir(parents=True, exist_ok=True)
        if not plain_path.exists():
            plain_path.write_bytes(decrypted)
            print(f"  {_common.GREEN}[RESTORED]{_common.RESET}   {rel}")
        elif plain_path.read_bytes() == decrypted:
            print(f"  [UNCHANGED]  {rel}")
        elif args.force:
            plain_path.write_bytes(decrypted)
            print(f"  {_common.YELLOW}[OVERWRITTEN]{_common.RESET} {rel} (--force)")
        else:
            with tempfile.TemporaryDirectory() as tmp_str:
                tmp_enc = Path(tmp_str) / plain_path.name
                ok, _ = sops_encrypt_to(sops_bin, plain_path, tmp_enc)
                norm_plain = sops_decrypt_bytes(sops_bin, tmp_enc) if ok else None
            if norm_plain is not None and norm_plain == decrypted:
                print(f"  [UNCHANGED]  {rel} (content identical; reformatted by sops)")
            else:
                print(
                    f"  {_common.RED}[LOCAL EDITS]{_common.RESET} {rel} (not overwritten)"
                )
                print("              keep edits: quadlets secrets encrypt")
                print("              discard:    quadlets secrets decrypt --force")

    cmd_secrets_sync(args)
    print("All secrets decrypted and synced to Podman vault.")
    return 0


def cmd_secrets_add(args: argparse.Namespace) -> int:
    if not _common.SOPS_CONFIG.is_file():
        raise _common.CLIError(
            "secrets/.sops.yaml not found. Configure age public key first."
        )
    sops_bin = _common.find_sops()

    rel = resolve_repo_relative(args.file)
    plain_path = _common.REPO_DIR / rel
    dest = _common.SECRETS_DIR / rel

    with tempfile.TemporaryDirectory() as tmp_str:
        tmp_enc = Path(tmp_str) / plain_path.name
        ok, err = sops_encrypt_to(sops_bin, plain_path, tmp_enc)
        if not ok:
            raise _common.CLIError(
                f"sops failed to parse {rel}, nothing written.\n       {err}\n       Fix the error then re-run"
            )

        state = "new"
        if dest.is_file():
            norm_plain = sops_decrypt_bytes(sops_bin, tmp_enc)
            norm_enc = sops_decrypt_bytes(sops_bin, dest)
            if (
                norm_plain is not None
                and norm_enc is not None
                and norm_plain == norm_enc
            ):
                state = "same"
            elif dest.stat().st_mtime > plain_path.stat().st_mtime and not args.force:
                state = "conflict"
            else:
                state = "update"

        if state == "same":
            print(f"  [UP TO DATE] {rel}")
            return 0
        if state == "conflict":
            print(f"  {_common.RED}[CONFLICT]{_common.RESET} {rel}")
            print(
                "      The encrypted copy differs from your plaintext file and is newer"
            )
            print("      (git pull/checkout, or an earlier encrypt touched it).")
            print(
                "        keep encrypted:  quadlets secrets decrypt --force   (discards your plaintext edit)"
            )
            print(
                f"        keep plaintext:  quadlets secrets add {rel} --force   (discards encrypted change)"
            )
            print(
                f"        inspect first:   quadlets secrets audit && diff <(sops -d secrets/{rel}) {rel}"
            )
            return 1

        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(tmp_enc, dest)

    tag = "[ADDED]  " if state == "new" else "[UPDATED]"
    print(f"  {_common.GREEN}{tag}{_common.RESET} {rel} -> secrets/{rel}")

    if _common.is_git_repo():
        if (
            _common.run(
                ["git", "ls-files", "--error-unmatch", str(rel)],
                cwd=_common.REPO_DIR,
                capture=True,
                check=False,
            ).returncode
            == 0
        ):
            print(
                f"WARN: {rel} is already TRACKED by git, .gitignore cannot protect it."
            )
            print(f"      Run: git rm --cached {rel}")
        elif (
            _common.run(
                ["git", "check-ignore", "-q", str(rel)],
                cwd=_common.REPO_DIR,
                capture=True,
                check=False,
            ).returncode
            != 0
        ):
            append_to_gitignore_secrets(rel)
            print(f"Added to .gitignore (# Secrets): /{rel}")
    if is_separate_secrets_repo():
        print(
            f"Note: secrets/ points to a separate git repo ({_common.SECRETS_DIR.resolve()}). Remember to commit and push changes there."
        )
    return 0


def audit_secrets(sops_bin: str) -> list[AuditFinding]:
    """Inspect secret files and git tracking hygiene without printing."""
    findings: list[AuditFinding] = []

    if _common.SECRETS_DIR.is_symlink() and not _common.SECRETS_DIR.is_dir():
        findings.append(
            AuditFinding("BROKEN SYMLINK", "secrets", os.readlink(_common.SECRETS_DIR))
        )

    section_files = set(discover_secret_section_files())
    tracked_files = {
        str(p.relative_to(_common.SECRETS_DIR)) for p in tracked_secret_files()
    }
    all_secrets = sorted(section_files | tracked_files)

    for rel_str in all_secrets:
        plain_path = _common.REPO_DIR / rel_str
        enc_path = _common.SECRETS_DIR / rel_str
        if not plain_path.is_file():
            findings.append(AuditFinding("MISSING PLAINTEXT", rel_str))
            continue
        if not enc_path.is_file():
            findings.append(AuditFinding("NOT BACKED UP", rel_str))
            continue

        enc_plain = sops_decrypt_bytes(sops_bin, enc_path)
        if enc_plain is None:
            findings.append(AuditFinding("UNDECRYPTABLE", rel_str))
            continue

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp_enc = Path(tmp_str) / plain_path.name
            ok, err = sops_encrypt_to(sops_bin, plain_path, tmp_enc)
            if not ok:
                findings.append(AuditFinding("UNENCRYPTABLE", rel_str, err))
                continue
            norm_plain = sops_decrypt_bytes(sops_bin, tmp_enc)

        if norm_plain is not None and norm_plain == enc_plain:
            findings.append(AuditFinding("BACKED UP", rel_str))
        elif plain_path.stat().st_mtime > enc_path.stat().st_mtime:
            findings.append(AuditFinding("LOCAL EDITS", rel_str))
        else:
            findings.append(AuditFinding("DRIFTED", rel_str))

    if _common.is_git_repo():
        git_tracked_res = _common.run(
            ["git", "ls-files"], cwd=_common.REPO_DIR, capture=True
        )
        git_tracked = {
            line
            for line in (git_tracked_res.stdout or b"")
            .decode("utf-8", errors="replace")
            .splitlines()
            if line
        }
        for lfile in sorted(set(all_secrets) & git_tracked):
            findings.append(AuditFinding("TRACKED SECRET", lfile))

        untracked = _common.run(
            ["git", "ls-files", "--others", "--exclude-standard"],
            cwd=_common.REPO_DIR,
            capture=True,
        )
        for line in (
            (untracked.stdout or b"").decode("utf-8", errors="replace").splitlines()
        ):
            if (
                line
                and EXPOSED_SECRET_RE.search(line)
                and not EXPOSED_EXCLUDE_RE.search(line)
            ):
                findings.append(AuditFinding("EXPOSED", line))

    return findings


def cmd_secrets_audit(_args: argparse.Namespace) -> int:
    sops_bin = _common.find_sops()
    print("==> Auditing Secret Files...")

    findings = audit_secrets(sops_bin)
    file_kinds = {
        "BROKEN SYMLINK",
        "MISSING PLAINTEXT",
        "NOT BACKED UP",
        "UNDECRYPTABLE",
        "UNENCRYPTABLE",
        "BACKED UP",
        "LOCAL EDITS",
        "DRIFTED",
    }
    file_findings = [f for f in findings if f.kind in file_kinds]
    if not file_findings:
        print("  (no secret files found under `# Secrets` in .gitignore or secrets/)")

    for f in file_findings:
        if f.kind == "BROKEN SYMLINK":
            print(
                f"  {_common.RED}[BROKEN SYMLINK]{_common.RESET} secrets -> {f.detail}  "
                f"{_common.CYAN}(target missing; clone/restore secrets repo or update symlink){_common.RESET}"
            )
        elif f.kind == "MISSING PLAINTEXT":
            print(
                f"  {_common.YELLOW}[MISSING PLAINTEXT]{_common.RESET} {f.path}  "
                f"{_common.CYAN}(run: quadlets secrets decrypt){_common.RESET}"
            )
        elif f.kind == "NOT BACKED UP":
            print(
                f"  {_common.YELLOW}[NOT BACKED UP]{_common.RESET} {f.path}  "
                f"{_common.CYAN}(run: quadlets secrets add {f.path}){_common.RESET}"
            )
        elif f.kind == "UNDECRYPTABLE":
            print(
                f"  {_common.YELLOW}[UNDECRYPTABLE]{_common.RESET} {f.path}  "
                f"{_common.CYAN}(age key missing?){_common.RESET}"
            )
        elif f.kind == "UNENCRYPTABLE":
            print(f"  {_common.RED}[UNENCRYPTABLE]{_common.RESET} {f.path}")
            print(f"      {f.detail}")
            print(
                f"      {_common.CYAN}Fix the error then run: quadlets secrets encrypt{_common.RESET}"
            )
        elif f.kind == "BACKED UP":
            print(f"  {_common.GREEN}[BACKED UP]{_common.RESET}   {f.path}")
        elif f.kind == "LOCAL EDITS":
            print(
                f"  {_common.RED}[LOCAL EDITS]{_common.RESET} {f.path}  "
                f"{_common.CYAN}(plaintext newer, run: quadlets secrets encrypt){_common.RESET}"
            )
        elif f.kind == "DRIFTED":
            print(
                f"  {_common.YELLOW}[DRIFTED]{_common.RESET}     {f.path}  "
                f"{_common.CYAN}(encrypted newer, run: quadlets secrets decrypt){_common.RESET}"
            )

    leaked = [f for f in findings if f.kind == "TRACKED SECRET"]
    if leaked:
        print("\nPlaintext secrets TRACKED by git (unsafe in public repos!):")
        for f in leaked:
            print(
                f"  {_common.RED}[TRACKED SECRET]{_common.RESET} {f.path}  <-- Run: git rm --cached {f.path}"
            )

    exposed = [f for f in findings if f.kind == "EXPOSED"]
    if exposed:
        print("\nUntracked potential secrets (NOT in .gitignore!):")
        for f in exposed:
            print(
                f"  {_common.RED}[EXPOSED]{_common.RESET}     {f.path}  <-- Add to .gitignore before committing!"
            )
    return 0


def cmd_secrets_diff(args: argparse.Namespace) -> int:
    if not _common.SECRETS_DIR.is_dir():
        raise _common.CLIError("secrets/ directory not found.")
    sops_bin = _common.find_sops()

    if args.file:
        rel = resolve_repo_relative(args.file)
        targets = [rel]
    else:
        targets = [p.relative_to(_common.SECRETS_DIR) for p in tracked_secret_files()]

    if not targets:
        print("No tracked secret files found in secrets/.")
        return 0

    use_color = sys.stdout.isatty()
    any_diff = False
    for rel in targets:
        plain_path = _common.REPO_DIR / rel
        enc_path = _common.SECRETS_DIR / rel
        if not enc_path.is_file():
            print(f"  {_common.YELLOW}[NOT BACKED UP]{_common.RESET} {rel}")
            any_diff = True
            continue
        if not plain_path.is_file():
            print(f"  {_common.YELLOW}[MISSING PLAINTEXT]{_common.RESET} {rel}")
            any_diff = True
            continue

        enc_plain = sops_decrypt_bytes(sops_bin, enc_path)
        if enc_plain is None:
            print(f"  {_common.YELLOW}[UNDECRYPTABLE]{_common.RESET} {rel}")
            any_diff = True
            continue

        plain_bytes = plain_path.read_bytes()
        if plain_bytes == enc_plain:
            continue

        # Normalize plaintext through sops if possible so formatting-only diffs don't show noise
        compare_plain = plain_bytes
        if _common.SOPS_CONFIG.is_file():
            with tempfile.TemporaryDirectory() as tmp_str:
                tmp_enc = Path(tmp_str) / plain_path.name
                ok, _ = sops_encrypt_to(sops_bin, plain_path, tmp_enc)
                if ok:
                    norm_plain = sops_decrypt_bytes(sops_bin, tmp_enc)
                    if norm_plain == enc_plain:
                        continue
                    if norm_plain is not None:
                        compare_plain = norm_plain

        any_diff = True
        enc_lines = enc_plain.decode("utf-8", errors="replace").splitlines(
            keepends=True
        )
        plain_lines = compare_plain.decode("utf-8", errors="replace").splitlines(
            keepends=True
        )
        diff = difflib.unified_diff(
            enc_lines,
            plain_lines,
            fromfile=f"secrets/{rel} (decrypted)",
            tofile=f"{rel} (plaintext)",
        )
        for line in diff:
            out = line.rstrip("\n")
            if use_color:
                if out.startswith(("+++", "---")):
                    print(f"{_common.CYAN}{out}{_common.RESET}")
                elif out.startswith("+"):
                    print(f"{_common.GREEN}{out}{_common.RESET}")
                elif out.startswith("-"):
                    print(f"{_common.RED}{out}{_common.RESET}")
                elif out.startswith("@@"):
                    print(f"{_common.YELLOW}{out}{_common.RESET}")
                else:
                    print(out)
            else:
                print(out)

    if not any_diff:
        print("All secrets match.")
    return 0


def cmd_secrets_edit(args: argparse.Namespace) -> int:
    target_arg = args.file or ".env"
    rel = resolve_repo_relative(target_arg)
    plain_path = _common.REPO_DIR / rel

    editor_str = os.environ.get("VISUAL") or os.environ.get("EDITOR")
    if editor_str:
        editor_cmd = shlex.split(editor_str)
    else:
        for fallback in ("nano", "vi"):
            if shutil.which(fallback):
                editor_cmd = [fallback]
                break
        else:
            raise _common.CLIError("No editor found. Set $EDITOR or $VISUAL.")

    before_hash = hashlib.sha256(plain_path.read_bytes()).hexdigest()
    _common.run([*editor_cmd, str(plain_path)])
    after_hash = hashlib.sha256(plain_path.read_bytes()).hexdigest()

    if before_hash == after_hash:
        print("No changes made.")
        return 0

    if rel == Path(".env"):
        sync_env_to_podman(list_secrets=False)

    if _common.SOPS_CONFIG.is_file():
        add_args = argparse.Namespace(file=str(rel), force=False)
        return cmd_secrets_add(add_args)
    return 0
