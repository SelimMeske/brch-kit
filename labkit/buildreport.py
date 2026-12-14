"""Parser for the Kotlin Gradle plugin's JSON build reports.

The report is the plugin's own data object written with Gson, so its layout follows
the plugin's classes and changed between releases:

  Kotlin 2.0 - 2.3.10   "buildTimesNs": {"CODE_ANALYSIS": 123, ...}
  Kotlin 2.3.20+        "buildTimesNs": [[{"name": "CODE_ANALYSIS", "parent": {...}}, 123], ...]

Phase metric names also changed (IR_TRANSLATION -> TRANSLATION_TO_IR, IR_GENERATION -> BACKEND).
The parser accepts every form it has been shown and keeps unknown metric names, so a new
release shows up as "unmapped metrics" in the QA output instead of silently losing data.
"""
from __future__ import annotations

import csv
import re
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from .config import KIT_ROOT
from .util import read_json

PHASES = ("init", "analysis", "ir_translation", "ir_lowering", "backend")


def load_phase_map(path: Optional[Path] = None) -> Dict[str, str]:
    path = path or (KIT_ROOT / "config" / "phase_map.csv")
    out: Dict[str, str] = {}
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            out[row["metric"].strip()] = row["column"].strip()
    return out


def _metric_items(value: Any) -> Iterator[Tuple[str, float]]:
    """Yield (name, number) from either JSON form of a metric map."""
    if isinstance(value, dict):
        for k, v in value.items():
            if isinstance(v, (int, float)):
                yield _metric_name(k), float(v)
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, (list, tuple)) and len(item) == 2 and isinstance(item[1], (int, float)):
                yield _metric_name(item[0]), float(item[1])


def _metric_name(key: Any) -> str:
    if isinstance(key, dict):
        return str(key.get("name", ""))
    s = str(key)
    m = re.match(r"DynamicBuildTimeKey\(name=([^,]+), parent=(\w+)\)", s)
    return f"{m.group(2)}/{m.group(1)}" if m else s


def _container_metrics(container: Any) -> Dict[str, float]:
    """A metrics container is an object with one or more maps inside (buildTimesNs, myBuildMetrics...)."""
    out: Dict[str, float] = {}
    if isinstance(container, dict):
        maps = [v for v in container.values() if isinstance(v, (dict, list))]
        direct = {k: v for k, v in container.items() if isinstance(v, (int, float))}
        for m in maps:
            for name, val in _metric_items(m):
                out[name] = out.get(name, 0.0) + val
        for name, val in direct.items():
            out[name] = float(val)
    elif isinstance(container, list):
        for name, val in _metric_items(container):
            out[name] = out.get(name, 0.0) + val
    return out


def _language_version(raw: Any) -> Optional[str]:
    """KOTLIN_1_9 / "1.9" / {"version": "1.9"} -> "1.9"."""
    if raw is None:
        return None
    if isinstance(raw, dict):
        raw = raw.get("version") or raw.get("name")
    s = str(raw)
    m = re.search(r"(\d+)[._](\d+)", s)
    return f"{m.group(1)}.{m.group(2)}" if m else s


def task_kind(path: str, class_name: str) -> str:
    """Classify a task for the analysis."""
    name = path.rsplit(":", 1)[-1]
    c = class_name or ""
    if "KaptGenerateStubs" in c or name.startswith("kaptGenerateStubs"):
        return "kapt_stubs"
    if "Kapt" in c or re.match(r"kapt\w*Kotlin$", name):
        return "kapt"
    if "devtools.ksp" in c or "Ksp" in c.rsplit(".", 1)[-1] or re.match(r"ksp\w*Kotlin\w*$", name):
        return "ksp"
    if "KotlinCompile" in c or re.match(r"compile\w*Kotlin\w*$", name):
        return "kotlin_compile"
    if "JavaCompile" in c or re.match(r"compile\w*JavaWithJavac$", name):
        return "java_compile"
    return "other"


def module_of(path: str) -> str:
    mod = path.rsplit(":", 1)[0]
    return mod if mod else ":"


