from __future__ import annotations

import sys

from dopbase._client.sync import DopbaseSDK
from dopbase.errors import DopbaseError


def load_into_environ() -> None:
    """Fills os.environ, or exits with status 1 so the app doesn't start without its secrets."""
    try:
        DopbaseSDK(refresh="once").load(inject=True)
    except DopbaseError as error:
        print(f"[dopbase] {error}", file=sys.stderr)
        raise SystemExit(1) from None
