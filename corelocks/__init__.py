"""corelocks: a weighted CPU-core and memory queue for heavy commands."""
import os

__version__ = "1.0.0"

if os.name != "posix":  # the queue relies on fcntl.flock and POSIX signals; fail with one line, not an ImportError
    raise SystemExit("corelocks: this system is not supported. It needs macOS or Linux (POSIX file locks and signals); "
                     "Windows is not supported.")
