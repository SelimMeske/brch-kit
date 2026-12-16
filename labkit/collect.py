"""Turn raw block folders into tidy CSV tables (data/tidy).

  blocks.csv       one row per block (what ran, when, machine state)
  builds.csv       one row per build: total time from Gradle Profiler, plus task and phase
                   times summed from the Kotlin build report of that build
  tasks.csv        one row per Kotlin-related task of every measured build (module level)
  comparisons.csv  which cfg is "old" and which is "new" for each project and comparison
  modules.csv      static characteristics of every module (from the working copies here)
  qa.csv           everything that looked wrong, so nothing is dropped silently
"""
from __future__ import annotations

import csv
import gzip
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import buildreport, modules, runner
from .config import COLD_SCENARIO, Lab
from .util import log, read_json, warn

PHASE_COLS = ["init_ms", "analysis_ms", "ir_translation_ms", "ir_lowering_ms", "backend_ms", "compiler_ms",
              "run_compilation_ms", "ic_dirty_set_ms", "ic_update_caches_ms", "ic_snapshot_ms"]

BLOCK_COLS = ["machine", "session", "block_id", "order", "project", "cfg", "wc", "compiler", "tool", "commit", "scenario",
              "position_in_cell", "warmups", "iterations", "status", "started", "ended", "seconds", "attempts", "gradle",
              "load_before", "load_after", "temp_before_c", "temp_after_c", "working_copy_was_clean", "wc_diff", "init_script", "cpu_model", "java_version"]
BUILD_COLS = ["build_id", "machine", "session", "block_id", "project", "cfg", "wc", "compiler", "tool", "scenario", "phase",
              "iteration", "total_ms", "report_matched", "lv_ok", "all_tasks_ms", "kotlin_compile_ms", "kotlin_tasks_run",
              "ksp_ms", "kapt_stubs_ms", "kapt_ms", "processing_ms", "java_compile_ms", "other_tasks_ms"] + PHASE_COLS
TASK_COLS = ["build_id", "machine", "session", "project", "cfg", "wc", "compiler", "tool", "scenario", "iteration", "task",
             "module", "kind", "total_ms", "did_work", "language_version", "incremental", "lines"] + PHASE_COLS
QA_COLS = ["machine", "session", "block_id", "severity", "issue", "detail"]


