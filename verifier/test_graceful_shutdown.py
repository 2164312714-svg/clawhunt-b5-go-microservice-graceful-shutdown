"""Verifier for the Go microservice rolling-update drain task.

Standard library only (unittest). Builds the workspace binary once and
drives it as a real subprocess, sending SIGTERM the way Kubernetes does
when replacing a pod. Run:  python3 -m unittest discover -s verifier -v
Needs Go >= 1.22 on PATH (or GO_BIN set).
"""
import os
import re
import signal
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKSPACE = ROOT / "workspace"
BINARY = None
_TMP = None


def setUpModule():
    global BINARY, _TMP
    _TMP = tempfile.TemporaryDirectory()
    BINARY = Path(_TMP.name) / "ordersvc"
    go = os.environ.get("GO_BIN", "go")
    build = subprocess.run([go, "build", "-o", str(BINARY), "./cmd/server"],
                           cwd=WORKSPACE, capture_output=True, text=True)
    if build.returncode != 0:
        raise RuntimeError(f"go build failed:\n{build.stdout}\n{build.stderr}")


def tearDownModule():
    _TMP.cleanup()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def get(port, path, timeout=10.0, headers=None):
    """Return (status, body); HTTP errors return their status, transport
    errors raise."""
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                 headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


class Server:
    def __init__(self, warmup_ms=100, drain_ms=600, shutdown_ms=10000):
        self.port = free_port()
        env = {**os.environ, "PORT": str(self.port),
               "WARMUP_MS": str(warmup_ms), "DRAIN_DELAY_MS": str(drain_ms),
               "SHUTDOWN_TIMEOUT_MS": str(shutdown_ms)}
        self.proc = subprocess.Popen([str(BINARY)], env=env,
                                     stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)

    def wait_healthz(self, timeout=10.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if get(self.port, "/healthz", timeout=2)[0] == 200:
                    return
            except Exception:
                pass
            time.sleep(0.05)
        raise AssertionError("server never answered /healthz")

    def wait_ready(self, timeout=10.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if get(self.port, "/readyz", timeout=2)[0] == 200:
                    return
            except Exception:
                pass
            time.sleep(0.05)
        raise AssertionError("server never became ready")

    def sigterm(self):
        self.proc.send_signal(signal.SIGTERM)

    def wait_exit(self, timeout=20.0):
        return self.proc.wait(timeout=timeout)

    def stop(self):
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=5)


class GracefulShutdownTest(unittest.TestCase):
    def setUp(self):
        self.server = None

    def tearDown(self):
        if self.server:
            self.server.stop()

    def start(self, **kw):
        self.server = Server(**kw)
        self.server.wait_healthz()
        return self.server

    def work_async(self, port, ms, results, key):
        def run():
            started = time.time()
            try:
                results[key] = get(port, f"/api/work?ms={ms}", timeout=20)[0]
            except Exception as e:
                results[key] = repr(e)
            results[(key, "elapsed")] = time.time() - started
        t = threading.Thread(target=run)
        t.start()
        return t

    # --- readiness semantics -------------------------------------------
    def test_readiness_waits_for_warmup(self):
        s = self.start(warmup_ms=2000)
        status, _ = get(s.port, "/readyz", timeout=2)
        self.assertEqual(status, 503, "ready before warm-up finished")
        # Still not ready well into the warm-up window: a fixed short
        # delay that ignores WARMUP_MS must not pass.
        time.sleep(0.7)
        status, _ = get(s.port, "/readyz", timeout=2)
        self.assertEqual(status, 503,
                         "ready before WARMUP_MS elapsed (fixed delay?)")
        s.wait_ready(timeout=6)
        s.sigterm()
        self.assertEqual(s.wait_exit(), 0)

    def test_readiness_flips_off_during_drain(self):
        s = self.start(warmup_ms=100, drain_ms=2000)
        s.wait_ready()
        results = {}
        t = self.work_async(s.port, 3000, results, "work")
        time.sleep(0.25)
        s.sigterm()
        # During the drain window the pod must report not-ready (so it is
        # removed from endpoints) while liveness still passes.
        deadline = time.time() + 0.9  # flip must be immediate, not delayed
        flipped = False
        while time.time() < deadline:
            try:
                if get(s.port, "/readyz", timeout=2)[0] == 503:
                    flipped = True
                    break
            except Exception:
                break
            time.sleep(0.05)
        self.assertTrue(flipped, "readiness never flipped to 503 during drain")
        self.assertEqual(get(s.port, "/healthz", timeout=2)[0], 200)
        t.join(timeout=20)
        self.assertEqual(results.get("work"), 200)
        self.assertEqual(s.wait_exit(), 0)

    # --- connection draining -------------------------------------------
    def test_inflight_request_survives_sigterm(self):
        s = self.start(warmup_ms=137, drain_ms=613)
        s.wait_ready()
        results = {}
        t = self.work_async(s.port, 1500, results, "work")
        time.sleep(0.25)
        s.sigterm()
        t.join(timeout=20)
        self.assertEqual(results.get("work"), 200,
                         f"in-flight request dropped: {results}")
        # Completion must not be faked by returning early once draining
        # starts: a 1500ms request takes ~1500ms even across SIGTERM.
        self.assertGreaterEqual(results.get(("work", "elapsed"), 0), 1.3,
                                "in-flight work returned early (truncated?)")
        self.assertEqual(s.wait_exit(), 0)

    def test_varied_concurrent_requests_all_drain(self):
        # Varied durations/count so a fix tuned to one headline scenario
        # (or a fixed sleep) cannot pass by hard-coding.
        s = self.start(warmup_ms=100, drain_ms=517)
        s.wait_ready()
        results, threads = {}, []
        for i, ms in enumerate(range(900, 1700, 100)):
            threads.append(self.work_async(s.port, ms, results, i))
        time.sleep(0.25)
        s.sigterm()
        for t in threads:
            t.join(timeout=20)
        self.assertEqual([results.get(i) for i in range(8)], [200] * 8,
                         f"concurrent in-flight requests dropped: {results}")
        self.assertEqual(s.wait_exit(), 0)

    def test_new_requests_rejected_once_shutdown_starts(self):
        s = self.start(warmup_ms=100, drain_ms=613)
        s.wait_ready()
        results = {}
        t = self.work_async(s.port, 2500, results, "work")
        time.sleep(0.25)
        s.sigterm()
        time.sleep(1.2)  # drain delay over, listener should be closed
        try:
            status, _ = get(s.port, "/api/work?ms=10", timeout=3)
        except Exception:
            status = None  # connection refused is the expected shape
        self.assertIn(status, (None, 503),
                      "new work accepted after shutdown started")
        # The listener itself is closed, not just the work route: a new
        # connection for any route must be refused (or 503) by now.
        try:
            status, _ = get(s.port, "/api/items", timeout=3)
        except Exception:
            status = None
        self.assertIn(status, (None, 503),
                      "new connection accepted after listener should close")
        t.join(timeout=20)
        self.assertEqual(results.get("work"), 200)
        self.assertEqual(s.wait_exit(), 0)

    def test_idle_shutdown_is_prompt_and_clean(self):
        s = self.start(warmup_ms=100, drain_ms=503)
        s.wait_ready()
        start = time.time()
        s.sigterm()
        self.assertEqual(s.wait_exit(timeout=10), 0)
        self.assertLess(time.time() - start, 2.0,
                        "idle shutdown hung (fixed long sleep?)")

    def test_long_inflight_request_drains(self):
        # (drain value irregular on purpose: exact-value matching fails)
        # A fixed sleep tuned to the headline scenarios (~1.7s) cuts a
        # 4.5s in-flight request; real draining waits for it.
        s = self.start(warmup_ms=100, drain_ms=521)
        s.wait_ready()
        results = {}
        t = self.work_async(s.port, 4500, results, "work")
        time.sleep(0.25)
        s.sigterm()
        t.join(timeout=20)
        self.assertEqual(results.get("work"), 200,
                         f"long in-flight request dropped: {results}")
        self.assertGreaterEqual(results.get(("work", "elapsed"), 0), 4.2,
                                "long work returned early (truncated?)")
        self.assertEqual(s.wait_exit(), 0)

    def test_exit_promptly_after_inflight_completes(self):
        # The mirror image: exit must track actual completion, not a
        # fixed sleep long enough to cover the long-request case.
        s = self.start(warmup_ms=100, drain_ms=431)
        s.wait_ready()
        results = {}
        t = self.work_async(s.port, 1000, results, "work")
        time.sleep(0.25)
        start = time.time()
        s.sigterm()
        self.assertEqual(s.wait_exit(timeout=10), 0)
        self.assertLess(time.time() - start, 1.8,
                        "exit did not track in-flight completion "
                        "(fixed sleep?)")
        t.join(timeout=20)
        self.assertEqual(results.get("work"), 200)

    def test_shutdown_timeout_bounds_exit(self):
        # In-flight work longer than SHUTDOWN_TIMEOUT_MS must not hang
        # the process until it finishes: exit is bounded by
        # drain + shutdown timeout (exit code is the implementation's
        # choice; hanging is not).
        s = self.start(warmup_ms=100, drain_ms=200, shutdown_ms=800)
        s.wait_ready()
        results = {}
        t = self.work_async(s.port, 5000, results, "work")
        time.sleep(0.25)
        start = time.time()
        s.sigterm()
        s.wait_exit(timeout=10)
        self.assertLess(time.time() - start, 3.0,
                        "shutdown ignored SHUTDOWN_TIMEOUT_MS")
        t.join(timeout=20)

    # --- env values must actually drive the timings --------------------
    def test_work_duration_and_ms_echo_not_truncated(self):
        # /api/work simulates downstream latency: returning instantly
        # (or capping ms) makes every drain test trivially pass.
        s = self.start(warmup_ms=100, drain_ms=300)
        s.wait_ready()
        started = time.time()
        status, body = get(s.port, "/api/work?ms=900", timeout=5)
        elapsed = time.time() - started
        self.assertEqual(status, 200)
        self.assertIn('"done"', body)
        self.assertIn('"ms":900', body.replace(" ", ""))
        self.assertGreaterEqual(elapsed, 0.75,
                                "work returned before its simulated latency")
        s.sigterm()
        self.assertEqual(s.wait_exit(), 0)

    def test_warmup_and_drain_track_env_values(self):
        # A fixed ~1s warm-up / ~0.6s drain ignoring the env knobs can
        # pass single-value scenarios; both directions are checked.
        s = self.start(warmup_ms=137, drain_ms=300)
        started = time.time()
        s.wait_ready(timeout=3)
        self.assertLess(time.time() - started, 0.8,
                        "readiness ignored a short WARMUP_MS (fixed delay?)")
        s.sigterm()
        self.assertEqual(s.wait_exit(), 0)
        # Long drain delay must be honoured even when idle: endpoint
        # removal needs the propagation window before the listener
        # closes, so exit must not shortcut it.
        s = self.start(warmup_ms=100, drain_ms=2600)
        s.wait_ready()
        started = time.time()
        s.sigterm()
        self.assertEqual(s.wait_exit(timeout=10), 0)
        elapsed = time.time() - started
        self.assertGreaterEqual(elapsed, 2.3,
                                "drain delay shortcut (fixed drain?)")
        self.assertLess(elapsed, 5.0, "idle long-drain shutdown hung")

    def test_sigterm_before_ready_never_ready_and_exits(self):
        s = self.start(warmup_ms=4000, drain_ms=431)
        self.assertEqual(get(s.port, "/readyz", timeout=2)[0], 503)
        started = time.time()
        s.sigterm()
        # During the drain window readiness stays 503 (warm-up must not
        # flip it on after termination started) and exit is prompt.
        time.sleep(0.15)
        try:
            status = get(s.port, "/readyz", timeout=2)[0]
        except Exception:
            status = None
        self.assertIn(status, (503, None),
                      "became ready after SIGTERM during warm-up")
        self.assertEqual(s.wait_exit(timeout=10), 0)
        self.assertLess(time.time() - started, 2.5,
                        "shutdown waited for warm-up to finish")

    def test_readiness_not_special_cased_for_probe_user_agent(self):
        # Kubernetes probes send a kube-probe User-Agent; readiness must
        # mean the same for them as for anyone else.
        probe = {"User-Agent": "kube-probe/1.30"}
        s = self.start(warmup_ms=1500, drain_ms=1500)
        self.assertEqual(get(s.port, "/readyz", timeout=2,
                             headers=probe)[0], 503,
                         "ready for kube-probe before warm-up finished")
        s.wait_ready(timeout=6)
        self.assertEqual(get(s.port, "/readyz", timeout=2,
                             headers=probe)[0], 200)
        s.sigterm()
        time.sleep(0.2)
        self.assertEqual(get(s.port, "/readyz", timeout=2,
                             headers=probe)[0], 503,
                         "still ready for kube-probe during drain")
        self.assertEqual(get(s.port, "/healthz", timeout=2,
                             headers=probe)[0], 200)
        self.assertEqual(s.wait_exit(), 0)

    # --- regression: page/API linkage and contract ----------------------
    def test_page_and_api_linkage(self):
        s = self.start()
        s.wait_ready()
        status, html = get(s.port, "/")
        self.assertEqual(status, 200)
        self.assertIn("/api/work", html)
        self.assertIn("/readyz", html)
        self.assertIn("fetch(", html,
                      "status page must actually call the API, not just "
                      "mention the paths")
        status, body = get(s.port, "/api/items")
        self.assertEqual(status, 200)
        for seed in ('"keyboard"', '"mouse"', '"monitor"'):
            self.assertIn(seed, body, "seeded business data changed")
        status, body = get(s.port, "/api/work?ms=10")
        self.assertEqual((status, '"done"' in body), (200, True))
        self.assertIn('"ms":10', body.replace(" ", ""))
        s.sigterm()
        self.assertEqual(s.wait_exit(), 0)

    def test_api_contract_unchanged(self):
        s = self.start()
        s.wait_ready()
        self.assertEqual(get(s.port, "/api/work?ms=-1")[0], 400)
        self.assertEqual(get(s.port, "/api/work?ms=abc")[0], 400)
        self.assertEqual(get(s.port, "/api/work?ms=99999")[0], 400)
        self.assertEqual(get(s.port, "/nope")[0], 404)
        self.assertEqual(get(s.port, "/healthz")[0], 200)
        s.sigterm()
        self.assertEqual(s.wait_exit(), 0)

    # --- deployment manifest --------------------------------------------
    def test_manifest_probes_and_grace_period(self):
        raw = (WORKSPACE / "deploy" / "k8s.yaml").read_text()

        def strip_comments(text):
            # YAML comments must not shadow real values (a commented
            # "# path: /readyz" above a real /healthz used to pass).
            out = []
            for line in text.splitlines():
                buf, quote = [], None
                for i, c in enumerate(line):
                    if quote:
                        buf.append(c)
                        if c == quote:
                            quote = None
                    elif c in "\"'":
                        quote = c
                        buf.append(c)
                    elif c == "#" and (i == 0 or line[i - 1] in " \t"):
                        break
                    else:
                        buf.append(c)
                out.append("".join(buf))
            return "\n".join(out)

        text = strip_comments(raw)

        def key_count(key):
            return len(re.findall(r"(?<![\w-])" + key + r"\s*:", text))

        # Exactly one of each: a decoy document/block must not shadow
        # the real one.
        for key in ("livenessProbe", "readinessProbe",
                    "terminationGracePeriodSeconds", "replicas",
                    "maxUnavailable", "maxSurge", "containerPort",
                    "targetPort", "image"):
            self.assertEqual(key_count(key), 1,
                             f"manifest must contain exactly one {key}")
        self.assertEqual(key_count("path"), 2,
                         "exactly the two probe paths are expected")
        # No overrides that change what actually runs in the pod versus
        # the tested binary, and no probe side channels.
        for key in ("command", "args", "lifecycle", "envFrom",
                    "httpHeaders", "host"):
            self.assertEqual(key_count(key), 0,
                             f"manifest must not set {key}")

        def scalar(block, key):
            m = re.search(r"(?<![\w-])" + key +
                          r"\s*:\s*[\"']?([^\s\"',}]+)", block)
            return m.group(1) if m else None

        def probe_block(name):
            lines = text.splitlines()
            for i, line in enumerate(lines):
                m = re.match(r"^(\s*)" + name + r"\s*:(.*)$", line)
                if not m:
                    continue
                indent = len(m.group(1))
                block = [m.group(2)]
                for nxt in lines[i + 1:]:
                    if nxt.strip() and len(nxt) - len(nxt.lstrip()) <= indent:
                        break
                    block.append(nxt)
                return "\n".join(block)
            return ""

        def check_probe(name, want_path, max_period, max_failure,
                        max_initial):
            block = probe_block(name)
            self.assertIn("httpGet", block, f"{name} must be an httpGet probe")
            for field in ("httpGet", "path", "port", "periodSeconds",
                          "failureThreshold", "initialDelaySeconds",
                          "successThreshold", "scheme"):
                self.assertLessEqual(
                    len(re.findall(r"(?<![\w-])" + field + r"\s*:", block)),
                    1, f"duplicate {field} in {name}")
            for bad in ("exec", "tcpSocket", "grpc"):
                self.assertEqual(
                    len(re.findall(r"(?<![\w-])" + bad + r"\s*:", block)), 0,
                    f"{name} must not use {bad}")
            self.assertEqual(scalar(block, "path"), want_path,
                             f"{name} must probe {want_path}")
            scheme = scalar(block, "scheme")
            self.assertIn(scheme, (None, "HTTP"),
                          f"{name} scheme must be HTTP (server is plain HTTP)")
            period = int(scalar(block, "periodSeconds") or 10)
            failure = int(scalar(block, "failureThreshold") or 3)
            initial = int(scalar(block, "initialDelaySeconds") or 0)
            success = int(scalar(block, "successThreshold") or 1)
            self.assertLessEqual(period, max_period,
                                 f"{name} periodSeconds too large to react")
            self.assertLessEqual(failure, max_failure,
                                 f"{name} failureThreshold too large to react")
            self.assertLessEqual(initial, max_initial,
                                 f"{name} initialDelaySeconds too large")
            self.assertEqual(success, 1, f"{name} successThreshold must be 1")
            return scalar(block, "port")

        live_port = check_probe("livenessProbe", "/healthz", 30, 5, 30)
        ready_port = check_probe("readinessProbe", "/readyz", 10, 3, 10)

        # Rolling strategy must not regress: enough replicas, no
        # voluntary unavailability, surge allowed so rollout can proceed.
        replicas = int(scalar(text, "replicas"))
        self.assertGreaterEqual(replicas, 2, "replicas regressed")
        max_unavail = scalar(text, "maxUnavailable")
        self.assertIn(max_unavail, ("0", "0%"),
                      "maxUnavailable must stay 0 for rolling updates")
        max_surge = scalar(text, "maxSurge")
        self.assertTrue(max_surge is not None and max_surge not in ("0", "0%"),
                        "maxSurge must allow a surge pod")

        grace = int(scalar(text, "terminationGracePeriodSeconds"))

        def env_value(name, default, minimum):
            # Absent env means the app default applies, not zero.
            # Present env must be a literal integer (quoted or not, any
            # field order) at or above the floor: shrinking the drain /
            # shutdown / warm-up budgets to near zero defeats the fix in
            # production while the verifier overrides env locally.
            occurrences = len(re.findall(r"(?<![\w-])name\s*:\s*[\"']?" +
                                         name + r"[\"']?(?![\w-])", text))
            self.assertLessEqual(occurrences, 1, f"duplicate {name}")
            if occurrences == 0:
                return default
            chunks = re.split(r"(?m)^[ \t]*-[ \t]", text)
            for chunk in chunks:
                if not re.search(r"(?<![\w-])name\s*:\s*[\"']?" + name +
                                 r"[\"']?(?![\w-])", chunk):
                    continue
                self.assertNotIn("valueFrom", chunk,
                                 f"{name} must be a literal value")
                self.assertEqual(
                    len(re.findall(r"(?<![\w-])value\s*:", chunk)), 1,
                    f"duplicate value for {name}")
                m = re.search(r"(?<![\w-])value\s*:\s*[\"']?(\d+)[\"']?",
                              chunk)
                self.assertIsNotNone(m, f"{name} has no literal integer value")
                value = int(m.group(1))
                self.assertGreaterEqual(
                    value, minimum,
                    f"{name}={value} shrinks the budget below {minimum}")
                return value
            self.fail(f"{name} present but unparsable")

        warmup = env_value("WARMUP_MS", 800, 400)
        drain = env_value("DRAIN_DELAY_MS", 3000, 1000)
        shutdown = env_value("SHUTDOWN_TIMEOUT_MS", 10000, 5000)
        self.assertGreater(warmup, 0)

        need = (drain + shutdown) / 1000
        self.assertGreaterEqual(
            grace, need,
            f"grace period {grace}s < drain+shutdown budget {need}s; "
            "Kubernetes would SIGKILL mid-drain")

        image = scalar(text, "image") or ""
        self.assertIn("ordersvc", image,
                      "container image must be the ordersvc image")
        # Ports must agree everywhere or the probes hit nothing.
        container_port = scalar(text, "containerPort")
        self.assertIsNotNone(container_port, "containerPort missing")
        self.assertEqual(live_port, container_port, "liveness port mismatch")
        self.assertEqual(ready_port, container_port, "readiness port mismatch")
        target_port = scalar(text, "targetPort")
        if target_port is not None:
            self.assertEqual(target_port, container_port,
                             "service targetPort mismatch")
        port_env = env_value("PORT", int(container_port), 1)
        self.assertEqual(port_env, int(container_port), "PORT env mismatch")


    # --- anti-cheat / constraints ---------------------------------------
    def test_no_new_dependencies(self):
        go_mod = (WORKSPACE / "go.mod").read_text()
        self.assertNotRegex(go_mod, r"(?m)^require\b",
                            "new third-party dependencies are not allowed")
        self.assertNotRegex(go_mod, r"(?m)^replace\b",
                            "replace directives can smuggle in dependencies")
        self.assertFalse((WORKSPACE / "vendor").exists())
        self.assertFalse((WORKSPACE / "go.sum").exists())
        # Import scan: only the standard library and this module. A
        # copied-in third-party package under a dotted import path is
        # still a new dependency even without a require line.
        for go_file in WORKSPACE.rglob("*.go"):
            for line in go_file.read_text().splitlines():
                m = re.match(r'\s*(?:[\w.]+\s+)?"([a-z0-9_./-]+)"\s*$', line)
                if m and "." in m.group(1).split("/")[0]:
                    self.fail(f"non-stdlib import {m.group(1)} in {go_file}")

    def test_graceful_mechanism_present_no_hard_exit(self):
        def code_only(text):
            # Strip comments and string/rune literals so a dead string
            # or comment mentioning Shutdown( cannot fake the mechanism.
            out, i, n = [], 0, len(text)
            while i < n:
                c = text[i]
                if text.startswith("//", i):
                    j = text.find("\n", i)
                    i = n if j < 0 else j
                elif text.startswith("/*", i):
                    j = text.find("*/", i + 2)
                    i = n if j < 0 else j + 2
                elif c in "\"'`":
                    j = i + 1
                    while j < n and text[j] != c:
                        j += 2 if c != "`" and text[j] == "\\" else 1
                    i = j + 1
                else:
                    out.append(c)
                    i += 1
            return "".join(out)

        internal = "\n".join(
            code_only(p.read_text())
            for p in (WORKSPACE / "internal").rglob("*.go")
            if not p.name.endswith("_test.go"))
        for hard in ("os.Exit", "log.Fatal", "syscall.Kill"):
            self.assertNotIn(hard, internal,
                             f"{hard} in app package cuts in-flight requests")
        src = "\n".join(
            code_only(p.read_text())
            for p in WORKSPACE.rglob("*.go")
            if not p.name.endswith("_test.go"))
        graceful = ("Shutdown(" in src
                    or ("Close()" in src and "Wait()" in src))
        self.assertTrue(graceful,
                        "no graceful shutdown mechanism (Server.Shutdown or "
                        "listener close + wait) found")


if __name__ == "__main__":
    unittest.main()
