<h1 align="center">corelocks</h1>

<p align="center">
  <b>A queue for CPU cores and memory, for machines shared by several AI coding agents.</b><br>
  Put <code>corelocks run</code> in front of a heavy command, and it starts when there is room for it.
</p>

<p align="center">
  <a href="LICENSE"><img alt="License: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue"></a>
  <img alt="Python 3.9 or newer" src="https://img.shields.io/badge/python-3.9%2B-blue">
  <img alt="Platforms: macOS and Linux" src="https://img.shields.io/badge/platform-macOS%20%7C%20Linux-lightgrey">
  <img alt="Dependencies: none" src="https://img.shields.io/badge/dependencies-none-brightgreen">
</p>

<p align="center">
  <a href="#install">Install</a> ·
  <a href="#let-your-ai-agent-do-it">Install with AI</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="#set-up-your-agents">Agents</a> ·
  <a href="#dashboard">Dashboard</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#faq">FAQ</a>
</p>

<p align="center">
  <img alt="The corelocks dashboard: three running jobs and one waiting for cores" src="docs/dashboard.png" width="860">
</p>

## Why

Three coding agents work in three checkouts on your laptop. Within the same minute each of them decides to run the
full test suite or a build. The machine runs out of cores and starts swapping, every build takes several times longer,
and some hit their time limits and fail for no reason in the code. The agents cannot see each other, so none of them
can choose to wait.

corelocks gives them one place to wait. A heavy command says how many cores it needs, and starts when that many are
free in a shared pool and the machine has enough free memory.

- **Counts cores, not jobs.** A 4-core build and a 1-core script are not the same thing.
- **Watches memory.** Nothing heavy starts while free memory is low.
- **Stays out of the way.** The command runs in your terminal, with its own output and exit code.
- **Survives crashes.** A running job is a held file lock. No daemon, no stale PID files, nothing to repair.
- **Safe to nest.** A queued command may start other queued commands without a deadlock.
- **Shows what happens.** `corelocks status` in the terminal and a read-only web dashboard with history.
- **Learns, if you let it.** It measures what each command really uses and can admit jobs by that.

You do not need it for a single agent on a machine, or when builds already run on a remote or CI system.

## Install