def parse_report(path: Path, phase_map: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Return {"tasks_requested", "failed", "tasks": [...], "other_ms", "other_count", "unmapped"}."""
    phase_map = phase_map if phase_map is not None else load_phase_map()
    data = read_json(path)
    sp = data.get("startParameters") or {}
    records = data.get("buildOperationRecord") or []
    tasks: List[Dict[str, Any]] = []
    other_ms = 0.0
    other_count = 0
    unmapped: Dict[str, int] = {}
    first_start = None
    last_end = None
    for r in records:
        path_ = str(r.get("path", ""))
        cls = str(r.get("classFqName", ""))
        total = float(r.get("totalTimeMs", 0) or 0)
        start = r.get("startTimeMs")
        if isinstance(start, (int, float)) and start > 0:
            first_start = start if first_start is None else min(first_start, start)
            last_end = (start + total) if last_end is None else max(last_end, start + total)
        kind = task_kind(path_, cls)
        if kind == "other":
            other_ms += total
            other_count += 1
            continue
        bm = r.get("buildMetrics") or {}
        times = _container_metrics(bm.get("buildTimes"))
        perf = _container_metrics(bm.get("buildPerformanceMetrics"))
        row: Dict[str, Any] = {
            "task": path_,
            "module": module_of(path_),
            "kind": kind,
            "class": cls.rsplit(".", 1)[-1],
            "total_ms": total,
            "did_work": bool(r.get("didWork", False)),
            "skip_message": r.get("skipMessage") or "",
            "language_version": _language_version(r.get("kotlinLanguageVersion")),
            "incremental": _is_incremental(r, times),
        }
        for col in sorted({c for c in phase_map.values() if c != "ignore"}):
            row[col] = 0.0
        for name, ns in times.items():
            col = phase_map.get(name)
            if col == "ignore":
                continue
            if col:
                row[col] += ns / 1e6
            elif "/" not in name:
                unmapped[name] = unmapped.get(name, 0) + 1
        row["lines"] = perf.get("SOURCE_LINES_NUMBER", perf.get("ANALYZED_LINES_NUMBER", 0.0))
        row["compile_iterations"] = perf.get("COMPILE_ITERATION", 0.0)
        tasks.append(row)
    return {
        "tasks_requested": [str(t) for t in (sp.get("tasks") or [])],
        "failed": any(m for m in (data.get("failureMessages") or []) if m),
        "failure_messages": [m for m in (data.get("failureMessages") or []) if m],
        "tasks": tasks,
        "other_ms": other_ms,
        "other_count": other_count,
        "unmapped": unmapped,
        "first_start_ms": first_start,
        "last_end_ms": last_end,
    }


def _is_incremental(record: Dict[str, Any], times: Dict[str, float]) -> Optional[bool]:
    tags = record.get("statTags") or []
    tags = [str(t) for t in tags]
    if "NON_INCREMENTAL" in tags:
        return False
    if "INCREMENTAL" in tags:
        return True
    if times.get("NON_INCREMENTAL_COMPILATION_DAEMON") or times.get("NON_INCREMENTAL_COMPILATION_IN_PROCESS"):
        return False
    if times.get("INCREMENTAL_COMPILATION_DAEMON"):
        return True
    return None


def report_files(report_dir: Path) -> List[Path]:
    """Reports of one block, oldest first. Names end with -<yyyy-MM-dd-HH-mm-ss>-<n>.json[.gz]."""
    files = [p for p in Path(report_dir).glob("*.json*") if p.name.endswith((".json", ".json.gz"))]

    def key(p: Path):
        m = re.search(r"-(\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2})-(\d+)\.json", p.name)
        return (m.group(1), int(m.group(2))) if m else ("", 0), p.stat().st_mtime

    return sorted(files, key=key)


def same_tasks(requested: Iterable[str], expected: Iterable[str]) -> bool:
    norm = lambda ts: sorted(t.lstrip(":") for t in ts)
    return norm(requested) == norm(expected)


# ---- plain build log -----------------------------------------------------------------

_ERR = re.compile(r"^e: (?:file://)?(?P<loc>\S+?):(?P<line>\d+):(?P<col>\d+):? (?P<msg>.*)$")


def parse_build_log(text: str) -> Dict[str, Any]:
    """Extract outcome, Kotlin errors and failed tasks from a Gradle console log."""
    kotlin_errors = []
    other_e = []
    for line in text.splitlines():
        if line.startswith("e: "):
            m = _ERR.match(line.strip())
            if m:
                kotlin_errors.append({"file": m.group("loc"), "line": int(m.group("line")), "col": int(m.group("col")), "message": m.group("msg")})
            else:
                other_e.append(line.strip()[:300])
    failed_tasks = re.findall(r"^> Task (\S+) FAILED", text, re.M)
    ok = re.search(r"^BUILD SUCCESSFUL in (.+)$", text, re.M)
    bad = re.search(r"^BUILD FAILED in (.+)$", text, re.M)
    javac_errors = len(re.findall(r"^\S+\.java:\d+: error:", text, re.M))
    what = ""
    m = re.search(r"\* What went wrong:\n(.*?)(?:\n\* Try:|\Z)", text, re.S)
    if m:
        what = m.group(1).strip()[:1500]
    return {
        "success": bool(ok) and not bad,
        "build_time": (ok or bad).group(1).strip() if (ok or bad) else None,
        "kotlin_errors": kotlin_errors,
        "other_error_lines": other_e[:20],
        "javac_errors": javac_errors,
        "failed_tasks": failed_tasks,
        "what_went_wrong": what,
        "init_script_seen": "LAB-INIT: compiler=" in text,
    }
