# Changelog

## [Unreleased]

## [0.4.1] - 2026-12-24

- Create `.env` during `quadlets init` instead of `.env.example`.
- Warn on broken `secrets` symlink in `quadlets init` and offer to create the target directory before running SOPS/age setup.
- Offer to run host setup (`quadlets setup all`) at the end of `quadlets init` and print hands-on next steps.
- Skip Podman secret sync with a warning during `quadlets setup all` when `SECRET_CONFIGURED=0` instead of aborting setup.

## [0.4.0] - 2026-12-22

- Scope `quadlets status` to `quadlets.target` services and timers with color-coded states. Pass `-a/--all` to show unmanaged services.
- Add service filtering and `--errors` mode to `quadlets dryrun`.
- Add `quadlets secrets diff [file]` and `quadlets secrets edit [file]`.
- Add `quadlets shell <service>` and `quadlets exec <service> <cmd...>` container shortcuts.
- Extend `quadlets doctor` to check backup freshness/status, Quadlet syntax (`quadlet -dryrun`), and `secrets audit` hygiene.
- Standardize local backup repository configs on `backups/repo/<name>.env.local` (removing `**/local.env` from `.gitignore`).
- `quadlets setup` now print help, provisioning use `quadlets setup all` and `quadlets setup teardown` to cleanly reverse host wiring while preserving data.

## [0.3.0] - 2026-12-21

- Remove `manager/setup.sh` and migrate provisioning, tool installation, symlinking, bash completion, and repo initialization into `quadlets setup` and `quadlets init`.
- Shrink `manager/init.sh` to a version-pinned bootstrap downloader that unpacks `manager/` and hands off to `./manager/bin/quadlets init`.
- Add `quadlets doctor` diagnostics for prerequisites, pinned tool versions, symlinks, systemd units, repo layout, secrets, and backup timers.

## [0.2.0] - 2026-12-21

- Link `units/` to `~/.config/containers/systemd/quadlets` so unmanaged Quadlets can coexist in `~/.config/containers/systemd/`.
- Install `age` and `age-keygen` (`v1.4.0`) from official GitHub releases.
- Make `--install-tools` / `--install-*` idempotent by skipping binaries already at the pinned version (pass `--force` to reinstall).

## [0.1.0] - 2026-12-19

- Initial versioned release of `quadlets`, `setup.sh`, and `backup` script.
- Interactive `init.sh` bootstrap with secrets strategies (committed folder, symlink, or submodule), SOPS + age setup, and local restic backup setup.
- `quadlets self-update` and periodic update checker.
- Public-repo safety checks (`[TRACKED SECRET]` and `[BROKEN SYMLINK]`) in `quadlets secrets audit`.
