"""Start napari without a console window (used by the desktop shortcut).

pythonw has no stdout/stderr, which makes napari crash at startup, so both are
redirected to napari_launch.log next to this file.
"""

import sys
from pathlib import Path

import os


def _open_log():
    # next to this file, or in the user's profile if the folder is read-only
    # (e.g. portable folder on a protected drive or share)
    for folder in (Path(__file__).parent, Path(os.environ.get("LOCALAPPDATA", Path.home())) / "napari-metamorph"):
        try:
            folder.mkdir(parents=True, exist_ok=True)
            return open(folder / "napari_launch.log", "w", encoding="utf-8", buffering=1)
        except OSError:
            continue
    return open(os.devnull, "w")


log = _open_log()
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
