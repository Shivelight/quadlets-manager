# quadlets-manager

An opinionated management toolkit for rootless Podman Quadlets (`systemd --user`), designed to live directly inside your Quadlets repository.

## Features

- Unified `quadlets` CLI for services, logs, dry-runs, diagnostics (`quadlets doctor`), and container auto-updates
- Built-in host provisioning (`quadlets setup`) for pinned tools (`age`, `sops`, `restic`), symlinks, Podman secrets, timers, and bash completion
- SOPS + age secrets workflow supporting committed `secrets/`, symlinks, or submodules
- Database backup and restore engine (`quadlets backup` / `quadlets restore`) powered by `restic` with automated systemd timers
- Self-updating (`quadlets self-update`)

## Requirements

- Linux with `systemd --user`
- Podman 5.0+ (for Quadlets drop-ins)
- Python 3.12+
- `git`
- `age`, `sops`, and `restic` (optional, installable via `./manager/bin/quadlets setup tools`)

### Tested Environment

- **OS**: Ubuntu 26.04 LTS (`aarch64`)
- **Podman**: 5.7.0
- **Python**: 3.14.4

## Quick Start (New Repository)

Initialize a new Quadlets repository interactively:

```bash
mkdir my-quadlets && cd my-quadlets
curl -fsSL https://raw.githubusercontent.com/Shivelight/quadlets-manager/master/init.sh | bash
```

This scaffolds the repository layout, installs `manager/`, and walks through your `secrets/` and local backup setup.

## Reprovisioning an Existing Host

```bash
git clone <your-quadlets-repo> ~/quadlets
cd ~/quadlets
# Restore ~/.config/sops/age/keys.txt (and clone your private secrets repo if using a symlink)
./manager/bin/quadlets setup --tools --start
quadlets doctor
```

## Updating

```bash
quadlets --version
quadlets self-update                  # update manager/ and review with `git diff manager/`
quadlets self-update --commit         # update and auto-commit
quadlets self-update --version v0.2.0 # install a specific release
```

## Alternatives & Comparison

`quadlets-manager` is built for managing a single host directly from a Git repo, with secrets and database backups built in. Consider an alternative if you need something else:

| Tool                                                                                        | When to pick it instead                                                                                                      |
| :------------------------------------------------------------------------------------------ | :--------------------------------------------------------------------------------------------------------------------------- |
| **`podman quadlet` + `systemctl --user`**                                                   | You want zero wrapper scripts and prefer wiring secrets and backups yourself.                                                |
| **[Ansible `containers.podman`](https://github.com/containers/ansible-podman-collections)** | You manage a fleet of servers and already use Ansible for inventory and provisioning.                                        |
| **[Fetchit](https://github.com/containers/fetchit)**                                        | You want hands-off pull-based GitOps sync on remote or edge nodes.                                                           |
| **[Materia](https://github.com/stryan/materia)**                                            | You want a GitOps reconciler (`plan`/`apply`) with templating, multi-host manifests, and automatic cleanup of removed units. |

## AI Use Disclaimer

AI tools were used to assist in this repository. The ideas, design, and implementation decisions are mine.
I focused on keeping the code clean, especially the Python scripts. The shell scripts are likely not idiomatic, ugly, or straight-up bad, since Bash/Shell isn't my strongest area.

All slop is my own, with the exception of these vibecoded files:
- `tests/`

<sup><sub>nobody has time to write tests</sub></sup>

## Development & Releasing

Development and releasing should be done through the [quadlets](https://github.com/Shivelight/quadlets) repo:

```bash
./manager/release.sh patch --dry-run
./manager/release.sh patch
```
