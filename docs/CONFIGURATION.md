# Configuration

[← README](../README.md)

## Where things are

The config file is `~/.config/corelocks/config.ini` (override with `CORELOCKS_CONFIG`); `config.example.ini` lists
every key with its default. Any key can also be set as an environment variable `CORELOCKS_<KEY>`, for example
`CORELOCKS_POOL=8`. The state folder is `$CORELOCKS_DIR`, else `$XDG_STATE_HOME/corelocks`, else
`~/.local/state/corelocks`.

## The most used keys

| Key | Default | Meaning |
|---|---|---|
| `pool` | `ncpu - 2` | cores shared by heavy jobs |
| `cores_max` | 6 | one job never takes more |
| `heavy_min_free_pct` | 30 | start a heavy job only while this much memory is free |
| `light_slots` | 4 | parallel light jobs |
| `timeout_heavy` / `timeout_light` | 2h / 40m | time limits |
| `export_jobs` | empty | name of a variable that receives the job's core count (for example `JOBS`) |
| `orphan_pattern` | empty | regex of processes `clean` may stop when their parent is gone |
| `strict` | false | the hook rejects raw heavy commands instead of only reminding |

## Core counts for `corelocks heavy`

A `[cores]` section maps command patterns to core counts for `corelocks heavy`; the first matching pattern wins:

```ini
[cores]
*xcodebuild * = 4
*pytest -n * = 4
```

## Adaptive cores

The number given in `--cores` or in the `[cores]` table is only an order, and an order is often wrong: a command
that asks for 4 cores may use one. With adaptive cores the queue measures what each command really uses and admits
new jobs by that measurement.

- Every finished run is recorded per command (`corelocks profiles` lists them). The estimate for a command is the
  75th percentile of its last runs. While a command has fewer than 3 runs of its own, the queue uses the runs of
  its nearest relatives (the same command with other environment variables, then other uses of the same script), and
  if there are too few of those, the order.
- What counts as "the same command" is its profile key: the script or program, its first arguments and its flags,
  without paths and values. Environment variables are ignored unless you list their names in `adapt_env`.
- A running job counts for the average it used over the last minute, not for what it ordered. During its first 45
  seconds it counts for its estimate, or for more if it already uses more.
- A new job is admitted when the counted cores of the running jobs plus its own estimate fit in
  `pool + overcommit` (default overcommit: 2), and the machine as a whole is not busier than that. This second
  check is `load_gate`.
- A value in `[cores]` ending in `!` is pinned: it is never lowered, and the job is counted for at least that much.
- `corelocks status` shows `accounted/ordered` for a job whose two numbers differ.

The `adaptive` key has three values. `observe` is the default: admission works as before, and the queue only logs
what the adaptive rule would have decided (`adapt_would` events). `on` turns adaptive admission on. `off` restores the plain rule
(a job counts for what it ordered); jobs that are already running or waiting keep the mode they started with.

Settings: `adaptive`, `overcommit`, `adapt_window`, `adapt_warmup`, `adapt_headroom`, `adapt_runs`,
`adapt_min_runs`, `adapt_min_run_s`, `adapt_env`, `load_gate`; see `config.example.ini`. Details are in
[DESIGN.md](DESIGN.md).
