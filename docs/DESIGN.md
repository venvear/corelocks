# corelocks design: state folder, locks, records, events

This file is the protocol; the code follows it.

## State folder

Resolved in this order: `$CORELOCKS_DIR`, legacy `$LOCKS_DIR`, `$XDG_STATE_HOME/corelocks`,
`~/.local/state/corelocks`. The queue is per machine, so there is no search up the directory tree.
Created with mode 700; files are created with mode 600 (the CLI sets `umask 077`).

```
.pool.lock        short mutex around every placement decision (flock)
.last-start       epoch seconds (float) of the last placement, for the memory start gap
.log.lock         mutex for journal rotation
now/<kind>-<pid>-<ms>  one record per running job; the file itself is the job's lock (see below)
wait/<pid>        one record per waiting job; locked by the waiting wrapper
events.jsonl      journal (+ events.jsonl.1, .2 after rotation)
```

`kind` is `heavy` or `light`; the job id is the wrapper's pid. A record's name also carries the placement time in
milliseconds, so a pid reused while an orphaned command still holds an old record cannot collide with it. Bash reads
only the contents, so the name does not matter to it. wait/ entries stay named by pid (bash `status.sh` reads that).

## Locks

All locks are `flock(2)` locks (`fcntl.flock`). Two rules make them safe:

1. **Re-check the inode after locking.** macOS `lockf(1)` unlinks its lock file when it exits (unless `-k`), and a
   lock on an unlinked inode excludes nobody. `flock_open` opens by path, locks without blocking, then compares
   `fstat(fd).st_ino` with `stat(path).st_ino` and starts over on a mismatch.
2. **Liveness is the lock, not a pid.** The wrapper creates `now/<kind>-<id>`, takes an exclusive lock on it and starts
   the command with that descriptor inherited (`pass_fds`). The kernel drops a flock only when the last descriptor of
   that open file description is closed, so the entry stays alive while the command (or anything it forked and left
   holding the descriptor) lives, even after `kill -9` of the wrapper; it disappears the moment the last holder
   dies. A reader asks "alive?" by trying a non-blocking shared lock: refused = alive. A pid in a record is
   information only (reused pids cannot keep a record alive).
3. **Entries are removed.** The wrapper deletes its record before closing the descriptor, so a background process that
   inherited the descriptor cannot keep the cores after the job ended. `take` (under `.pool.lock`) deletes entries of
   ours that nobody holds. `clean` skips hidden files (they belong to live bash jobs) and deletes an entry only after
   it has locked it itself, while holding `.pool.lock`; wait entries are also created under `.pool.lock`, so neither
   meets a half-made entry.
4. **Wrapper gone, command alive.** After starting the command the wrapper writes `<command pid>:<start time>` into
   field 4 (`jobs`; bash only prints it). If the wrapper dies (kill -9) the entry stays alive while that process lives
   with that start time; a daemon that merely kept the descriptor does not hold cores, and a reused pid is told apart
   by its start time. `status` then measures the command, not the dead wrapper.

## Placement (`take`, under `.pool.lock`)

1. heavy: `sum(cores of live now/heavy-*) + want <= pool`; light: live `now/light-*` count `< light_slots`.
2. Fairness: a live waiter of the same kind that queued earlier and has waited `>= fair_after` seconds blocks newer
   ones (light and heavy have separate queues; light with `fair_after = 0` is strict FIFO).
3. Memory, checked here and not before: free% `>= min_free`, and if the previous placement was less than
   `start_gap` seconds ago, free% must be `>= min_free + 10` (a job that was just placed has not allocated yet).
4. Create and lock `now/<kind>-<id>`, write the record, write `.last-start`.

`want` is clamped to `min(cores_max, pool)` by the CLI, so a request can never exceed what exists.

## Records (tab separated; the first seven fields are the bash-era layout)

`now/<kind>-<id>`: `pid  start_epoch  dir  jobs  mark  cmd  cores`
- `pid` the wrapper, `jobs` always `-`, `mark` = `L` for "liveness is the lock", `cores` a number (heavy) or `-`.
- A record whose mark is not `L` (written by the bash scripts, field 5 is a pid there) is alive while its pid is
  alive, and counts as 2 cores when it has no core number. That keeps the old and the new tools consistent during
  the switch-over.

`wait/<pid>`: `since_epoch(float)  cwd  cmd  cores|-  L`. A wait entry without `L` is bash-era (pid liveness).
Bash `slots.sh` ignores entries with the extra field when it checks fairness (it reads field 4 as `cores\tL`); new
tools see old waiters.

