## Heavy commands: use corelocks

This machine is shared by several agents. Builds, test suites, simulators and anything else that keeps several
cores or a lot of memory busy must go through the corelocks queue, or the agents slow each other down.

- `corelocks run --cores N -- <cmd>`: heavy command. N is the average number of cores it uses over the whole run, not the peak.
- `corelocks heavy -- <cmd>`: same, with the core count taken from the `[cores]` table of the config (default 1).
- `corelocks light -- <cmd>`: short or single-threaded command (unit tests, linters).
- Do not bypass the queue and do not start the same work by hand "just once". Nested calls are safe.
- For a long loop, queue one step at a time instead of wrapping the whole loop in one command.
- `corelocks status` shows who runs and who waits. Do not touch other people's processes: stop only your own, by PID.
