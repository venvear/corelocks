# Changelog

## [1.0.0] - 2026-12-16

First public release.

- **Queue.** `run`, `heavy` and `light` start a command when enough CPU cores of a shared pool and enough memory are
  free. Time limits, `--mem-max`, safe nesting, locks that survive `kill -9`.
- **Adaptive cores** (optional). The queue measures what each command really uses (`corelocks profiles`) and can admit
  jobs by that instead of by what they order. `adaptive = observe` by default, `on` turns it on.
- **Overview.** `status`, `log`, and `board`, a read-only web dashboard with charts, a task timeline and a searchable
  history, in English and Russian.
- **Agents.** `init` writes the usage rules into `AGENTS.md`, `CLAUDE.md`, Cursor and Copilot files; a Claude Code plugin
  adds a skill and a hook.
- **Setup.** `install.sh`, `doctor`, and `service` for the dashboard at login (launchd or a systemd user unit).
- macOS and Linux, Python 3.9 or newer, no dependencies.