## Adaptive cores (`adaptive = on | observe | off`)

The order (`CORES`, `JOBS`) is a recommendation; the queue accounts a job by what it really uses.

- **Records.** `now/heavy-*` gets field 8 = ordered and (observe only) field 9 = accounted; field 7 = accounted in
  `on`, = ordered in `observe`/`off`. In `on`/`observe` fields 7-9 are exactly two digits (`04`), so the wrapper
  rewrites them with one `pwrite` of the same length and no truncate. Old 7-field records read as before (ordered =
  field 7). The bash readers (`slots.sh`, `status-legacy.sh`) read field 7 as a number with `10#` (a padded `08` is not valid octal) and ignore field 8.
- **Profile.** `profiles.json` `{key: {runs: [...], updated}}`, key = `adapt.cmd_key` (script from `tools/` on,
  env assignments whose NAME is listed in `adapt_env` (default none; simple `[\w.-]+` values; a name the journal would
  mask is never used), up to two positional non-path args, sorted `--flags`). The runner computes the key once from the
  whole masked command, before the 200-character cut, and writes it as `key` in every event of the run (`queued`,
  `start`, `end`, ...); the board, History, the hourly rollups and `profiles --rebuild` use it, and parse the logged
  text only for old events without it. The live rows of the board take the key of their `queued`/`start` event (the
  `now/` and `wait/` entries keep their old format and cannot carry it). Each run with rc 0 and `run_s >= adapt_min_run_s` and a live accounting adds
  `max(use_avg, cpu_used)`, `use_avg` being the mean of its live samples (runs logged before `use_avg` existed give `acc_avg`
  instead, which is about one core higher because it contains the headroom and the rounding; runs without `acc_avg`, e.g. from before the feature, are never used; until a key has
  `adapt_min_runs` accounted runs its source is `order`) and the last `adapt_runs` are kept, updated by
  the wrapper under `.profiles.lock`, written by tmp + rename; a missing or broken file is rebuilt from the journal.
  Estimate = pinned (`[cores]` value ending in `!`), else with `>= adapt_min_runs` runs `max(1, ceil(p75 - 0.2))`
  (p75 = element `int(0.75*(n-1))` of the sorted runs), else, when the key has fewer than `adapt_min_runs` runs, the pooled runs of its parent
  levels: the same key without env assignments, then the script alone (every stored key reduced to that level
  contributes its runs); source `profile:parent`; else the order. The source is `est_src` in `start`/`end`.
- **Live accounting** (every 2 s sample of the job's process tree): during `adapt_warmup` the job counts
  `max(estimate, ceil(live + adapt_headroom))`, afterwards `max(1, ceil(mean over the last adapt_window s + adapt_headroom))`,
  never above the pool; pinned jobs never go below their value. Events: `acc` (`from`, `to`, `live`; at most one per
  30 s); `end` adds `acc_max`, `acc_avg`, `use_avg`, `est`, `est_src`; `start` adds `est`, `est_src`, `used_at_start`, `over`.
- **Admission (`on`).** `sum(field 7 of live heavy) + estimate <= pool + overcommit`. With `load_gate` also
  `busy + estimate <= pool + overcommit`, busy = sum of `%cpu` of all processes / 100 (`CORELOCKS_BUSY_FILE`
  overrides it in tests); otherwise the job waits with reason `load` (event `wait_load`, once per wait). Fairness,
  memory and `start_gap` are unchanged. `observe` decides as before and logs `adapt_would` (once per wait) when the
  new rule would have admitted. `off` is the old behaviour.

## Nesting

The command gets `CORELOCKS_JOB=<id>` (and `SLOT_ID=<id>`, the bash-era name). A `heavy`/`light`/`run` call that finds
either variable runs its command immediately via `exec`, with no place of its own, and logs a `nested` event, but only
if the label is real: a live job entry belongs to that pid and that pid is an ancestor of the caller. A stale
variable, a reused pid, or a daemon that outlived its job queues like any other call. The parent already holds the
cores and memory; waiting for more would deadlock when the pool is full.

The command is started with the caller's file descriptors intact (jobserver pipes, `3>` redirections); only the
lock descriptor is added.

## Environment given to the command

`CORELOCKS_JOB`, `SLOT_ID`; heavy also `CORELOCKS_CORES` and, if `export_jobs` is set (for example `JOBS`), that
variable = cores unless the caller already set it. The command runs in the caller's cwd, environment and stdio. It
gets `nice` from the config (default 10).

## Supervision

The wrapper polls the command every 0.25 s. Every 2 s (1 s with `--mem-max`) it samples the RSS of the whole process
tree (`ps`, one snapshot per sample; process groups are not used because a nested `timeout` moves children to another
group) and keeps the peak. Time limit (`timeout_heavy` 2h, `timeout_light` 40m, `--timeout`) and `--mem-max` stop the
tree: TERM to the snapshot, `kill_grace` seconds, then KILL. Time limit 0 (`--timeout 0`, `timeout_* = 0`) means no limit. Exit codes: the command's own; 124 time limit; 137
`--mem-max`; 126/127 cannot start; 128+n when the wrapper itself got signal n; 125 corelocks' own error (bad usage,
unreadable config). Signals the wrapper receives (TERM, INT, HUP) stop the tree the same way.

