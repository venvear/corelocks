---
name: corelocks
description: Run heavy commands (builds, test suites, simulators, headless engines) through the corelocks queue so several agents can share one machine. Use before starting any command that keeps several cores or a lot of memory busy, and when asked who is running what.
---

# corelocks

Several agents share this machine. Heavy work goes through the queue, so builds and tests do not starve each other.

## Pick the form

- Short or single-threaded command (unit tests, linter, formatter): `corelocks light -- <cmd>`.
- Heavy command with a known cost: `corelocks run --cores N -- <cmd>`.
- Heavy command whose cost the config knows: `corelocks heavy -- <cmd>`. Cores come from the `[cores]` table of
  `config.ini` (first matching glob wins); a command that matches nothing gets 1 core.

## Choose --cores

N is the average number of cores the command keeps busy over the whole run, not its peak. `make -j8` that mostly
waits on the linker is 3 or 4, not 8. Too low only makes the machine slower; too high makes you wait for no reason.
`corelocks status --cores` shows what past runs of the same command really used: copy that number.

## Read the queue

- `corelocks status`: who runs, who waits (and for what: cores, places, memory), free memory, load.
- `corelocks status --cores`: cores actually used per command, from the journal.
- `corelocks log -n 20`: recent events.

## Rules

- Do not bypass the queue and do not start the same work by hand "just once".
- Nested calls are safe: a `corelocks` command started inside a queued one does not wait for itself.
- A long loop is queued one step at a time, not as one command.
- Stop only your own processes, by PID. Never `pkill` by pattern.

## The hook

With the plugin installed, a Bash hook recognises common heavy commands (`xcodebuild`, `gradle`, `cargo build`,
`make -j`, `pytest -n`, headless Godot, plus your `[cores]` patterns) that are not queued yet.

- Default (remind): the command still runs. The reminder reaches you together with the command's result, so treat it
  as "queue this next time" and use the corrected line it prints.
- `strict = true` in the `[corelocks]` section of the config: the command is refused before it runs and the reason
  contains the corrected command line. Run that line instead.
