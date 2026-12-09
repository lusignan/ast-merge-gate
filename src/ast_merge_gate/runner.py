"""Isolated per-file test runner, safety gates, skip regression detector, and receipt writer."""
from __future__ import annotations

import ast
import contextlib
import ctypes
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from .ast_diff import (
    check_loc_delta_budget as check_loc_delta_budget,
)
from .ast_diff import (
    detect_test_integrity_exploits as detect_test_integrity_exploits,
)
from .config import MergeGateConfig, RuledFailingEntry, normalize_posix_rel, resolve_contained_path
from .selector import SelectionPlan
from .worktree import ephemeral_worktree

_PLAIN_TEST_RUNNER_CODE = r"""
import importlib.util
import inspect
import json
import sys
import traceback
import unittest
from pathlib import Path

rel_file = sys.argv[1]
path = Path(rel_file).resolve()
spec = importlib.util.spec_from_file_location("_ast_merge_gate_plain_mod", str(path))
if spec is None or spec.loader is None:
    print("__AST_MERGE_GATE_PLAIN_JSON__" + json.dumps({
        "passed": [], "failed": [], "errors": [f"{rel_file}::<import>"], "skipped": []
    }))
    raise SystemExit(1)

mod = importlib.util.module_from_spec(spec)
try:
    spec.loader.exec_module(mod)
except BaseException:
    traceback.print_exc()
    print("__AST_MERGE_GATE_PLAIN_JSON__" + json.dumps({
        "passed": [], "failed": [], "errors": [f"{rel_file}::<import>"], "skipped": []
    }))
    raise SystemExit(1)

passed, failed, errors, skipped = [], [], [], []

def _run_callable(node_id, fn):
    try:
        fn()
    except unittest.SkipTest:
        skipped.append(node_id)
    except AssertionError:
        traceback.print_exc()
        failed.append(node_id)
    except Exception:
        traceback.print_exc()
        errors.append(node_id)
    else:
        passed.append(node_id)

for name, obj in list(vars(mod).items()):
    if name.startswith("test_") and inspect.isfunction(obj) and getattr(obj, "__module__", "") == mod.__name__:
        _run_callable(f"{rel_file}::{name}", obj)
    elif (
        name.startswith("Test")
        and inspect.isclass(obj)
        and getattr(obj, "__module__", "") == mod.__name__
        and not issubclass(obj, unittest.TestCase)
    ):
        for mname, mobj in list(vars(obj).items()):
            if mname.startswith("test_") and callable(mobj):
                try:
                    inst = obj()
                except Exception:
                    traceback.print_exc()
                    errors.append(f"{rel_file}::{name}::{mname}")
                    continue
                _run_callable(f"{rel_file}::{name}::{mname}", getattr(inst, mname))

print("__AST_MERGE_GATE_PLAIN_JSON__" + json.dumps({
    "passed": passed, "failed": failed, "errors": errors, "skipped": skipped
}))
raise SystemExit(1 if (failed or errors) else 0)
""".strip()

_PYTEST_PROBE_CACHE: dict[str, bool] = {}

_DARWIN_RSS_RE = re.compile(r"^\s*(\d+)\s+maximum resident set size\s*$", re.MULTILINE)
_LINUX_RSS_RE = re.compile(r"^\s*Maximum resident set size \(kbytes\):\s*(\d+)\s*$", re.MULTILINE)
_DARWIN_TIME_HEADER_RE = re.compile(r"^\s*\d+\.\d+\s+real\s+\d+\.\d+\s+user\s+\d+\.\d+\s+sys\s*$", re.MULTILINE)
_LINUX_TIME_HEADER_RE = re.compile(r"^\s*Command being timed:", re.MULTILINE)

_UNITTEST_SINGLE_LINE_RE = re.compile(
    r"^([^\s(]+)\s+\(([^)]+)\)\s+\.\.\.\s+(ok|FAIL|ERROR|skipped.*|expected failure|unexpected success)\s*$"
)
_UNITTEST_HEADER_LINE_RE = re.compile(r"^([^\s(]+)\s+\(([^)]+)\)\s*$")
_UNITTEST_DOC_RESULT_RE = re.compile(
    r"^.*\s+\.\.\.\s+(ok|FAIL|ERROR|skipped.*|expected failure|unexpected success)\s*$"
)
_PYTEST_SUMMARY_RE = re.compile(r"^(FAILED|ERROR)\s+(\S+)")


@dataclass(frozen=True)
class TestFileResult:
    """Outcome of running a single isolated test file subprocess."""

    test_file: str
    returncode: int
    elapsed_s: float
    peak_rss_mib: float | None
    passed: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    timed_out: bool = False
    stdout: str = ""
    stderr: str = ""


