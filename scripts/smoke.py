"""Installs a built wheel into a fresh virtualenv and runs it against a stand-in Dopbase server.

    python scripts/smoke.py dist/dopbase_sdk-0.1.0-py3-none-any.whl

The virtualenv gets the wheel and its declared dependencies only, so a missing
dependency or a file left out of the wheel fails here even when the test suite,
which runs from the source tree, passes. Standard library only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TOKEN = "dbs_" + "s" * 43
ETAG = '"r1"'
SNAPSHOT = {
    "projectId": "prj_smoke",
    "project": "smoke",
    "environment": "ci",
    "environmentId": "env_000001",
    "revision": "r1",
    "entries": [{"key": "SMOKE", "value": "ok"}],
}


class StandIn(BaseHTTPRequestHandler):
    down = False

    def do_GET(self) -> None:
        if StandIn.down:
            self._send(503, {"success": False, "error": {"SERVICE_UNAVAILABLE": "down"}})
        elif (
            self.path != "/api/v1/runtime/secrets"
            or self.headers.get("authorization") != f"Bearer {TOKEN}"
        ):
            self._send(401, {"success": False, "error": {"AUTHENTICATION_INVALID": "no"}})
        elif self.headers.get("if-none-match") == ETAG:
            self.send_response(304)
            self.send_header("etag", ETAG)
            self.end_headers()
        else:
            self._send(
                200, {"success": True, "message": "RUNTIME_SECRETS_FETCHED", "data": SNAPSHOT}
            )

    def _send(self, status: int, body: object) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        if status == 200:
            self.send_header("etag", ETAG)
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        pass


CHECKS = {
    "installs only its declared dependencies": """
        import importlib.metadata, importlib.util
        assert importlib.util.find_spec("pydantic") is None, "pydantic leaked into the install"
        requires = importlib.metadata.requires("dopbase-sdk") or []
        assert [r.split(">")[0].split("=")[0].strip() for r in requires] == ["cryptography"], requires
    """,
    "ships its version and type information": """
        import importlib.metadata, pathlib, dopbase
        assert dopbase.__version__ == importlib.metadata.version("dopbase-sdk") == EXPECTED_VERSION
        assert (pathlib.Path(dopbase.__file__).parent / "py.typed").is_file()
    """,
    "loads, injects and hides the token": """
        import os
        from dopbase import DopbaseSDK
        env = DopbaseSDK(refresh="once").load(inject=True)
        assert env.get("SMOKE") == "ok" and os.environ["SMOKE"] == "ok"
        assert "DOPBASE_TOKEN" not in os.environ
        assert env.snapshot().source == "live" and "dbs_***" in repr(env)
    """,
    "loads with asyncio": """
        import asyncio
        from dopbase import AsyncDopbaseSDK
        async def main():
            async with AsyncDopbaseSDK(refresh="once") as env:
                await env.load()
                assert env.get("SMOKE") == "ok"
        asyncio.run(main())
    """,
    "falls back to the encrypted copy while the server is down": """
        from dopbase import DopbaseSDK
        env = DopbaseSDK(refresh="once", retries=0).load()
        info = env.snapshot()
        assert env.get("SMOKE") == "ok" and info.source == "store" and info.stale, info
    """,
    "serves the testing module without a server": """
        from dopbase.testing import TestDopbaseSDK
        env = TestDopbaseSDK(values={"FLAG": "off"}).load()
        env.set({"FLAG": "on"})
        assert env.get("FLAG") == "on"
    """,
}

APP = "import os\nassert os.environ['SMOKE'] == 'ok' and 'DOPBASE_TOKEN' not in os.environ\nprint('app ran')\n"


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    wheel = Path(sys.argv[1]).resolve()
    version = wheel.name.split("-")[1]

    server = ThreadingHTTPServer(("127.0.0.1", 0), StandIn)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        venv = root / "venv"
        subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
        python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        subprocess.run(
            [
                str(python),
                "-m",
                "pip",
                "install",
                "--quiet",
                "--disable-pip-version-check",
                str(wheel),
            ],
            check=True,
        )
        env = {
            **os.environ,
            "DOPBASE_SERVER": f"http://127.0.0.1:{server.server_address[1]}",
            "DOPBASE_TOKEN": TOKEN,
            "DOPBASE_CACHE_DIR": str(root / "cache"),
            "PYTHONSAFEPATH": "1",
        }
        failures = 0

        def run(name: str, args: list[str]) -> None:
            nonlocal failures
            result = subprocess.run(args, env=env, cwd=root, capture_output=True, text=True)
            ok = result.returncode == 0
            failures += not ok
            print(f"{'ok  ' if ok else 'FAIL'} {name}")
            if not ok:
                print(textwrap.indent(result.stdout + result.stderr, "     "))

        for name, code in CHECKS.items():
            StandIn.down = name.startswith("falls back")
            script = f"EXPECTED_VERSION = {version!r}\n" + textwrap.dedent(code)
            run(name, [str(python), "-c", script])
        StandIn.down = False

        (root / "app.py").write_text(APP)
        run(
            "python -m dopbase runs the app with its secrets",
            [str(python), "-m", "dopbase", "app.py"],
        )
        (root / "registered.py").write_text("import dopbase.register\n" + APP)
        run("import dopbase.register fills os.environ first", [str(python), "registered.py"])

    server.shutdown()
    print("smoke test passed" if not failures else f"{failures} smoke check(s) failed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
