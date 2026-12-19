import os
import subprocess
import sys
import textwrap
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from helpers import TOKEN, ok


@pytest.fixture
def server():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            response = ok({"GREETING": "hello", "NODE_OPTIONS": "--evil"})
            self.send_response(200)
            for name, value in response.headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(response.body)

        def log_message(self, *args: object) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


def run(args: list[str], env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    clean = {k: v for k, v in os.environ.items() if not k.startswith("DOPBASE_")}
    return subprocess.run(  # noqa: S603 - our own interpreter and test script
        [sys.executable, *args],
        env={**clean, "DOPBASE_CACHE_DIR": str(cwd / "cache"), **env},
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


APP = textwrap.dedent(
    """
    import os, sys
    print(os.environ.get("GREETING"), os.environ.get("DOPBASE_TOKEN"), os.environ.get("NODE_OPTIONS"), sys.argv[1:])
    """
)


def test_python_m_dopbase_runs_the_script_with_secrets_in_environ(
    server: str, tmp_path: Path
) -> None:
    (tmp_path / "app.py").write_text(APP)
    result = run(
        ["-m", "dopbase", "app.py", "--flag"],
        {"DOPBASE_SERVER": server, "DOPBASE_TOKEN": TOKEN},
        tmp_path,
    )
    assert result.stdout.strip() == "hello None None ['--flag']"
    assert "Not injecting NODE_OPTIONS" in result.stderr


def test_python_m_dopbase_runs_a_module(server: str, tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text(APP)
    result = run(
        ["-m", "dopbase", "-m", "app", "x"],
        {"DOPBASE_SERVER": server, "DOPBASE_TOKEN": TOKEN, "PYTHONPATH": str(tmp_path)},
        tmp_path,
    )
    assert result.stdout.strip() == "hello None None ['x']"


def test_import_register_fills_environ(server: str, tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("import dopbase.register\n" + APP)
    result = run(["app.py"], {"DOPBASE_SERVER": server, "DOPBASE_TOKEN": TOKEN}, tmp_path)
    assert result.stdout.strip() == "hello None None []"


def test_exits_1_without_starting_the_app_when_secrets_cant_load(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("print('started')")
    result = run(["-m", "dopbase", "app.py"], {"DOPBASE_TOKEN": TOKEN}, tmp_path)
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.startswith("[dopbase] No Dopbase server.")


def test_prints_usage_without_arguments(tmp_path: Path) -> None:
    result = run(["-m", "dopbase"], {}, tmp_path)
    assert (result.returncode, result.stderr.startswith("usage:")) == (2, True)