@dataclass(frozen=True)
class GateRunReport:
    """Aggregate report returned by the merge-gate runner."""

    status: str  # "PASS", "FAIL", "REFUSED", "LIST"
    exit_code: int
    plan: SelectionPlan | None
    results: tuple[TestFileResult, ...] = ()
    failures: tuple[str, ...] = ()
    exempted_failures: tuple[str, ...] = ()
    discounted_failures: tuple[str, ...] = ()
    notices: tuple[str, ...] = ()
    new_skips: tuple[str, ...] = ()
    test_exploits: tuple[str, ...] = ()
    loc_delta_violation: str | None = None
    missing_always_run: tuple[str, ...] = ()
    refusal_reason: str = ""
    conflicts: tuple[str, ...] = ()
    elapsed_s: float = 0.0
    receipt_written: str | None = None
    head_sha: str = ""
    branch_sha: str = ""
    diff_sha256: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "exit_code": self.exit_code,
            "plan": self.plan.to_dict() if self.plan is not None else None,
            "results": [
                {
                    "test_file": r.test_file,
                    "returncode": r.returncode,
                    "elapsed_s": round(r.elapsed_s, 4),
                    "peak_rss_mib": round(r.peak_rss_mib, 2) if r.peak_rss_mib is not None else None,
                    "passed": list(r.passed),
                    "failed": list(r.failed),
                    "errors": list(r.errors),
                    "skipped": list(r.skipped),
                    "timed_out": r.timed_out,
                }
                for r in self.results
            ],
            "failures": list(self.failures),
            "exempted_failures": list(self.exempted_failures),
            "discounted_failures": list(self.discounted_failures),
            "notices": list(self.notices),
            "new_skips": list(self.new_skips),
            "test_exploits": list(self.test_exploits),
            "loc_delta_violation": self.loc_delta_violation,
            "missing_always_run": list(self.missing_always_run),
            "refusal_reason": self.refusal_reason,
            "conflicts": list(self.conflicts),
            "elapsed_s": round(self.elapsed_s, 4),
            "receipt_written": self.receipt_written,
            "head_sha": self.head_sha,
            "branch_sha": self.branch_sha,
            "diff_sha256": self.diff_sha256,
        }


