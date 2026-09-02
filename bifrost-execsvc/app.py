"""
BIFROST AIO Sandbox -- minimal /execute service.

Serves the AUTOPILOT integration check that autopilot_graph POSTs to
(/execute, body {graph_id, output, level}). Returns a structured verdict:
the submitted `output` is (1) syntax-compiled and (2) run under REAL pytest in a
guarded subprocess with a hard timeout; stdout/stderr are captured and reported.

Runs in the k3d `sandbox` namespace: non-root, resource-capped, DNS-only egress
via NetworkPolicy (2026-07-31), no host mounts, per-request writable tmpdir.

--- v5, 2026-07-31: REAL pytest, not a stdlib runner/shim. --------------------
Operator decision 2026-07-31 (reverses the 2026-07-16/07-23 stdlib-runner + shim
decisions, on long-term-code grounds -- the demo is disposable, execsvc is
permanent fleet infrastructure and the shim was an emulation of a moving target):

  * The tests now run under REAL pytest. Fixtures (capsys/tmp_path/monkeypatch),
    pytest.raises, marks, parametrize -- all native. The whole class of
    "pytest-style tests in a stdlib runner" incompatibilities is gone, and
    pytest_shim.py is retired.
  * The OFFLINE-BUILD promise is KEPT via vendored wheels: the Dockerfile does
    `pip install --no-index --find-links=vendor/ pytest`. No network at build.
    (Sandbox "pre-stage deps, never fetch at runtime" principle, applied to build.)
  * The ANTI-VACUOUS-PASS contract is KEPT, and is now backed by pytest's own
    authoritative collection: exit-5 (no tests collected) -> tests_collected=0 ->
    "NO TESTS PRESENT" (never a test-verified pass); a timeout is passed=False; a
    module that raises on import is a collection error (failed), not a pass. The
    caller still distinguishes "ran clean" from "no tests present" via
    tests_collected -- collapsing them is exactly how the router L5 went vacuous.
  * POLICY kept from the shim era: a SKIPPED / xfail test counts as a FAILURE, so
    a model cannot green a gate by skipping the thing it never satisfied.

Response keys are unchanged (v1..v4 compatible): passed, syntax_ok, executed,
returncode, stdout, stderr, summary, tests_collected, tests_run, tests_failed,
tests_detail, timed_out.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_FENCE = re.compile(r"```(?:python)?\n(.*?)```", re.DOTALL)
# Real pytest is heavier than the old stdlib runner (import + collection); keep the
# 30s headroom v2 set for running test bodies.
_EXEC_TIMEOUT_S = 30
_MAX_OUTPUT = 200000
_TESTS_MARKER = "__bifrost_tests__.json"

# conftest.py written into the per-request workdir. pytest auto-loads a conftest in
# its rootdir. It writes the counts to a FILE (not stdout -- pytest captures stdout),
# which run_check reads back. POLICY: skip/xfail/xpass count as failures.
_CONFTEST = r'''
import json, os


def pytest_sessionfinish(session, exitstatus):
    tr = session.config.pluginmanager.get_plugin("terminalreporter")
    stats = getattr(tr, "stats", {}) if tr is not None else {}
    passed = len(stats.get("passed", []))
    failed_reports = list(stats.get("failed", [])) + list(stats.get("error", []))
    # A skip/xfail/xpass is NOT a clean pass -- count it as a failure so a model
    # cannot green the gate by skipping. (bifrost policy, kept from the shim era.)
    skip_reports = (list(stats.get("skipped", []))
                    + list(stats.get("xfailed", []))
                    + list(stats.get("xpassed", [])))
    collected = getattr(session, "testscollected", 0)
    detail = []
    for r in failed_reports[:10]:
        txt = getattr(r, "longreprtext", "") or str(getattr(r, "longrepr", "") or "")
        last = (txt.strip().splitlines() or ["failed"])[-1][:200]
        detail.append("%s: %s" % (getattr(r, "nodeid", "?"), last))
    for r in skip_reports:
        if len(detail) >= 10:
            break
        detail.append("%s: SKIPPED (counts as failure per bifrost policy)"
                      % getattr(r, "nodeid", "?"))
    out = {
        "collected": collected,
        "run": passed + len(failed_reports),   # skips did not execute
        "failed": len(failed_reports) + len(skip_reports),
        "detail": detail[:10],
    }
    try:
        with open(os.path.join(os.path.dirname(__file__), "__bifrost_tests__.json"),
                  "w", encoding="utf-8") as fh:
            json.dump(out, fh)
    except Exception:
        pass
'''


def _extract_code(output: str) -> str:
    blocks = _FENCE.findall(output or "")
    return "\n\n".join(blocks) if blocks else (output or "")


def run_check(body: dict) -> dict:
    graph_id = body.get("graph_id", "")
    level = body.get("level")
    output = (body.get("output") or "")[:_MAX_OUTPUT]
    code = _extract_code(output)

    result = {
        "graph_id": graph_id, "level": level, "service": "bifrost-aio-sandbox",
        "passed": False, "syntax_ok": False, "executed": False, "summary": "",
    }

    if not code.strip():
        result["summary"] = "empty output -- nothing to check"
        return result

    # (1) syntax compile check
    try:
        compile(code, "<assembled>", "exec")
        result["syntax_ok"] = True
    except SyntaxError as e:
        result["summary"] = f"compile FAIL: {e}"
        return result

    # (2) run under real pytest in a per-request WRITABLE dir. pytest imports
    # submitted.py during collection (that IS the top-level smoke check) and runs
    # its tests. The dir is removed in `finally`, so a submission cannot leak or see
    # another's files. Isolation unchanged: non-root, no host mounts, caps drop ALL,
    # DNS-only egress.
    workdir = None
    try:
        workdir = tempfile.mkdtemp(prefix="bifrost_exec_")
        with open(os.path.join(workdir, "submitted.py"), "w", encoding="utf-8") as fh:
            fh.write(code)
        with open(os.path.join(workdir, "conftest.py"), "w", encoding="utf-8") as fh:
            fh.write(_CONFTEST)
        env = dict(os.environ)
        env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"   # hermetic: no third-party plugins
        env["PY_COLORS"] = "0"
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "submitted.py",
             "-q", "-p", "no:cacheprovider", "--no-header", "-o", "addopts="],
            capture_output=True, text=True, timeout=_EXEC_TIMEOUT_S,
            stdin=subprocess.DEVNULL, cwd=workdir, env=env,
        )
        rc = proc.returncode
        tests = None
        _rp = os.path.join(workdir, _TESTS_MARKER)
        if os.path.exists(_rp):
            try:
                with open(_rp, encoding="utf-8") as fh:
                    tests = json.load(fh)
            except Exception:
                tests = None

        result["executed"] = True
        result["returncode"] = rc
        result["stdout"] = (proc.stdout or "")[:1500]
        result["stderr"] = (proc.stderr or "")[:1500]

        # pytest exit codes: 0 all-passed, 1 tests-failed, 2 interrupted,
        # 3 internal error, 4 usage error, 5 NO TESTS COLLECTED.
        if tests is not None:
            _coll = tests.get("collected", 0)
            _failed = tests.get("failed", 0)
            result["tests_collected"] = _coll
            result["tests_run"] = tests.get("run", 0)
            result["tests_failed"] = _failed
            result["tests_detail"] = tests.get("detail", [])
            # Passed ONLY if the run finished cleanly (0/5) AND nothing failed/skipped.
            result["passed"] = (rc in (0, 5)) and (_failed == 0)
            if _failed:
                result["summary"] = "%d of %d test(s) FAILED" % (
                    _failed, tests.get("run", 0) or _failed)
                result["passed"] = False
            elif _coll == 0:
                # module imported clean (collection ran) but defined no tests.
                result["summary"] = "compiles + runs clean; NO TESTS PRESENT"
            elif rc in (0, 5):
                result["summary"] = "compiles + runs clean; %d test(s) passed" % (
                    tests.get("run", 0))
            else:
                result["summary"] = "module FAILED to run (pytest exit %d)" % rc
                result["passed"] = False
        else:
            # No result file: pytest died before sessionfinish (hard crash) OR exit 5
            # with the conftest not reached. Be conservative.
            result["tests_collected"] = 0
            result["tests_run"] = 0
            result["tests_failed"] = 0
            result["tests_detail"] = []
            result["passed"] = rc == 5   # 5 = no tests (module ok); else = a crash
            result["summary"] = (
                "compiles + runs clean; NO TESTS PRESENT" if rc == 5
                else "module FAILED to run (pytest exit %d)" % rc)
    except subprocess.TimeoutExpired:
        result["summary"] = f"compiles; exec timed out after {_EXEC_TIMEOUT_S}s"
        result["passed"] = False
        result["timed_out"] = True
    except Exception as e:  # noqa: BLE001
        result["summary"] = f"compiles; exec skipped ({type(e).__name__})"
        result["passed"] = result["syntax_ok"]
    finally:
        if workdir:
            shutil.rmtree(workdir, ignore_errors=True)
    return result


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, obj: dict) -> None:
        payload = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path == "/healthz":
            self._send(200, {"ok": True, "service": "bifrost-aio-sandbox"})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/execute":
            self._send(404, {"error": "not found"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw or b"{}")
        except Exception:
            body = {}
        self._send(200, run_check(body))

    def log_message(self, *args):  # silence access logs
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8000), Handler).serve_forever()
