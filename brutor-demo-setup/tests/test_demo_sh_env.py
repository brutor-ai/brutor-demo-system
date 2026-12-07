"""demo.sh reads .env for every command that talks to a demo service from the host.

`APPLICATIONS_HOST_URL` (and the other host URLs) are set in .env when the default
loopback ports are taken; a command that does not load .env asks the default port
instead and finds nothing (`./demo.sh run-one`: "no pending application at
http://127.0.0.1:3014/mcp" on a stack published elsewhere)."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_run_one_asks_the_applications_server_named_in_env(tmp_path: Path) -> None:
    shutil.copy(HERE / "demo.sh", tmp_path / "demo.sh")
    port = _free_port()  # nothing listens: the call fails and names the URL it asked
    (tmp_path / ".env").write_text(f"APPLICATIONS_HOST_URL=http://127.0.0.1:{port}\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_docker = bin_dir / "docker"
    # `docker inspect -f {{.State.Running}}` answers true; anything else does nothing.
    fake_docker.write_text('#!/bin/sh\n[ "$1" = inspect ] && echo true\nexit 0\n')
    fake_docker.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.endswith("_HOST_URL") and not k.endswith("_HOST_PORT")}
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    done = subprocess.run(["bash", str(tmp_path / "demo.sh"), "run-one"], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode != 0
    assert f"http://127.0.0.1:{port}/mcp" in done.stderr + done.stdout, done.stderr + done.stdout