def _process_cwd(pid: int) -> Path | None:
    """Resolve the current working directory of ``pid`` on Linux or macOS."""
    if sys.platform.startswith("linux"):
        try:
            return Path(os.readlink(f"/proc/{pid}/cwd")).resolve()
        except OSError:
            return None
    if sys.platform == "darwin":
        proc = subprocess.run(
            ["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode != 0:
            return None
        for line in proc.stdout.splitlines():
            if line.startswith("n") and len(line) > 1:
                try:
                    return Path(line[1:]).resolve()
                except OSError:
                    return None
    return None


_SELF_GATE_CMD_RE = re.compile(
    r"(?:(?:^|[/\\\s])ast-merge-gate(?:\.exe)?(?:\s|$)|-m\s+ast_merge_gate\b|merge_gate_hook\.py\b|-merge-gate-)"
)


def check_active_drivers(repo_root: Path, patterns: Sequence[str]) -> list[str]:
    """Return active process descriptions matching ``patterns`` tied to ``repo_root``."""
    if not patterns or os.name == "nt":
        return []
    compiled = [re.compile(p) for p in patterns]
    proc = subprocess.run(
        ["ps", "-axww", "-o", "pid=,command="],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        return []

    self_pid = os.getpid()
    resolved_root = repo_root.resolve()
    root_str = str(resolved_root)
    matches: list[str] = []

    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        if pid == self_pid:
            continue
        cmd = parts[1]
        if _SELF_GATE_CMD_RE.search(cmd) is not None:
            continue
        if not any(regex.search(cmd) is not None for regex in compiled):
            continue

        belongs = root_str in cmd
        if not belongs:
            cwd = _process_cwd(pid)
            if cwd is not None and (cwd == resolved_root or resolved_root in cwd.parents):
                belongs = True
        if belongs:
            matches.append(f"pid={pid}: {cmd[:180]}")

    return matches


def available_ram_gb() -> float:
    """Return currently available system RAM in GiB (macOS, Linux, Windows)."""
    if sys.platform == "darwin":
        proc = subprocess.run(
            ["vm_stat"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode != 0:
            return float("inf")
        out = proc.stdout
        page_size = 16384
        header_match = re.search(r"page size of (\d+) bytes", out)
        if header_match:
            page_size = int(header_match.group(1))
        total_pages = 0
        for label in ("Pages free", "Pages inactive", "Pages speculative", "Pages purgeable"):
            m = re.search(rf"^{re.escape(label)}:\s+(\d+)\.", out, re.MULTILINE)
            if m:
                total_pages += int(m.group(1))
        return (total_pages * page_size) / float(1024**3)

    if sys.platform.startswith("linux"):
        meminfo = Path("/proc/meminfo")
        if not meminfo.is_file():
            return float("inf")
        text = meminfo.read_text(encoding="utf-8", errors="replace")
        avail = re.search(r"^MemAvailable:\s+(\d+)\s+kB", text, re.MULTILINE)
        if avail:
            return int(avail.group(1)) / 1048576.0
        total_kb = 0
        for key in ("MemFree", "Buffers", "Cached"):
            m = re.search(rf"^{key}:\s+(\d+)\s+kB", text, re.MULTILINE)
            if m:
                total_kb += int(m.group(1))
        return total_kb / 1048576.0

    if os.name == "nt":
        class _MemoryStatusEx(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = _MemoryStatusEx()
        status.dwLength = ctypes.sizeof(_MemoryStatusEx)
        windll = getattr(ctypes, "windll", None)
        if windll is not None and windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return float(status.ullAvailPhys) / float(1024**3)

    return float("inf")


def discover_python_executable(repo_root: Path) -> str:
    """Locate the repository virtualenv Python interpreter, falling back to ``sys.executable``."""
    rel_bin = Path("Scripts/python.exe") if os.name == "nt" else Path("bin/python")
    for venv_dir in (".venv", "venv"):
        candidate = repo_root / venv_dir / rel_bin
        if candidate.is_file():
            return str(candidate)
    return sys.executable


def has_pytest(python_exe: str) -> bool:
    """Return True if ``pytest`` can be imported by ``python_exe``."""
    cached = _PYTEST_PROBE_CACHE.get(python_exe)
    if cached is not None:
        return cached
    proc = subprocess.run(
        [python_exe, "-c", "import pytest"],
        capture_output=True,
        check=False,
    )
    result = proc.returncode == 0
    _PYTEST_PROBE_CACHE[python_exe] = result
    return result


def build_test_env(work_dir: Path, cfg: MergeGateConfig) -> dict[str, str]:
    """Construct subprocess environment with ``work_dir/src`` shadowing editable installs."""
    env = os.environ.copy()
    env.update(cfg.test_env)
    prepend: list[str] = []
    src_dir = work_dir / "src"
    if src_dir.is_dir():
        prepend.append(str(src_dir))
    for raw_pp in cfg.pythonpaths:
        contained_pp = resolve_contained_path(work_dir, raw_pp)
        if contained_pp is not None and contained_pp[1].is_dir():
            pp_str = str(contained_pp[1])
            if pp_str not in prepend:
                prepend.append(pp_str)
    if str(work_dir) not in prepend:
        prepend.append(str(work_dir))
    existing = env.get("PYTHONPATH", "")
    if existing:
        prepend.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(prepend)
    return env


def _wrap_with_time(cmd: list[str]) -> tuple[list[str], str | None]:
    time_bin = Path("/usr/bin/time")
    if not time_bin.is_file():
        return cmd, None
    if sys.platform == "darwin":
        return [str(time_bin), "-l", *cmd], "darwin"
    if sys.platform.startswith("linux"):
        return [str(time_bin), "-v", *cmd], "linux"
    return cmd, None


def _extract_rss_and_strip_stderr(stderr: str, time_mode: str | None) -> tuple[float | None, str]:
    if time_mode == "darwin":
        rss_mib: float | None = None
        m = _DARWIN_RSS_RE.search(stderr)
        if m:
            rss_mib = int(m.group(1)) / (1024.0 * 1024.0)
        hdr = _DARWIN_TIME_HEADER_RE.search(stderr)
        cleaned = stderr[: hdr.start()].rstrip() if hdr else stderr
        return rss_mib, cleaned
    if time_mode == "linux":
        rss_mib = None
        m = _LINUX_RSS_RE.search(stderr)
        if m:
            rss_mib = int(m.group(1)) / 1024.0
        hdr = _LINUX_TIME_HEADER_RE.search(stderr)
        cleaned = stderr[: hdr.start()].rstrip() if hdr else stderr
        return rss_mib, cleaned
    return None, stderr


def _junit_testcase_node_id(rel_test_file: str, classname: str, tc_name: str) -> str:
    norm_file = normalize_posix_rel(rel_test_file)
    mod_dot = norm_file[:-3].replace("/", ".") if norm_file.endswith(".py") else norm_file.replace("/", ".")
    stem = PurePosixPath(norm_file).stem
    cls = classname.strip()

    if not cls or cls in (mod_dot, stem):
        return f"{norm_file}::{tc_name}"
    if cls.startswith(mod_dot + "."):
        suffix = cls[len(mod_dot) + 1 :].replace(".", "::")
        return f"{norm_file}::{suffix}::{tc_name}"
    marker = f".{stem}."
    if marker in cls:
        suffix = cls.split(marker, 1)[1].replace(".", "::")
        return f"{norm_file}::{suffix}::{tc_name}"
    if cls.startswith(stem + "."):
        suffix = cls[len(stem) + 1 :].replace(".", "::")
        return f"{norm_file}::{suffix}::{tc_name}"
    return f"{norm_file}::{cls.replace('.', '::')}::{tc_name}"


def _parse_junit_xml(
    xml_path: Path,
    rel_test_file: str,
) -> tuple[list[str], list[str], list[str], list[str]]:
    passed: list[str] = []
    failed: list[str] = []
    errors: list[str] = []
    skipped: list[str] = []
    if not xml_path.is_file():
        return passed, failed, errors, skipped
    try:
        tree = ET.parse(xml_path)
    except ET.ParseError:
        return passed, failed, errors, skipped

    norm_file = normalize_posix_rel(rel_test_file)
    for tc in tree.getroot().iter("testcase"):
        tc_name = tc.attrib.get("name", "").strip()
        classname = tc.attrib.get("classname", "").strip()
        if not tc_name:
            continue
        if tc.find("skipped") is not None:
            skipped.append(_junit_testcase_node_id(norm_file, classname, tc_name))
        elif tc.find("failure") is not None:
            failed.append(_junit_testcase_node_id(norm_file, classname, tc_name))
        elif tc.find("error") is not None:
            if not classname:
                errors.append(f"{norm_file}::<collection>")
            else:
                errors.append(_junit_testcase_node_id(norm_file, classname, tc_name))
        else:
            passed.append(_junit_testcase_node_id(norm_file, classname, tc_name))
    return passed, failed, errors, skipped


def _parse_pytest_summary_fallback(
    stdout: str,
    rel_test_file: str,
) -> tuple[list[str], list[str]]:
    failed: list[str] = []
    errors: list[str] = []
    for line in stdout.splitlines():
        m = _PYTEST_SUMMARY_RE.match(line.strip())
        if not m:
            continue
        kind, node = m.group(1), m.group(2)
        if "::" in node:
            file_part, rest = node.split("::", 1)
            norm_node = f"{normalize_posix_rel(file_part)}::{rest}"
        else:
            norm_node = f"{normalize_posix_rel(rel_test_file)}::{node}"
        if kind == "FAILED":
            failed.append(norm_node)
        elif kind == "ERROR":
            errors.append(norm_node)
    return failed, errors


def _unittest_node_id(rel_test_file: str, test_name: str, paren: str) -> str:
    norm_file = normalize_posix_rel(rel_test_file)
    parts = [p for p in paren.strip().split(".") if p]
    if parts and parts[-1] == test_name:
        parts = parts[:-1]
    cls_name = parts[-1] if parts else ""
    if cls_name and cls_name != PurePosixPath(norm_file).stem:
        return f"{norm_file}::{cls_name}::{test_name}"
    return f"{norm_file}::{test_name}"


def _parse_unittest_verbose(
    stderr: str,
    rel_test_file: str,
) -> tuple[list[str], list[str], list[str], list[str], bool]:
    passed: list[str] = []
    failed: list[str] = []
    errors: list[str] = []
    skipped: list[str] = []
    lines = stderr.splitlines()
    pending_header: tuple[str, str] | None = None

    def _record(test_name: str, paren: str, outcome: str) -> None:
        node_id = _unittest_node_id(rel_test_file, test_name, paren)
        if outcome == "ok" or outcome == "expected failure":
            passed.append(node_id)
        elif outcome == "FAIL" or outcome == "unexpected success":
            failed.append(node_id)
        elif outcome == "ERROR":
            errors.append(node_id)
        elif outcome.startswith("skipped"):
            skipped.append(node_id)

    for line in lines:
        s = line.strip()
        m_single = _UNITTEST_SINGLE_LINE_RE.match(s)
        if m_single:
            pending_header = None
            _record(m_single.group(1), m_single.group(2), m_single.group(3))
            continue
        if pending_header is not None:
            m_doc = _UNITTEST_DOC_RESULT_RE.match(s)
            if m_doc:
                _record(pending_header[0], pending_header[1], m_doc.group(1))
                pending_header = None
                continue
        m_hdr = _UNITTEST_HEADER_LINE_RE.match(s)
        if m_hdr and not s.startswith(("ERROR:", "FAIL:", "Ran ")):
            pending_header = (m_hdr.group(1), m_hdr.group(2))
        elif s.startswith(("-----", "=====")):
            pending_header = None

    ran_zero = re.search(r"^Ran 0 tests\b", stderr, re.MULTILINE) is not None
    return passed, failed, errors, skipped, ran_zero


def _has_plain_test_definitions(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except (SyntaxError, ValueError):
        return False
    for stmt in tree.body:
        if isinstance(stmt, ast.FunctionDef) and stmt.name.startswith("test_"):
            return True
        if isinstance(stmt, ast.ClassDef) and stmt.name.startswith("Test"):
            for child in stmt.body:
                if isinstance(child, ast.FunctionDef) and child.name.startswith("test_"):
                    return True
    return False


def _run_plain_functions_subprocess(
    work_dir: Path,
    rel_test_file: str,
    python_exe: str,
    env: dict[str, str],
    timeout_s: int,
) -> TestFileResult:
    base_cmd = [python_exe, "-c", _PLAIN_TEST_RUNNER_CODE, rel_test_file]
    cmd, time_mode = _wrap_with_time(base_cmd)
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(work_dir),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return TestFileResult(
            test_file=rel_test_file,
            returncode=124,
            elapsed_s=time.monotonic() - t0,
            peak_rss_mib=None,
            errors=(f"{rel_test_file}::<timeout>",),
            timed_out=True,
            stdout=str(exc.stdout or ""),
            stderr=str(exc.stderr or ""),
        )
    elapsed = time.monotonic() - t0
    rss_mib, clean_stderr = _extract_rss_and_strip_stderr(proc.stderr, time_mode)

    passed: list[str] = []
    failed: list[str] = []
    errors: list[str] = []
    skipped: list[str] = []
    marker = "__AST_MERGE_GATE_PLAIN_JSON__"
    for line in proc.stdout.splitlines():
        if line.startswith(marker):
            payload = json.loads(line[len(marker) :])
            passed = list(payload.get("passed", []))
            failed = list(payload.get("failed", []))
            errors = list(payload.get("errors", []))
            skipped = list(payload.get("skipped", []))
            break

    if proc.returncode != 0 and not failed and not errors:
        errors.append(f"{rel_test_file}::<error>")

    return TestFileResult(
        test_file=rel_test_file,
        returncode=proc.returncode,
        elapsed_s=elapsed,
        peak_rss_mib=rss_mib,
        passed=tuple(passed),
        failed=tuple(failed),
        errors=tuple(errors),
        skipped=tuple(skipped),
        timed_out=False,
        stdout=proc.stdout,
        stderr=clean_stderr,
    )


def run_single_test_file(
    work_dir: Path,
    rel_test_file: str,
    cfg: MergeGateConfig,
    *,
    python_exe: str,
    use_pytest: bool,
) -> TestFileResult:
    """Execute one test file in an isolated subprocess and capture outcomes and peak RSS."""
    norm_file = normalize_posix_rel(rel_test_file)
    env = build_test_env(work_dir, cfg)
    timeout_s = cfg.per_file_timeout_seconds

    if use_pytest:
        with tempfile.TemporaryDirectory(prefix="ast_merge_gate_junit_") as tmp_dir:
            xml_path = Path(tmp_dir) / "report.xml"
            base_cmd = [
                python_exe,
                "-m",
                "pytest",
                "-q",
                "-r",
                "fEs",
                "-p",
                "no:cacheprovider",
                f"--junitxml={xml_path}",
                norm_file,
            ]
            cmd, time_mode = _wrap_with_time(base_cmd)
            t0 = time.monotonic()
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(work_dir),
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout_s,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                return TestFileResult(
                    test_file=norm_file,
                    returncode=124,
                    elapsed_s=time.monotonic() - t0,
                    peak_rss_mib=None,
                    errors=(f"{norm_file}::<timeout>",),
                    timed_out=True,
                    stdout=str(exc.stdout or ""),
                    stderr=str(exc.stderr or ""),
                )
            elapsed = time.monotonic() - t0
            rss_mib, clean_stderr = _extract_rss_and_strip_stderr(proc.stderr, time_mode)
            passed, failed, errors, skipped = _parse_junit_xml(xml_path, norm_file)

            if not failed and not errors:
                fb_failed, fb_errors = _parse_pytest_summary_fallback(proc.stdout, norm_file)
                failed.extend(fb_failed)
                errors.extend(fb_errors)

            if proc.returncode not in (0, 5) and not failed and not errors:
                errors.append(f"{norm_file}::<collection>")

            return TestFileResult(
                test_file=norm_file,
                returncode=proc.returncode,
                elapsed_s=elapsed,
                peak_rss_mib=rss_mib,
                passed=tuple(passed),
                failed=tuple(failed),
                errors=tuple(errors),
                skipped=tuple(skipped),
                timed_out=False,
                stdout=proc.stdout,
                stderr=clean_stderr,
            )

    base_cmd = [python_exe, "-m", "unittest", "-v", norm_file]
    cmd, time_mode = _wrap_with_time(base_cmd)
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(work_dir),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return TestFileResult(
            test_file=norm_file,
            returncode=124,
            elapsed_s=time.monotonic() - t0,
            peak_rss_mib=None,
            errors=(f"{norm_file}::<timeout>",),
            timed_out=True,
            stdout=str(exc.stdout or ""),
            stderr=str(exc.stderr or ""),
        )
    elapsed = time.monotonic() - t0
    rss_mib, clean_stderr = _extract_rss_and_strip_stderr(proc.stderr, time_mode)
    passed, failed, errors, skipped, ran_zero = _parse_unittest_verbose(clean_stderr, norm_file)

    if ran_zero and proc.returncode in (0, 5) and _has_plain_test_definitions(work_dir / norm_file):
        return _run_plain_functions_subprocess(work_dir, norm_file, python_exe, env, timeout_s)

    if proc.returncode not in (0, 5) and not failed and not errors:
        errors.append(f"{norm_file}::<error>")

    return TestFileResult(
        test_file=norm_file,
        returncode=proc.returncode,
        elapsed_s=elapsed,
        peak_rss_mib=rss_mib,
        passed=tuple(passed),
        failed=tuple(failed),
        errors=tuple(errors),
        skipped=tuple(skipped),
        timed_out=False,
        stdout=proc.stdout,
        stderr=clean_stderr,
    )


def _match_ruled_failing(
    node_id: str,
    ruled: Mapping[str, RuledFailingEntry],
) -> tuple[str, RuledFailingEntry] | None:
    if node_id in ruled:
        return node_id, ruled[node_id]
    parts = node_id.split("::")
    if len(parts) >= 3:
        short_id = f"{parts[0]}::{parts[-1]}"
        if short_id in ruled:
            return short_id, ruled[short_id]
    elif len(parts) == 2:
        for key, entry in ruled.items():
            k_parts = key.split("::")
            if len(k_parts) >= 3 and k_parts[0] == parts[0] and k_parts[-1] == parts[1]:
                return key, entry
    return None


def _parse_iso_date(raw: str) -> date | None:
    try:
        return datetime.strptime(raw.strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


def evaluate_ruled_failing(
    results: Sequence[TestFileResult],
    ruled_failing: Mapping[str, RuledFailingEntry],
    *,
    today_utc: date | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Classify failures/errors against expiring ``ruled_failing`` entries.

    Returns ``(unexempted_failures, exempted_failures, stale_notices)``.
    """
    today = today_utc if today_utc is not None else datetime.now(timezone.utc).date()
    unexempted: list[str] = []
    exempted: list[str] = []
    notices: list[str] = []
    seen_notices: set[str] = set()

    for res in results:
        if res.timed_out:
            unexempted.append(f"TIMEOUT: {res.test_file} exceeded {res.elapsed_s:.1f}s")
            continue

        for node in (*res.failed, *res.errors):
            matched = _match_ruled_failing(node, ruled_failing)
            if matched is None:
                unexempted.append(f"FAILED: {node}")
                continue
            key, entry = matched
            exp = _parse_iso_date(entry.expires_on)
            if exp is None or not entry.reason.strip() or exp < today:
                unexempted.append(
                    f"EXPIRED RULED_FAILING: {key} (expired_on={entry.expires_on}, reason={entry.reason})"
                )
            else:
                exempted.append(f"EXEMPTED RULED_FAILING: {key} (expires_on={entry.expires_on}, reason={entry.reason})")

        for passed_node in res.passed:
            matched = _match_ruled_failing(passed_node, ruled_failing)
            if matched is not None:
                key, _ = matched
                msg = f"STALE RULED_FAILING: {key} now passes; remove stale exemption from config"
                if msg not in seen_notices:
                    seen_notices.add(msg)
                    notices.append(msg)

    return unexempted, exempted, notices


def baseline_compare(
    repo_root: Path,
    results: Sequence[TestFileResult],
    unexempted_failures: Sequence[str],
    cfg: MergeGateConfig,
    *,
    baseline_ref: str,
    python_exe: str,
    use_pytest: bool,
    base_wt_path: Path | None = None,
    base_cache: dict[str, TestFileResult] | None = None,
) -> tuple[list[str], list[str]]:
    """Compare unexempted test failures against ``baseline_ref`` and discount pre-existing ones.

    Returns ``(remaining_failures, discounted_failures)``. Only ``FAILED: <node_id>``
    entries whose node ID also fails or errors on ``baseline_ref`` are discounted;
    timeouts, new skips, expired ``ruled_failing`` entries, missing ``always_run``
    paths, and newly added test files always fail closed.
    """
    if not any(item.startswith("FAILED: ") for item in unexempted_failures):
        return list(unexempted_failures), []

    node_to_file: dict[str, str] = {}
    for res in results:
        norm_tf = normalize_posix_rel(res.test_file)
        for node in (*res.failed, *res.errors):
            node_to_file[node] = norm_tf

    cache: dict[str, TestFileResult] = base_cache if base_cache is not None else {}
    ref_label = baseline_ref[:12]

    def _evaluate(wt_path: Path) -> tuple[list[str], list[str]]:
        remaining: list[str] = []
        discounted: list[str] = []
        for item in unexempted_failures:
            if not item.startswith("FAILED: "):
                remaining.append(item)
                continue
            node_id = item[len("FAILED: ") :]
            test_file = node_to_file.get(node_id) or normalize_posix_rel(node_id.split("::", 1)[0])
            contained = resolve_contained_path(wt_path, test_file)
            if contained is None or not contained[1].is_file():
                remaining.append(item)
                continue
            canon_test_file = contained[0]
            base_res = cache.get(canon_test_file)
            if base_res is None:
                base_res = run_single_test_file(
                    wt_path,
                    canon_test_file,
                    cfg,
                    python_exe=python_exe,
                    use_pytest=use_pytest,
                )
                cache[canon_test_file] = base_res
            base_bad = set(base_res.failed) | set(base_res.errors)
            base_passed = set(base_res.passed)
            if node_id in base_bad and node_id not in base_passed:
                discounted.append(f"DISCOUNTED BASE FAILURE: {node_id} (pre-existing on {ref_label})")
            else:
                remaining.append(item)
        return remaining, discounted

    if base_wt_path is not None:
        return _evaluate(base_wt_path)

    with ephemeral_worktree(
        repo_root,
        ref=baseline_ref,
        merge_branch=None,
        ignore_symlink_excludes=cfg.ignore_symlink_excludes,
    ) as base_wt:
        return _evaluate(base_wt.path)


def detect_new_skips(
    repo_root: Path,
    results: Sequence[TestFileResult],
    cfg: MergeGateConfig,
    *,
    baseline_ref: str,
    python_exe: str,
    use_pytest: bool,
    base_wt_path: Path | None = None,
    base_cache: dict[str, TestFileResult] | None = None,
) -> list[str]:
    """Compare skipped nodes against ``baseline_ref`` in a lazy detached worktree."""
    files_with_skips = [r for r in results if r.skipped]
    if not files_with_skips:
        return []

    cache: dict[str, TestFileResult] = base_cache if base_cache is not None else {}

    def _evaluate(wt_path: Path) -> list[str]:
        new_skips: list[str] = []
        for res in files_with_skips:
            contained = resolve_contained_path(wt_path, res.test_file)
            if contained is None or not contained[1].is_file():
                for node in res.skipped:
                    new_skips.append(f"NEW SKIP: {node}")
                continue
            norm_tf = contained[0]
            base_res = cache.get(norm_tf)
            if base_res is None:
                base_res = run_single_test_file(
                    wt_path,
                    norm_tf,
                    cfg,
                    python_exe=python_exe,
                    use_pytest=use_pytest,
                )
                cache[norm_tf] = base_res
            base_skipped = set(base_res.skipped)
            for node in res.skipped:
                if node not in base_skipped:
                    new_skips.append(f"NEW SKIP: {node}")
        return new_skips

    if base_wt_path is not None:
        return _evaluate(base_wt_path)

    with ephemeral_worktree(
        repo_root,
        ref=baseline_ref,
        merge_branch=None,
        ignore_symlink_excludes=cfg.ignore_symlink_excludes,
    ) as base_wt:
        return _evaluate(base_wt.path)


def execute_test_plan(
    work_dir: Path,
    repo_root: Path,
    plan: SelectionPlan,
    cfg: MergeGateConfig,
    *,
    jobs: int | None = None,
    baseline_ref: str = "HEAD",
    today_utc: date | None = None,
    force_unittest: bool = False,
) -> tuple[list[TestFileResult], list[str], list[str], list[str], list[str], list[str]]:
    """Run all selected tests in isolated subprocesses and evaluate skips, discounting, and ``ruled_failing``.

    Returns ``(results, failures, exempted, discounted, notices, new_skips)``.
    """
    python_exe = discover_python_executable(repo_root)
    use_pytest = False if force_unittest else has_pytest(python_exe)
    max_workers = max(1, jobs if jobs is not None else cfg.max_parallel_files)

    results_by_file: dict[str, TestFileResult] = {}
    if plan.selected:
        if max_workers == 1 or len(plan.selected) == 1:
            for tf in plan.selected:
                results_by_file[tf] = run_single_test_file(
                    work_dir,
                    tf,
                    cfg,
                    python_exe=python_exe,
                    use_pytest=use_pytest,
                )
        else:
            with ThreadPoolExecutor(max_workers=min(max_workers, len(plan.selected))) as pool:
                futures = {
                    pool.submit(
                        run_single_test_file,
                        work_dir,
                        tf,
                        cfg,
                        python_exe=python_exe,
                        use_pytest=use_pytest,
                    ): tf
                    for tf in plan.selected
                }
                for fut in as_completed(futures):
                    tf = futures[fut]
                    results_by_file[tf] = fut.result()

    ordered_results = [results_by_file[tf] for tf in plan.selected if tf in results_by_file]
    failures, exempted, notices = evaluate_ruled_failing(
        ordered_results,
        cfg.ruled_failing,
        today_utc=today_utc,
    )

    discounted: list[str] = []
    new_skips: list[str] = []
    need_discount = cfg.discount_base_failures and any(f.startswith("FAILED: ") for f in failures)
    need_skips = cfg.fail_on_new_skips and any(r.skipped for r in ordered_results)

    if need_discount or need_skips:
        base_cache: dict[str, TestFileResult] = {}
        with ephemeral_worktree(
            repo_root,
            ref=baseline_ref,
            merge_branch=None,
            ignore_symlink_excludes=cfg.ignore_symlink_excludes,
        ) as base_wt:
            if need_discount:
                failures, discounted = baseline_compare(
                    repo_root,
                    ordered_results,
                    failures,
                    cfg,
                    baseline_ref=baseline_ref,
                    python_exe=python_exe,
                    use_pytest=use_pytest,
                    base_wt_path=base_wt.path,
                    base_cache=base_cache,
                )
            if need_skips:
                new_skips = detect_new_skips(
                    repo_root,
                    ordered_results,
                    cfg,
                    baseline_ref=baseline_ref,
                    python_exe=python_exe,
                    use_pytest=use_pytest,
                    base_wt_path=base_wt.path,
                    base_cache=base_cache,
                )
                failures.extend(new_skips)

    if plan.has_semantic_source_changes:
        total_executed = sum(len(r.passed) + len(r.failed) for r in ordered_results)
        total_skipped = sum(len(r.skipped) for r in ordered_results)
        if not ordered_results or total_executed == 0:
            if total_skipped > 0:
                failures.append(
                    f"ZERO TESTS EXECUTED: semantic AST source changes detected but 0 non-skipped tests "
                    f"were executed ({total_skipped} skipped)"
                )
            else:
                failures.append(
                    "ZERO TESTS EXECUTED: semantic AST source changes detected but 0 tests were executed"
                )

    for missing in plan.missing_always_run:
        failures.append(f"MISSING ALWAYS_RUN: {missing}")

    if cfg.fail_on_test_exploits and plan.changed_files:
        failures.extend(
            detect_test_integrity_exploits(work_dir, baseline_ref, plan.changed_files, cfg=cfg)
        )

    if cfg.max_loc_delta is not None:
        loc_err = check_loc_delta_budget(
            work_dir,
            baseline_ref,
            plan.changed_files,
            cfg.max_loc_delta,
        )
        if loc_err is not None:
            failures.append(loc_err)

    return ordered_results, failures, exempted, discounted, notices, new_skips


def write_merge_receipt(
    repo_root: Path,
    cfg: MergeGateConfig,
    *,
    head_sha: str,
    branch_sha: str,
    diff_sha256: str,
    selected_tests: Sequence[str],
    elapsed_s: float,
) -> Path:
    """Atomically write the PASS merge receipt JSON file."""
    contained = resolve_contained_path(repo_root, cfg.receipt_path)
    if contained is None:
        raise ValueError(
            f"Refusing to write merge receipt outside repository root: {cfg.receipt_path!r}"
        )
    _, receipt_file = contained
    receipt_file.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "status": "PASS",
        "head_sha": head_sha,
        "branch_sha": branch_sha,
        "diff_sha256": diff_sha256,
        "selected_tests": list(selected_tests),
        "elapsed_s": round(elapsed_s, 4),
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(receipt_file.parent),
            prefix=".merge_gate_receipt_",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp_path), str(receipt_file))
    except BaseException:
        if tmp_path is not None and tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()
        raise
    return receipt_file