## Journal: `events.jsonl`, schema v1

One JSON object per line, written with a single `write` on an `O_APPEND` descriptor. Common fields:
`v` (1), `ts` (ISO 8601 with milliseconds and UTC offset), `ev`, `id`, `kind`, `cores` (null for light), `cwd`
(`parent/dir`), `cmd` (secrets masked, at most 200 characters).

| ev | extra fields |
|---|---|
| `queued` | |
| `cancel` | `signal` (SIGINT/TERM/HUP while waiting; exit code 128+signal) |
| `wait_mem` | `free_pct` (once per job) |
| `start` | `pid`, `wait_s`, `why` (only after a wait: the reasons met, of `busy`, `fair`, `load`, `mem`) |
| `limit` | `limit_s`, `mem_peak_mb` |
| `oom` | `mem_mb`, `mem_max_mb` |
| `nested` | `parent` |
| `end` | `rc`, `run_s`, `wait_s`, `cpu_used` (average cores, from rusage), `mem_peak_mb` (null if shorter than one sample) |

`end` is written before the place is released, so in the file a new `start` never precedes the `end` that freed its
place. Imported old records carry `imported` (`journal.tsv` or `events.tsv`) and, for queue events, `detail` (the old
free text).

Runs of four or more bare integers (seed lists) collapse to `first…last` before the cut, so the script name stays in the
200 characters (the profile key is computed from the whole masked command and logged as `key`). Masking, applied before the cut and to everything that shows the command (journal, `status`, wait/now
entries): `NAME=value` where NAME contains TOKEN, KEY, SECRET or PASS (case-insensitive) becomes `NAME=***`; likewise
`--password value`, `Bearer value`, `Authorization: Basic value`, and `scheme://user:pass@host`.
`log_cmd = false` logs only the program name. Rotation: when the file exceeds `log_max` (4 MB) it becomes `.1`
(`.1` becomes `.2`, up to `log_keep`), under `.log.lock`.

## Step 0 result: Python flock and macOS lockf on one file (macOS, Darwin 27)

Tested by `tests/test_lock_compat.py` (and by hand first):

- Python `flock(LOCK_EX)` held -> `lockf -t 0` fails with 75. Yes, they exclude each other.
- `lockf` holding the file (command running) -> Python `LOCK_EX|LOCK_NB` is refused, and `fcntl.lockf` too. Yes.
- Caveat found: `lockf` **deletes the lock file when it finishes** unless `-k` is given, and the bash scripts do not
  pass `-k`. A holder that has the old inode locked then excludes nothing for a process that opens the path afterwards.
  That is a latent race in the bash version too. The Python side guards itself with the inode re-check (rule 1);
  a test covers a Python waiter that was blocked while `lockf` finished and unlinked the file.

Conclusion: the Python pool and the bash `.pool.lock` users can run side by side, so the live queue can be switched
over without stopping it, provided that (a) the Python tools use `flock_open` for `.pool.lock`, and (b) bash and
Python agree on `now/` records as described above. Not shared: bash `light.sh` uses `light-N.lock` places and the
Python version counts `now/light-*` records, so for the length of an overlap up to `4 + 4` light jobs could run;
switch light first, or accept that.

Switching off: `adaptive = off` applies to wrappers started after the change; running and waiting ones keep their mode
until they end (at most `timeout_heavy`). Reverting the code needs `adaptive*`, `overcommit`, `load_gate` and the `!`
pins removed from config.ini first: the old Config rejects unknown keys. The default is `adaptive = observe`.
Profiles are pruned: keys not updated for 30 days go, at most 500 keys stay.
