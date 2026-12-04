"""The stand-in for the customer's classifier endpoint counts connections and answers nothing."""

import json
import socket
import threading
import time
import urllib.request

import classifier_standin as standin


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_it_counts_a_connection_and_reports_the_count(monkeypatch):
    listen, control = free_port(), free_port()
    monkeypatch.setattr(standin, "LISTEN_PORTS", (listen,))
    monkeypatch.setattr(standin, "CONTROL_PORT", control)
    threading.Thread(target=standin.main, daemon=True).start()

    def count():
        for _ in range(50):
            try:
                return json.loads(urllib.request.urlopen(f"http://127.0.0.1:{control}/count", timeout=2).read())["requests"]
            except OSError:
                time.sleep(0.1)
        raise AssertionError("the stand-in did not start")

    before = count()
    socket.create_connection(("127.0.0.1", listen), timeout=2).close()
    for _ in range(50):
        if count() == before + 1:
            break
        time.sleep(0.05)
    assert count() == before + 1
    assert json.loads(urllib.request.urlopen(f"http://127.0.0.1:{control}/health", timeout=2).read()) == {"ok": True}
