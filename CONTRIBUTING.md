# Contributing

corelocks is Python 3.9+ and uses only the standard library; please do not add dependencies.

Run the tests from the repository root. Every test uses its own temporary state folder (`CORELOCKS_DIR`), so your
real queue is not touched:

```sh
python3 -B -m unittest discover
```

The suite takes a few minutes. Run it on the oldest Python you can get (3.9) as well as a recent one.

There is no CI. In a pull request, say which system and Python version you ran the tests on. Tests that cannot run
on a system should skip, not fail.

Keep code, comments and command output in English, and keep changes small: one fix or feature per pull request,
with a test.

A bug report should contain the output of `corelocks doctor`, the command you ran, what you expected, and what
happened. Remove secrets from command lines before pasting them.
