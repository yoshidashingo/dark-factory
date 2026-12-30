"""Local gated software factory CLI package."""

import sys

# The versions that run Factory itself. The target application's Python is not limited.
SUPPORTED_PYTHON = ((3, 12), (3, 14))


def check_python(version_info=None):
    """Stop below the floor; warn, on stderr only, about other unsupported versions."""
    version = tuple(sys.version_info if version_info is None else version_info)[:3]
    if version[:2] in SUPPORTED_PYTHON:
        return
    found = ".".join(map(str, version))
    if version[:2] < SUPPORTED_PYTHON[0]:
        print(
            f"factory: dark-factory supports Python 3.12 and 3.14 only; this is Python {found}. "
            "Run it again with python3.14 or python3.12 (install one first if neither is present).",
            file=sys.stderr,
        )
        raise SystemExit(2)
    print(
        f"factory: warning: Python {found} is not supported or verified; "
        "dark-factory supports Python 3.12 and 3.14 only.",
        file=sys.stderr,
    )
