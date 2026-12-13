"""Install the built wheel offline, start Litestar under Granian and check its health."""

import http.client
import os
import signal
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from typing import cast

ROOT = Path(__file__).resolve().parents[1]
STARTUP_SECONDS = 30
SHUTDOWN_SECONDS = 15


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        # An AF_INET socket name is always a (host, port) pair.
        return cast("tuple[str, int]", sock.getsockname())[1]


def get(port: int, path: str) -> int:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        _ = response.read()
        return response.status
    finally:
        connection.close()


def install(environment: Path) -> Path:
    """Fill a fresh environment from the lock and the uv cache, then add the built wheel."""
    wheels = sorted((ROOT / "dist").glob("bazarr_scribe_adapter-*.whl"))
    if len(wheels) != 1:
        raise SystemExit(f"smoke: expected one built wheel in dist/, found {len(wheels)}")
    uv = os.environ.get("UV", "uv")
    env = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
    env["UV_PROJECT_ENVIRONMENT"] = str(environment)
    sync = [uv, "sync", "--locked", "--offline", "--no-dev", "--no-install-project"]
    _ = subprocess.run(sync, cwd=ROOT, env=env, check=True)
    python = environment / "bin" / "python"
    wheel = ["pip", "install", "--python", str(python), "--offline", "--no-deps", str(wheels[0])]
    _ = subprocess.run([uv, *wheel], cwd=ROOT, env=env, check=True)
    return python


def wait_for_status(port: int, server: subprocess.Popen[bytes]) -> int:
    deadline = time.monotonic() + STARTUP_SECONDS
    while time.monotonic() < deadline:
        if server.poll() is not None:
            raise SystemExit(f"smoke: server exited early with {server.returncode}")
        try:
            return get(port, "/status")
        except OSError:
            time.sleep(0.25)
    raise SystemExit(f"smoke: no /status response within {STARTUP_SECONDS} s")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="scribe-smoke-") as tmp:
        work = Path(tmp)
        python = install(work / "venv")
        state = work / "state"
        state.mkdir(mode=0o700)
        port = free_port()
        env = {key: value for key, value in os.environ.items() if not key.startswith("SCRIBE_")}
        env["SCRIBE_STATE_DIR"] = str(state)
        # Import the optional wizard and its dependencies from the installed wheel.
        _ = subprocess.run(
            [python, "-I", "-m", "bazarr_scribe_adapter.setup", "--help"],
            cwd=work,
            env=env,
            check=True,
            stdout=subprocess.DEVNULL,
            timeout=10,
        )
        command = [
            str(python),
            "-I",
            "-m",
            "litestar",
            "--app",
            "bazarr_scribe_adapter.app:app",
            "run",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--no-access-log",
            "--workers-kill-timeout",
            "1800",
        ]
        # The work directory holds no source tree, so the server imports the installed wheel.
        server = subprocess.Popen(command, cwd=work, env=env)
        try:
            status = wait_for_status(port, server)
            if status != 200:
                raise SystemExit(f"smoke: /status returned {status}")
            # No key is mounted, so the adapter must report itself unready.
            health = get(port, "/healthz")
            if health != 503:
                raise SystemExit(f"smoke: /healthz returned {health} without a key")
        finally:
            # The Litestar launcher forwards SIGTERM to Granian and its workers.
            server.send_signal(signal.SIGTERM)
            try:
                code = server.wait(timeout=SHUTDOWN_SECONDS)
            except subprocess.TimeoutExpired:
                # A second signal tells the launcher to kill the Granian process group.
                server.terminate()
                try:
                    _ = server.wait(timeout=SHUTDOWN_SECONDS)
                except subprocess.TimeoutExpired:
                    server.kill()
                    _ = server.wait()
                raise
        if code != 0:
            raise SystemExit(f"smoke: server exited with {code} after SIGTERM")
    print("smoke: /status 200 and keyless /healthz 503 passed; server shut down cleanly")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
