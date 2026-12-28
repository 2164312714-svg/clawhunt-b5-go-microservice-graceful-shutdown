#!/usr/bin/env python3
"""Reproduce the rolling-update request-drop incident.

Builds the workspace server, starts a slow in-flight request, sends
SIGTERM (what Kubernetes sends a pod being replaced), and checks the
request still completes. Exit 0 = PASS (graceful), 1 = FAIL (dropped).
Standard library only; needs Go >= 1.22 on PATH (or GO_BIN set).
"""
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKSPACE = ROOT / "workspace"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def get(port: int, path: str, timeout: float = 10.0):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=timeout) as r:
        return r.status, r.read().decode()


def main() -> int:
    go = os.environ.get("GO_BIN", "go")
    with tempfile.TemporaryDirectory() as tmp:
        binary = Path(tmp) / "ordersvc"
        build = subprocess.run(
            [go, "build", "-o", str(binary), "./cmd/server"],
            cwd=WORKSPACE, capture_output=True, text=True)
        if build.returncode != 0:
            print(build.stdout, build.stderr)
            print("FAIL: server does not build")
            return 1

        port = free_port()
        env = {**os.environ, "PORT": str(port), "WARMUP_MS": "100",
               "DRAIN_DELAY_MS": "600", "SHUTDOWN_TIMEOUT_MS": "10000"}
        proc = subprocess.Popen([str(binary)], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True)
        try:
            deadline = time.time() + 10
            while True:
                try:
                    if get(port, "/readyz", timeout=2)[0] == 200:
                        break
                except Exception:
                    if time.time() > deadline:
                        print("FAIL: server never became ready")
                        return 1
                    time.sleep(0.05)

            result = {}

            def slow_request():
                try:
                    result["status"], result["body"] = get(port, "/api/work?ms=1500")
                except Exception as e:  # connection cut mid-request
                    result["error"] = repr(e)

            t = threading.Thread(target=slow_request)
            t.start()
            time.sleep(0.25)  # request is in flight
            print("sending SIGTERM with a 1500ms request in flight")
            proc.send_signal(signal.SIGTERM)
            t.join(timeout=15)
            exit_code = proc.wait(timeout=15)
            print(f"in-flight result: {result}")
            print(f"process exit code: {exit_code}")
            if result.get("status") == 200 and exit_code == 0:
                print("PASS: in-flight request completed across SIGTERM")
                return 0
            print("FAIL: in-flight request was dropped by SIGTERM")
            return 1
        finally:
            if proc.poll() is None:
                proc.kill()


if __name__ == "__main__":
    sys.exit(main())