def _write_csv(path: Path, cols: List[str], rows: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({c: ("" if r.get(c) is None else r.get(c)) for c in cols})


def _first(xs: Optional[List[float]]) -> Optional[float]:
    return xs[0] if xs else None


def collect_block(lab: Lab, machine: str, session: str, bdir: Path, phase_map: Dict[str, str], session_meta: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    """Rows for one block. Cached next to the block, keyed by the block file's modification time."""
    status_file = bdir / "block.json"
    cache = bdir / "collected.json.gz"
    stamp = status_file.stat().st_mtime
    if cache.exists():
        try:
            with gzip.open(cache, "rt", encoding="utf-8") as f:
                c = json.load(f)
            if c.get("stamp") == stamp and c.get("version") == 5:
                return c["rows"]
        except (OSError, ValueError):
            pass
    b = read_json(status_file)
    att = (b.get("attempts") or [{}])[-1]
    info = b.get("machine_info") or session_meta.get("machine_info", {})
    block_row = {
        **{k: b.get(k) for k in ("order", "project", "cfg", "wc", "compiler", "tool", "commit", "scenario", "position_in_cell",
                                 "warmups", "iterations", "status", "started", "ended", "seconds", "gradle")},
        "machine": machine, "session": session, "block_id": b["id"], "attempts": len(b.get("attempts", [])),
        "load_before": _first((att.get("state_before") or {}).get("loadavg")),
        "load_after": _first((att.get("state_after") or {}).get("loadavg")),
        "temp_before_c": _first((att.get("state_before") or {}).get("temps_c")),
        "temp_after_c": _first((att.get("state_after") or {}).get("temps_c")),
        "working_copy_was_clean": att.get("working_copy_was_clean"),
        "wc_diff": (att.get("wc_diff_sha256") or "")[:12], "init_script": (att.get("init_script_sha256") or "")[:12],
        "cpu_model": info.get("cpu_model"), "java_version": info.get("java_version"),
    }
    out: Dict[str, List[Dict[str, Any]]] = {"blocks": [block_row], "builds": [], "tasks": [], "qa": []}

    def qa(sev: str, issue: str, detail: str = "") -> None:
        out["qa"].append({"machine": machine, "session": session, "block_id": b["id"], "severity": sev, "issue": issue, "detail": detail[:500]})

    if b.get("status") != "ok":
        qa("error", "block failed", (b.get("error_tail") or "")[-300:])
        return _store(cache, stamp, out)
    if len(b.get("attempts", [])) > 1:
        qa("info", "block needed a second attempt")
    if att.get("working_copy_was_clean") is False:
        qa("warn", "working copy had changed before the block and was rebuilt")
    left = (att.get("daemons_before") or {}).get("left") or []
    if left:
        qa("warn", "foreign daemons were alive when the block started", str(left))

    rows = runner.read_benchmark_csv(bdir / "profile-out" / "benchmark.csv")
    measured = [r for r in rows if r["phase"] == "MEASURE"]
    warm = [r for r in rows if r["phase"] == "WARM_UP"]

    # Kotlin build reports of the block: keep those of the measured task, oldest first.
    cfg_task = lab.pcfg(lab.find_cfg(b["project"], b["wc"]))["task"] if _known(lab, b) else None
    parsed = []
    for f in buildreport.report_files(bdir / "kotlin-reports"):
        try:
            rep = buildreport.parse_report(f, phase_map)
        except (ValueError, OSError) as e:
            qa("warn", "unreadable Kotlin build report", f"{f.name}: {e}")
            continue
        if cfg_task is None or buildreport.same_tasks(rep["tasks_requested"], [cfg_task]):
            parsed.append(rep)
    expected = len(warm) + len(measured)
    matched = len(parsed) >= len(measured) > 0
    if len(parsed) != expected:
        qa("warn" if matched else "error", "number of Kotlin build reports differs from the number of builds", f"{len(parsed)} reports, {expected} builds")
    by_iter: Dict[tuple, Dict[str, Any]] = {}
    if matched:
        tail = parsed[-len(measured):]
        for r, rep in zip(sorted(measured, key=lambda x: x["iteration"]), tail):
            by_iter[("MEASURE", r["iteration"])] = rep
        head = parsed[: len(parsed) - len(measured)]
        if len(head) == len(warm):
            for r, rep in zip(sorted(warm, key=lambda x: x["iteration"]), head):
                by_iter[("WARM_UP", r["iteration"])] = rep

    unmapped: Dict[str, int] = {}
    lv_bad = 0
    for r in rows:
        build_id = f"{machine}/{session}/{b['id']}/{r['phase']}/{r['iteration']}"
        row: Dict[str, Any] = {
            "build_id": build_id, "machine": machine, "session": session, "block_id": b["id"], "project": b["project"],
            "cfg": b["cfg"], "wc": b["wc"], "compiler": b["compiler"], "tool": b["tool"], "scenario": b["scenario"],
            "phase": r["phase"], "iteration": r["iteration"], "total_ms": round(r["ms"], 2), "report_matched": False,
        }
        rep = by_iter.get((r["phase"], r["iteration"]))
        if rep is not None:
            row["report_matched"] = True
            sums = {k: 0.0 for k in ("kotlin_compile", "ksp", "kapt_stubs", "kapt", "java_compile")}
            for c in PHASE_COLS:
                row[c] = 0.0
            run_count = 0
            lv_ok = True
            for t in rep["tasks"]:
                sums[t["kind"]] += t["total_ms"]
                if t["kind"] == "kotlin_compile":
                    if t["did_work"]:
                        run_count += 1
                        want_k1 = b["compiler"] == "k1"
                        lv = t["language_version"]
                        if lv is not None and ((lv == "1.9") != want_k1):
                            lv_ok = False
                    for c in PHASE_COLS:
                        row[c] += float(t.get(c, 0.0) or 0.0)
                elif t["kind"] == "kapt_stubs" and t["did_work"] and b["compiler"] == "k1":
                    # the stub task is a compiler run of its own; in the K1 variant it must be K1 too
                    if t["language_version"] is not None and t["language_version"] != "1.9":
                        lv_ok = False
            for k, v in rep["unmapped"].items():
                unmapped[k] = unmapped.get(k, 0) + v
            row.update(
                {
                    "lv_ok": lv_ok,
                    "kotlin_compile_ms": round(sums["kotlin_compile"], 1), "kotlin_tasks_run": run_count,
                    "ksp_ms": round(sums["ksp"], 1), "kapt_stubs_ms": round(sums["kapt_stubs"], 1), "kapt_ms": round(sums["kapt"], 1),
                    "processing_ms": round(sums["ksp"] + sums["kapt_stubs"] + sums["kapt"], 1),
                    "java_compile_ms": round(sums["java_compile"], 1), "other_tasks_ms": round(rep["other_ms"], 1),
                    "all_tasks_ms": round(sum(sums.values()) + rep["other_ms"], 1),
                }
            )
            for c in PHASE_COLS:
                row[c] = round(row[c], 2)
            if not lv_ok:
                lv_bad += 1
            if rep["failed"]:
                qa("error", "a build inside the block reported a failure", "; ".join(str(m) for m in rep["failure_messages"])[:300])
            if r["phase"] == "MEASURE":
                for t in rep["tasks"]:
                    if t["kind"] == "java_compile":
                        continue
                    out["tasks"].append(
                        {
                            "build_id": build_id, "machine": machine, "session": session, "project": b["project"], "cfg": b["cfg"],
                            "wc": b["wc"], "compiler": b["compiler"], "tool": b["tool"], "scenario": b["scenario"], "iteration": r["iteration"],
                            "task": t["task"], "module": t["module"], "kind": t["kind"], "total_ms": round(t["total_ms"], 1),
                            "did_work": int(t["did_work"]), "language_version": t["language_version"],
                            "incremental": "" if t["incremental"] is None else int(t["incremental"]), "lines": int(t.get("lines") or 0),
                            **{c: round(float(t.get(c, 0.0) or 0.0), 2) for c in PHASE_COLS},
                        }
                    )
        out["builds"].append(row)
    if lv_bad:
        qa("error", "compile tasks ran with the wrong language version", f"{lv_bad} build(s); the variant was not the intended compiler")
    if unmapped:
        qa("info", "metrics missing from config/phase_map.csv", ", ".join(sorted(unmapped)))
    return _store(cache, stamp, out)


def _known(lab: Lab, b: Dict[str, Any]) -> bool:
    try:
        lab.find_cfg(b["project"], b["wc"])
        return True
    except Exception:
        return False


def _store(cache: Path, stamp: float, rows: Dict[str, List[Dict[str, Any]]]) -> Dict[str, List[Dict[str, Any]]]:
    try:
        with gzip.open(cache, "wt", encoding="utf-8") as f:
            json.dump({"stamp": stamp, "version": 5, "rows": rows}, f)
    except OSError:
        pass
    return rows


def collect(lab: Lab, machines: Optional[List[str]] = None) -> Dict[str, int]:
    phase_map = buildreport.load_phase_map()
    raw_root = lab.data_dir / "raw"
    all_rows: Dict[str, List[Dict[str, Any]]] = {"blocks": [], "builds": [], "tasks": [], "qa": []}
    found = sorted(d.name for d in raw_root.glob("*") if d.is_dir()) if raw_root.exists() else []
    for machine in found:
        if machines and machine not in machines:
            continue
        for sdir in sorted((raw_root / machine).glob("session-*")):
            meta = read_json(sdir / "session.json", default={})
            n = 0
            for status_file in sorted(sdir.glob("blocks/*/block.json")):
                rows = collect_block(lab, machine, sdir.name, status_file.parent, phase_map, meta)
                for k in all_rows:
                    all_rows[k] += rows[k]
                n += 1
            log(f"{machine}/{sdir.name}: {n} blocks")
    # All blocks of one configuration on one machine must have built the same code with the same
    # init script. A difference means the kit's config or patches changed during the measurements.
    seen: Dict[Any, Dict[str, set]] = {}
    for b in all_rows["blocks"]:
        if b.get("status") != "ok":
            continue
        slot = seen.setdefault((b["machine"], b["project"], b["wc"]), {"wc_diff": set(), "init_script": set()})
        for k in ("wc_diff", "init_script"):
            if b.get(k):
                slot[k].add(b[k])
    for (machine, project, wc), slot in sorted(seen.items()):
        for k, what in (("wc_diff", "different code"), ("init_script", "different versions of the init script")):
            if len(slot[k]) > 1:
                all_rows["qa"].append({"machine": machine, "session": "", "block_id": "", "severity": "error",
                                       "issue": f"blocks of {project}/{wc} built {what}", "detail": ", ".join(sorted(slot[k]))})
    tidy = lab.tidy_dir
    _write_csv(tidy / "blocks.csv", BLOCK_COLS, all_rows["blocks"])
    _write_csv(tidy / "builds.csv", BUILD_COLS, all_rows["builds"])
    _write_csv(tidy / "tasks.csv", TASK_COLS, all_rows["tasks"])
    _write_csv(tidy / "qa.csv", QA_COLS, all_rows["qa"])

    comp_rows = []
    proj_rows = []
    for pid, p in lab.projects.items():
        if not p.get("enabled", True):
            continue
        for c in lab.comparisons(pid):
            comp_rows.append({"project": pid, "comparison": c["comparison"], "old_wc": c["old"].wc_name, "new_wc": c["new"].wc_name,
                              "commit": c["new"].commit, "cross_machine": int(bool(p.get("cross_machine")))})
        proj_rows.append({"project": pid, "name": p.get("name", pid), "tool": p["tool"], "commit": p["commit"], "k1k2_commit": p.get("k1k2_commit") or p["commit"],
                          "task": p["task"], "cross_machine": int(bool(p.get("cross_machine")))})
    _write_csv(tidy / "comparisons.csv", ["project", "comparison", "old_wc", "new_wc", "commit", "cross_machine"], comp_rows)
    _write_csv(tidy / "projects.csv", ["project", "name", "tool", "commit", "k1k2_commit", "task", "cross_machine"], proj_rows)

    mod_rows = []
    for pid in lab.projects:
        for cfg in lab.cfgs(pid):
            wc = lab.wc_path(cfg)
            if cfg.compiler != "k2" or cfg.converted or not (wc / ".git").exists():
                continue
            for r in modules.characteristics(wc):
                mod_rows.append({"project": pid, "wc": cfg.wc_name, "commit": cfg.commit, **r})
    mod_cols = ["project", "wc", "commit", "module", "kotlin_files", "java_files", "kotlin_lines", "java_lines",
                "compose_files", "compose_share", "processor_annotated_files", "android", "declares_ksp", "declares_kapt"]
    # Module facts need the working copies. Rows of projects that are not checked out on this
    # machine are kept from an earlier modules.csv (for example one copied from the server).
    fresh = {(r["project"], r["wc"]) for r in mod_rows}
    if (tidy / "modules.csv").exists():
        with open(tidy / "modules.csv", newline="", encoding="utf-8") as f:
            mod_rows += [r for r in csv.DictReader(f) if (r["project"], r["wc"]) not in fresh]
    if mod_rows:
        _write_csv(tidy / "modules.csv", mod_cols, mod_rows)
    else:
        warn("No working copies on this machine, so modules.csv was not written. Run ./lab collect on the server, or copy data/tidy/modules.csv from it.")
    errors = sum(1 for q in all_rows["qa"] if q["severity"] == "error")
    return {"blocks": len(all_rows["blocks"]), "builds": len(all_rows["builds"]), "task_rows": len(all_rows["tasks"]),
            "qa_errors": errors, "qa_notes": len(all_rows["qa"]) - errors}
