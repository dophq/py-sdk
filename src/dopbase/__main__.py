"""``python -m dopbase app.py [args]`` or ``python -m dopbase -m module [args]``.

Loads the secrets into os.environ, then runs the script or module as
``__main__`` in the same process, the way ``node --import`` runs a module
before the entry file.
"""

from __future__ import annotations

import runpy
import sys

_USAGE = (
    "usage: python -m dopbase script.py [args...]\n       python -m dopbase -m module [args...]"
)


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(_USAGE, file=sys.stderr if not argv else sys.stdout)
        return 0 if argv else 2
    if argv[0] == "-m" and len(argv) < 2:
        print(_USAGE, file=sys.stderr)
        return 2

    from dopbase._environ.loader import load_into_environ

    load_into_environ()
    if argv[0] == "-m":
        sys.argv = [argv[1], *argv[2:]]
        runpy.run_module(argv[1], run_name="__main__", alter_sys=True)
    else:
        sys.argv = list(argv)
        runpy.run_path(argv[0], run_name="__main__")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
