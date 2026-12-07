"""Start napari without a console window (used by the desktop shortcut).

pythonw has no stdout/stderr, which makes napari crash at startup, so both are
redirected to napari_launch.log next to this file.
"""

import sys
from pathlib import Path

log = open(Path(__file__).with_name("napari_launch.log"), "w", encoding="utf-8", buffering=1)
if sys.stdout is None:
    sys.stdout = log
if sys.stderr is None:
    sys.stderr = log

try:
    from napari.__main__ import main

    sys.argv = ["napari", *sys.argv[1:]]
    sys.exit(main())
except SystemExit:
    raise
except BaseException:
    import traceback

    traceback.print_exc(file=log)
    raise
