"""Пульт: /api/me говорит, подключён ли трекер – в организации (backends) токен не нужен."""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

DESK = Path(__file__).resolve().parent.parent / "desk" / "app.py"


def me(env: dict) -> dict:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    clean = {k: v for k, v in os.environ.items() if k not in ("BACKEND_TRACKER", "TRACKER_TOKEN")}
    p = subprocess.Popen([sys.executable, str(DESK)], env={**clean, **env, "PORT": str(port)},
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(50):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/me", timeout=1) as r:
                    return json.load(r)
            except OSError:
                time.sleep(0.1)
        raise AssertionError("пульт не поднялся")
    finally:
        p.terminate()
        p.wait()


@pytest.mark.parametrize("env, connected", [
    ({"BACKEND_TRACKER": "http://cloud/g/acme/tracker"}, True),   # решение в организации – бэкенд облака
    ({"TRACKER_TOKEN": "t"}, True),                                # у поставщика – токен
    ({}, False),
])
def test_me_reports_tracker(env, connected):
    assert me(env)["tracker"] is connected
