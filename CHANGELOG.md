# Changelog

## [0.1.0] - 2026-12-19

- Initial versioned release of `quadlets`, `setup.sh`, and `backup` script.
- Interactive `init.sh` bootstrap with secrets strategies (committed folder, symlink, or submodule), SOPS + age setup, and local restic backup setup.
- `quadlets self-update` and periodic update checker.
- Public-repo safety checks (`[TRACKED SECRET]` and `[BROKEN SYMLINK]`) in `quadlets secrets audit`.
