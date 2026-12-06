"""WordPress hosting platform: central administration and hosting agent."""

import os as _os


def _read_version() -> str:
    here = _os.path.dirname(_os.path.abspath(__file__))
    for candidate in (_os.path.join(here, "..", "..", "RELEASE"), _os.path.join(here, "RELEASE")):
        try:
            with open(candidate, encoding="utf-8") as fh:
                return fh.read().strip() or "dev"
        except OSError:
            continue
    return "dev"


__version__ = _read_version()
