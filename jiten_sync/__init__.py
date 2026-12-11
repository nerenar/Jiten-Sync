"""Jiten Sync: pushes Anki reviews to jiten.moe."""

import sys

__version__ = "1.0.0"

# Only wire into Anki when running inside it, so the pure modules can be imported and tested on
# their own without pulling in Qt.
if "aqt" in sys.modules:
    from aqt import mw

    if mw is not None:
        from . import addon

        addon.setup(mw)