**macOS and Linux only. Windows is not supported** ([details](#platforms)).

### Homebrew

```sh
brew install venvear/tap/corelocks
corelocks doctor
```

### From source

Needs Python 3.9 or newer and the `ps` command.

```sh
git clone https://github.com/venvear/corelocks.git
cd corelocks
./install.sh
corelocks doctor
```

`install.sh` links the command into `~/.local/bin` and creates a starter config. It is safe to run again. Keep the
folder where it is, because the command is a link into it.

### Let your AI agent do it

Copy this and paste it to Claude Code, Codex, Cursor or any agent that can run commands on your machine:

```text
Install and set up corelocks for me: https://github.com/venvear/corelocks
It is a queue that shares CPU cores and memory between heavy commands of several AI agents.

1. It supports only macOS and Linux. On anything else, stop and tell me.
2. Install it. With Homebrew: `brew install venvear/tap/corelocks`. Without Homebrew: ask me
   for a permanent folder, clone the repository there and run `./install.sh`.
3. Run `corelocks doctor` and explain every line that is not "ok". Ask me before you install
   packages or edit my shell profile.
4. Check that it works: `corelocks run --cores 1 -- echo ok`, then `corelocks status`.
5. Ask me which projects should use the queue. In each of them run `corelocks init --dir
   <project>`, which adds a marked block to AGENTS.md and CLAUDE.md. For Cursor run it again
   with `--cursor`, for GitHub Copilot with `--copilot`. Show me the changes and do not
   commit them.
6. Look at how these projects build and run their tests, and suggest core counts for the
   [cores] section of ~/.config/corelocks/config.ini. A number is the average over the whole
   run, not the peak. Comments go on their own lines. Write the file only after I agree.
7. If I use Claude Code, give me these two commands to run myself:
   /plugin marketplace add venvear/corelocks
   /plugin install corelocks@corelocks
8. Ask if I want the dashboard to start at login. If yes: `brew services start corelocks`
   after a Homebrew install, `corelocks service install` after an install from source. Never
   both.

When you finish, list what you installed, which files you changed and how to undo it.
From then on, start your own heavy commands through corelocks.
```

The prompt tells the agent to ask you before it touches your shell profile, your projects or your config.

## Quick start

Wait for 4 free cores, then run a build:

```sh
corelocks run --cores 4 -- make -j4
```

Everything after `--` is your command, exactly as you would type it without corelocks.

A cheap job, such as a linter or a few unit tests, takes a "light place" instead of cores:

```sh
corelocks light -- pytest tests/unit
```

See who runs, who waits and how loaded the machine is:

```sh
corelocks status
```

```text
== Running ==
heavy x4  3m36s  cpu 294%  mem 662 MB  demo/api-server  make -j4 test
heavy x3  3m36s  cpu 196%  mem 286 MB  demo/api-server  pytest -n 3 tests/integration
light  3m36s  cpu 98%  mem 91 MB  demo/webapp  eslint src
== Waiting ==
2m35s  heavy x4  demo/webapp  cargo build --release
== Machine ==
cores in use: 7 of 8 (heavy pool, accounted; 7 ordered);  light places: 1 of 4
free memory: 83%;  load: 10.7 on 18 cpus
```

<sub>The output format is real. The jobs in the demo and in the screenshot are stand-ins that spin the CPU and hold
memory, with invented project names.</sub>

The exit code is the command's own; 124 means the time limit was reached (2 hours for heavy jobs and 40 minutes for
light ones by default), 125 means corelocks itself failed.

## Set up your agents

Agents use the queue when their instructions say so. This adds a short marked block to `AGENTS.md` and `CLAUDE.md`
of a project. For Cursor or GitHub Copilot run it again with `--cursor` or `--copilot`:

```sh
corelocks init --dir path/to/project
```

For **Claude Code** there is also a plugin, with a skill and a hook that notices heavy commands outside the queue and
answers with the line to use instead:

```text
/plugin marketplace add venvear/corelocks
```

```text
/plugin install corelocks@corelocks
```

By default the hook only reminds. With `strict = true` in the config it refuses the raw command.

## Dashboard

```sh
corelocks board
```

Open http://127.0.0.1:3004/. It shows the pool and who holds each core, memory and CPU, who waits and why, a load
chart, and a History tab with summaries per command and per hour. It only reads the queue and never changes it.

To start it at login, if you installed with Homebrew:

```sh
brew services start corelocks
```

If you installed from source (this makes a launchd agent or a systemd user unit):

```sh
corelocks service install
```

## How it works

```mermaid
flowchart LR
    A["corelocks run<br/>--cores 4 -- make"] --> B{"4 cores free,<br/>enough memory?"}
    B -- no --> C["wait"]
    C --> B
    B -- yes --> D["run in your<br/>terminal"]
    D --> E["cores are<br/>free again"]
```

Every running job holds a `flock` on its own small file in the state folder. The lock is the proof that the job is
alive: when a process dies, the system drops the lock and the cores are free again. Decisions are made under one short
mutex, and memory is checked under that same mutex, so two jobs cannot both take the last free gigabytes.

The queue is fair, but not strictly first-in first-out: a small job may go ahead of a big one that does not fit yet,
until the big one has waited `fair_after` seconds (120 by default). After that nobody can overtake it.

The full protocol is in [docs/DESIGN.md](docs/DESIGN.md).

## Commands

| Command | What it does |
|---|---|
| `corelocks run` | run a command with an explicit `--cores N` (also `--timeout`, `--mem-max MB`) |
| `corelocks heavy` | run a command; cores come from the `[cores]` table, else 1 |
| `corelocks light` | run a command in one of the light places |
| `corelocks status` | running and waiting jobs, machine load; `--json`; `--cores` shows the cores really used, from the journal |
| `corelocks profiles` | what the queue has measured per command (see [adaptive cores](docs/CONFIGURATION.md#adaptive-cores)); `--json`, `--rebuild` |
| `corelocks clean` | drop dead entries and stop orphans matching `orphan_pattern` |
| `corelocks log` | recent events |
| `corelocks board` | read-only web dashboard (default `http://127.0.0.1:3004/`); `--port`, `--host`, `--allow-host` |
| `corelocks init` | write the usage rules into `AGENTS.md`, `CLAUDE.md`, Cursor or Copilot files |
| `corelocks hook` | Claude Code PreToolUse hook (`corelocks hook claude-code`) |
| `corelocks doctor` | check Python, `ps`, config, state folder, locks, memory source, `PATH` |
| `corelocks service` | install or remove the dashboard as a login service (`install`, `uninstall`, `--print`) |

Every command accepts `--help`.

## Configuration

It works without a config: the pool is the number of CPUs minus 2. These are the settings people change first, in
`~/.config/corelocks/config.ini`:

```ini
[corelocks]
# cores shared by heavy jobs
pool = 8
# one job never takes more
cores_max = 6
# start a heavy job only while this much memory is free
heavy_min_free_pct = 30
# admit jobs by what they really use, not by what they order
adaptive = on

[cores]
# cores for `corelocks heavy`, the first match wins
*xcodebuild * = 4
*pytest -n * = 4
```

All settings, and how adaptive cores decide, are in [docs/CONFIGURATION.md](docs/CONFIGURATION.md).

## Platforms

| System | Status | Tested |
|---|---|---|
| macOS, Apple silicon | supported | the whole test suite on Python 3.9 and 3.14 |
| Linux | supported | the whole test suite on Debian 13 in Docker, Python 3.9 |
| Windows | **not supported** | it relies on POSIX file locks and signals, and stops with one clear message |
| WSL | not tested | it may work, nobody has tried |

Intel Macs, other Linux distributions and the systemd unit on a live systemd have not been tested. Slim container images
often lack `ps`; on Debian and Ubuntu it is in the `procps` package.

## Security and privacy

- **Nothing leaves your machine.** corelocks makes no network requests.
- **The dashboard has no login.** It listens on `127.0.0.1` and checks the `Host` header. To reach it from another
  machine, put it behind your own proxy or VPN and name the host with `--allow-host`.
- **The journal stores command lines** (up to 200 characters) and the last two folder names, in files only you can
  read. Values that look like secrets (`API_TOKEN=…`, `--password …`, `Bearer …`, `user:pass@host`) are masked, but
  this is best effort, so do not put secrets in arguments. `log_cmd = false` keeps only the program name.

## FAQ

<details>
<summary><b>Why is my job waiting?</b></summary>

Not enough free cores in the pool (or all light places are taken), low free memory, another job that started a moment
ago and whose memory use is not visible yet, an older job that has waited too long to be overtaken, or, with
`adaptive = on`, a busy machine. The dashboard names the reason for every waiting job.
</details>

<details>
<summary><b>Does it limit how much CPU a job uses?</b></summary>

No. Cores are a reservation that other queued jobs respect, not a cgroup limit. Jobs run with a lower priority
(`nice`), `--mem-max` stops a job that grows past a size, and the time limit stops the whole process tree. A program
started outside corelocks is not held back.
</details>

<details>
<summary><b>What happens after <code>kill -9</code>?</b></summary>

If only the wrapper is killed, the command keeps its cores until it ends. If everything is killed, the locks disappear
with the processes and the cores are free. Nothing needs repair.
</details>

<details>
<summary><b>How many cores should I ask for?</b></summary>

The average over the whole run, not the peak. `make -j8` that mostly waits for the linker is 3 or 4.
`corelocks status --cores` shows what past runs really used.
</details>

<details>
<summary><b>My agent ignores the queue.</b></summary>

Check that `corelocks init` was run in that project, and for Claude Code install the plugin. With `strict = true` its
hook refuses heavy commands that bypass the queue.
</details>

<details>
<summary><b>How do I uninstall it?</b></summary>

Installed with Homebrew:

```sh
brew services stop corelocks
brew uninstall corelocks
```

Installed from source (then delete the cloned folder):

```sh
corelocks service uninstall
rm ~/.local/bin/corelocks
```

The journal is in `~/.local/state/corelocks` and the settings in `~/.config/corelocks`; delete these folders if you do not
need them. Remove the marked block from your `AGENTS.md` and `CLAUDE.md`, and the plugin if you installed it.
</details>

## Alternatives

| Tool | How it differs |
|---|---|
| [agentlanes](https://github.com/stazlabs/agentlanes) | also made for agents and does more (file claims, worktrees); its slots count jobs, not cores |
| [pueue](https://github.com/Nukesor/pueue) | a daemon that runs jobs in the background, not in your terminal |
| task-spooler | `-N` slots; output goes to files; does not look at memory |
| GNU parallel `sem` | a plain counter: no weights, journal or dashboard |

The dashboard layout follows the agentlanes board (Apache-2.0); the code is our own. The idea of a held lock as proof
of life comes from [nq](https://github.com/leahneukirchen/nq).

## Contributing

Bug reports and small pull requests are welcome, see [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[Apache-2.0](LICENSE)
