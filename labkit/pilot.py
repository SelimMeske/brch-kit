"""Second pilot round: verify every build configuration before the long run.

  verify    one online build per cfg through the project's own Gradle wrapper. Downloads all
            dependencies, shows compile errors in full, and checks in the Kotlin build report
            that the intended compiler and annotation-processing tool really ran.
  smoke     a few builds per scenario through the real measurement path (Gradle Profiler,
            offline, source-file changes). Gives the first timings.
  variance  full-length blocks for the cross-machine projects, repeated, to see how much
            builds vary and how many are needed.
  report    one Markdown file with everything, written to be sent back when something fails.
"""
from __future__ import annotations

import math
import re
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import buildreport, runner, workspace
from . import machine as mach
from .config import COLD_SCENARIO, Cfg, Lab
from .gradle import INIT_SCRIPT, gradle_args, gradlew_cmd, install_profiler
from .util import (fmt_duration, LabError, log, md_table, median, now_iso, read_json,
                   run_logged, sha256_file, sha256_text, tail_text, warn, write_json)


# ---- verify ---------------------------------------------------------------------------

def check_reports(lab: Lab, cfg: Cfg, report_dir: Path) -> Dict[str, Any]:
    """Compiler and processor checks from the Kotlin build report of one build."""
    p = lab.pcfg(cfg)
    phase_map = buildreport.load_phase_map()
    chosen = None
    for f in reversed(buildreport.report_files(report_dir)):
        rep = buildreport.parse_report(f, phase_map)
        if buildreport.same_tasks(rep["tasks_requested"], [p["task"]]) or chosen is None:
            chosen = rep
            if buildreport.same_tasks(rep["tasks_requested"], [p["task"]]):
                break
    if chosen is None:
        return {"report_found": False, "problems": ["no Kotlin build report was written"]}
    tasks = chosen["tasks"]
    all_compile = [t for t in tasks if t["kind"] == "kotlin_compile"]
    # A module without Kotlin sources still has a compile task; it does no work and the report
    # records no language version for it. Such tasks say nothing about the compiler in use.
    compile_tasks = [t for t in all_compile if t["did_work"] or t["language_version"]]
    no_source = len(all_compile) - len(compile_tasks)
    lvs = sorted({t["language_version"] or "?" for t in compile_tasks})
    kinds: Dict[str, int] = {}
    worked: Dict[str, int] = {}
    for t in tasks:
        kinds[t["kind"]] = kinds.get(t["kind"], 0) + 1
        if t["did_work"]:
            worked[t["kind"]] = worked.get(t["kind"], 0) + 1
    problems = []
    if not compile_tasks:
        problems.append("the report lists no Kotlin compile task")
    if cfg.compiler == "k1":
        wrong = [t["task"] for t in compile_tasks if t["language_version"] != "1.9"]
        if wrong:
            problems.append(f"K1 expected, but {len(wrong)} compile task(s) did not run with language version 1.9, e.g. {wrong[0]}")
    else:
        wrong = [t["task"] for t in compile_tasks if (t["language_version"] or "0").split(".")[0] < "2"]
        if wrong:
            problems.append(f"K2 expected, but {len(wrong)} compile task(s) ran with a language version below 2.0, e.g. {wrong[0]}")
    # The kapt stub task is a compiler run of its own. With K1 it must use language version 1.9
    # too; with K2 a project may keep the previous kapt, which is worth a note, not an error.
    stub_lvs = sorted({t["language_version"] for t in tasks if t["kind"] == "kapt_stubs" and t["did_work"] and t["language_version"]})
    notes = []
    if cfg.compiler == "k1" and any(v != "1.9" for v in stub_lvs):
        problems.append(f"K1 expected, but the kapt stub task ran with language version {', '.join(stub_lvs)}")
    if cfg.compiler != "k1" and any(v.split(".")[0] < "2" for v in stub_lvs):
        notes.append(f"the kapt stub task ran with language version {', '.join(stub_lvs)}: kapt uses the previous compiler here")
    has_ksp = worked.get("ksp", 0) > 0
    has_kapt = worked.get("kapt", 0) + worked.get("kapt_stubs", 0) > 0
    if cfg.tool == "ksp" and has_kapt:
        problems.append("KSP variant, but kapt tasks did work")
    if cfg.tool == "ksp" and not has_ksp:
        problems.append("KSP variant, but no KSP task did work")
    if cfg.tool == "kapt" and has_ksp:
        problems.append("kapt variant, but KSP tasks did work")
    if cfg.tool == "kapt" and not has_kapt:
        problems.append("kapt variant, but no kapt task did work")
    if cfg.tool == "none" and (has_ksp or has_kapt):
        problems.append("project is listed without annotation processing, but KSP or kapt tasks ran")
    return {
        "report_found": True,
        "compile_tasks": len(compile_tasks),
        "compile_tasks_without_sources": no_source,
        "language_versions": lvs,
        "stub_language_versions": stub_lvs,
        "notes": notes,
        "task_kinds": kinds,
        "task_kinds_did_work": worked,
        "kotlin_task_ms": round(sum(t["total_ms"] for t in compile_tasks)),
        "processing_task_ms": round(sum(t["total_ms"] for t in tasks if t["kind"] in ("ksp", "kapt", "kapt_stubs"))),
        "unmapped_metrics": sorted(chosen["unmapped"]),
        "problems": problems,
    }


def verify_key(lab: Lab, cfg: Cfg) -> str:
    """Fingerprint of what a verification build checks: the working copy's definition, the init
    script, the Gradle arguments and the task. A stored result counts only while this is unchanged."""
    p = lab.pcfg(cfg)
    args = gradle_args(lab, cfg, Path("REPORTS"), offline=False)
    return sha256_text("|".join([workspace.recipe_hash(lab, cfg), sha256_file(INIT_SCRIPT), " ".join(args), str(p["task"])]))


def _still_valid(lab: Lab, cfg: Cfg, r: Dict[str, Any]) -> bool:
    return (bool(r.get("built")) and not r.get("checks", {}).get("problems") and r.get("commit") == cfg.commit
            and r.get("verify_key") == verify_key(lab, cfg))


def verify_cfg(lab: Lab, cfg: Cfg, out_dir: Path, extra_args: Optional[List[str]] = None) -> Dict[str, Any]:
    """One online build of one cfg. Never raises for a failed build; the result says what happened."""
    vdir = out_dir / cfg.project / cfg.wc_name.replace("@", "_")
    if vdir.exists():
        shutil.rmtree(vdir)
    report_dir = vdir / "kotlin-reports"
    report_dir.mkdir(parents=True)
    result: Dict[str, Any] = {"project": cfg.project, "cfg": cfg.wc_name, "commit": cfg.commit, "when": now_iso(),
                              "verify_key": verify_key(lab, cfg)}
    try:
        # A working copy prepared without the common changes (a probe of the commit search) stays
        # that way; otherwise its fingerprint differs and prepare() would put the changes back.
        before = workspace.prepared_info(lab, cfg) or {}
        wc = workspace.prepare(lab, cfg, skip_common=bool(before.get("skip_common")))
        info = workspace.prepared_info(lab, cfg) or {}
        result["changed_lines_common"] = info.get("changed_lines_common")
        result["changed_lines_total"] = info.get("changed_lines_total")
        result["kotlin_version_declared"] = workspace.kotlin_version_at(lab, cfg.project, cfg.commit)
    except LabError as e:
        result.update({"prepared": False, "built": False, "error": str(e)})
        write_json(vdir / "verify.json", result)
        return result
    result["prepared"] = True
    p = lab.pcfg(cfg)
    mach.stop_daemons(kill=bool(lab.machine_cfg.get("dedicated", False)), wait_s=5)
    cmd = gradlew_cmd(lab, cfg, wc, report_dir, [p["task"]], ["--continue"] + (extra_args or []))
    log(f"verify {cfg.key}: {p['task']}")
    res = run_logged(cmd, vdir / "build.log", cwd=wc, env=lab.build_env(), timeout=float(lab.protocol.get("verify_timeout_minutes", 90)) * 60)
    parsed = buildreport.parse_build_log((vdir / "build.log").read_text(encoding="utf-8", errors="replace"))
    result.update(
        {
            "built": res["exit_code"] == 0 and parsed["success"],
            "seconds": res["seconds"],
            "timed_out": res["timed_out"],
            "kotlin_errors": parsed["kotlin_errors"],
            "javac_errors": parsed["javac_errors"],
            "failed_tasks": parsed["failed_tasks"],
            "what_went_wrong": parsed["what_went_wrong"],
            "init_script_seen": parsed["init_script_seen"],
            "log": str(vdir / "build.log"),
        }
    )
    result["checks"] = check_reports(lab, cfg, report_dir)
    # Files the build itself rewrote. A non-empty list means the project needs "volatile_paths".
    info = workspace.prepared_info(lab, cfg) or {}
    from .util import sha256_text
    if info.get("diff_sha256") != sha256_text(workspace.tracked_diff(wc, p.get("volatile_paths"))):
        result["tracked_files_changed_by_build"] = workspace.dirty_files(wc)[:30]
        try:
            workspace.prepare(lab, cfg, force=True, quiet=True, skip_common=bool(info.get("skip_common")))
        except LabError as e:
            result["restore_error"] = str(e)
    write_json(vdir / "verify.json", result)
    mark = "ok" if result["built"] and not result["checks"].get("problems") else "PROBLEM"
    log(f"   {mark}  {fmt_duration(res['seconds'])}" + ("" if mark == "ok" else f"  {len(parsed['kotlin_errors'])} Kotlin error(s)  {'; '.join(result['checks'].get('problems', []))}"))
    return result


def verify(lab: Lab, only_projects: Optional[List[str]] = None, only_cfg: Optional[str] = None, redo: bool = False,
           comparison: Optional[str] = None) -> List[Dict[str, Any]]:
    out_dir = lab.pilot_dir / "verify"
    results = []
    for pid in lab.selected_projects(only_projects):
        wanted = None
        if comparison:
            wanted = {c[side].wc_name for c in lab.comparisons(pid) if c["comparison"] == comparison for side in ("old", "new")}
        for cfg in lab.cfgs(pid):
            if only_cfg and only_cfg not in (cfg.name, cfg.wc_name):
                continue
            if wanted is not None and cfg.wc_name not in wanted:
                continue
            prev = out_dir / pid / cfg.wc_name.replace("@", "_") / "verify.json"
            if prev.exists() and not redo:
                r = read_json(prev)
                if _still_valid(lab, cfg, r):
                    results.append(r)
                    continue
            results.append(verify_cfg(lab, cfg, out_dir))
    return results


# ---- smoke and variance ---------------------------------------------------------------

def _verified_ok(lab: Lab, cfg: Cfg) -> bool:
    f = lab.pilot_dir / "verify" / cfg.project / cfg.wc_name.replace("@", "_") / "verify.json"
    if not f.exists():
        return False
    return _still_valid(lab, cfg, read_json(f))


def smoke(lab: Lab, only_projects: Optional[List[str]] = None, warmups: int = 1, measured: int = 2) -> List[Dict[str, Any]]:
    """Short blocks for every verified cfg and scenario, through the real measurement path."""
    install_profiler(lab)
    base = lab.pilot_dir / "smoke"
    blocks = runner.build_schedule(lab, 0, only_projects, None, None, warmups=warmups, measured=measured, seed_extra="smoke")
    results = []
    for b in blocks:
        cfg = lab.find_cfg(b["project"], b["wc"])
        if not _verified_ok(lab, cfg):
            continue
        results.append(runner.run_block(lab, base, b, attempts=1))
    return results


def variance(lab: Lab, only_projects: Optional[List[str]] = None, repetitions: int = 2, scenarios: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """Full-length blocks, repeated, for the projects that are measured on every machine."""
    install_profiler(lab)
    projects = only_projects or [pid for pid, p in lab.projects.items() if p.get("cross_machine")]
    scenarios = scenarios or ["clean", "abi"]
    results = []
    for rep in range(1, repetitions + 1):
        base = lab.pilot_dir / "variance" / f"rep-{rep}"
        blocks = runner.build_schedule(lab, 100 + rep, projects, scenarios, None, include_cold=False, seed_extra="variance")
        for b in blocks:
            cfg = lab.find_cfg(b["project"], b["wc"])
            if not _verified_ok(lab, cfg):
                continue
            results.append(runner.run_block(lab, base, b, attempts=1))
    return results


# ---- numbers for the report -----------------------------------------------------------

def _block_results(base: Path) -> List[Dict[str, Any]]:
    out = []
    for f in sorted(base.glob("**/blocks/*/block.json")):
        out.append(read_json(f))
    return out


def _measured(block_dir: Path) -> List[float]:
    rows = runner.read_benchmark_csv(block_dir / "profile-out" / "benchmark.csv")
    return [r["ms"] for r in rows if r["phase"] == "MEASURE"]


def variance_table(lab: Lab) -> List[Dict[str, Any]]:
    """Coefficient of variation within blocks and the builds needed for a given precision.

    For a ratio of two medians of n builds each, the standard error is about
    sqrt(2) * 1.2533 * CV / sqrt(n); the table solves this for a 95% half-width of 2%.
    """
    base = lab.pilot_dir / "variance"
    groups: Dict[tuple, List[List[float]]] = {}
    for f in sorted(base.glob("rep-*/blocks/*/block.json")):
        b = read_json(f)
        if b.get("status") != "ok":
            continue
        xs = _measured(f.parent)
        if len(xs) >= 3:
            groups.setdefault((b["project"], b["wc"], b["scenario"]), []).append(xs)
    rows = []
    for (pid, wc, sc), blocks in sorted(groups.items()):
        cvs = []
        meds = []
        for xs in blocks:
            m = sum(xs) / len(xs)
            sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))
            cvs.append(sd / m)
            meds.append(median(xs))
        cv = sum(cvs) / len(cvs)
        between = (max(meds) - min(meds)) / (sum(meds) / len(meds)) if len(meds) > 1 else None
        need = 2 * (1.96 * 1.2533 * cv / 0.02) ** 2
        rows.append(
            {"project": pid, "cfg": wc, "scenario": sc, "blocks": len(blocks), "median_s": round(sum(meds) / len(meds) / 1000, 1),
             "cv_within_pct": round(cv * 100, 1), "between_blocks_pct": None if between is None else round(between * 100, 1),
             "builds_for_2pct": int(math.ceil(need))}
        )
    return rows


def estimate(lab: Lab) -> Dict[str, Any]:
    """Expected duration of the main run on this machine, from smoke (or variance) medians."""
    med: Dict[tuple, float] = {}
    for base in (lab.pilot_dir / "smoke", lab.pilot_dir / "variance"):
        for b in _block_results(base):
            if b.get("status") == "ok":
                med[(b["project"], b["wc"], b["scenario"])] = b["median_ms"] / 1000.0
    proto = lab.protocol
    total = 0.0
    missing = 0
    per_session_blocks = runner.build_schedule(lab, 1)
    for b in per_session_blocks:
        key = (b["project"], b["wc"], b["scenario"])
        t = med.get(key)
        if t is None and b["scenario"] == COLD_SCENARIO:
            c = med.get((b["project"], b["wc"], "clean"))
            t = None if c is None else c + 30
        if t is None:
            missing += 1
            continue
        overhead = 25 + float(proto.get("cooldown_seconds", 10))
        clean_extra = 8 if b["scenario"] in ("clean", COLD_SCENARIO) else 0
        total += (b["warmups"] + b["iterations"]) * (t + clean_extra) + overhead
    sessions = int(proto["sessions"])
    return {
        "blocks_per_session": len(per_session_blocks),
        "blocks_without_timing": missing,
        "hours_per_session": round(total / 3600, 1),
        "hours_total": round(total * sessions / 3600, 1),
        "sessions": sessions,
    }


# ---- report ---------------------------------------------------------------------------

def write_report(lab: Lab) -> Path:
    pdir = lab.pilot_dir
    lines: List[str] = []
    info = mach.machine_info(lab.local.get("java_home"))
    lines += [f"# Pilot report: {lab.machine}", "", f"Written {now_iso()}.", ""]
    lines += ["## Machine", ""]
    lines += [f"- {info.get('cpu_model')}, {info.get('physical_cores') or info.get('cpu_count')} cores, {info.get('ram_gb')} GB RAM",
              f"- {info.get('os')}", f"- Java: {info.get('java_version') or 'not found'}", f"- Gradle Profiler {lab.protocol['profiler']['version']}", ""]
    notes = mach.tune_report()
    if notes:
        lines += ["Notes: " + "; ".join(notes) + ".", ""]

    current = {(pid, cfg.wc_name): cfg for pid in lab.selected_projects() for cfg in lab.cfgs(pid)}
    verify_results = []
    not_run = []
    for (pid, wc_name), cfg in current.items():
        f = pdir / "verify" / pid / wc_name.replace("@", "_") / "verify.json"
        r = read_json(f) if f.exists() else None
        if r is None or r.get("commit") != cfg.commit or r.get("verify_key") != verify_key(lab, cfg):
            # never built, or built before the configuration's definition last changed
            not_run.append(f"{pid}/{wc_name}")
        else:
            verify_results.append(r)
    lines += ["## Verification builds", ""]
    if not verify_results:
        lines += ["No verification build has run yet (`./lab pilot`).", ""]
    if not_run:
        lines += ["Not verified yet: " + ", ".join(not_run) + ".", ""]
    rows = []
    problems = []
    for r in verify_results:
        ch = r.get("checks", {})
        okay = r.get("built") and not ch.get("problems")
        rows.append([
            r["project"], r["cfg"], (r.get("commit") or "")[:8], r.get("kotlin_version_declared") or "",
            "yes" if r.get("built") else "NO",
            ", ".join(ch.get("language_versions", [])) + (f" ({ch.get('compile_tasks')} tasks)" if ch.get("compile_tasks") else ""),
            _tools(ch), len(r.get("kotlin_errors", [])), r.get("changed_lines_common", ""),
            fmt_duration(r["seconds"]) if r.get("seconds") else "", "ok" if okay else "PROBLEM",
        ])
        if not okay:
            problems.append(r)
    if rows:
        lines += [md_table(["Project", "Cfg", "Commit", "Kotlin", "Built", "Language version", "Processing tasks", "Kotlin errors", "Patched lines", "Time", "Result"], rows), ""]
        lines += ["\"Patched lines\" counts the changed lines that every variant of the project shares (the proposal allows about ten).", ""]
        noted = [(r, n) for r in verify_results for n in r.get("checks", {}).get("notes", [])]
        if noted:
            lines += ["Notes:", ""] + [f"- {r['project']} / {r['cfg']}: {n}" for r, n in noted] + [""]

    if problems:
        lines += ["## Problems", ""]
        for r in problems:
            lines += [f"### {r['project']} / {r['cfg']}", ""]
            if r.get("error"):
                lines += ["Preparation failed:", "", "```", r["error"], "```", ""]
                continue
            for pr in r.get("checks", {}).get("problems", []):
                lines.append(f"- Check: {pr}")
            if r.get("failed_tasks"):
                lines.append(f"- Failed tasks: {', '.join(r['failed_tasks'][:12])}")
            if r.get("javac_errors"):
                lines.append(f"- javac errors: {r['javac_errors']}")
            if not r.get("init_script_seen"):
                lines.append("- The lab init script did not print its line; it may not have been applied.")
            errs = r.get("kotlin_errors", [])
            if errs:
                lines += ["", f"Kotlin errors ({len(errs)}; a failed module hides errors in modules that depend on it):", "", "```"]
                for e in errs[:40]:
                    lines.append(f"{_short(e['file'], r['project'])}:{e['line']}:{e['col']} {e['message']}")
                lines += ["```"]
            if r.get("what_went_wrong") and not errs:
                lines += ["", "```", r["what_went_wrong"][:1500], "```"]
            lines.append("")
            lines += _advice(lab, r)
            lines.append("")

    smoke_blocks = [b for b in _block_results(pdir / "smoke") if (b["project"], b["wc"]) in current]
    if smoke_blocks:
        lines += ["## Smoke test of the measurement path", ""]
        table: Dict[tuple, Dict[str, str]] = {}
        scen = []
        for b in smoke_blocks:
            key = (b["project"], b["wc"])
            cell = f"{b['median_ms'] / 1000:.1f} s" if b.get("status") == "ok" else "FAILED"
            table.setdefault(key, {})[b["scenario"]] = cell
            if b["scenario"] not in scen:
                scen.append(b["scenario"])
        order = [s for s in ("clean", "abi", "nonabi", "uptodate", COLD_SCENARIO) if s in scen]
        lines += [md_table(["Project", "Cfg"] + order, [[k[0], k[1]] + [v.get(s, "") for s in order] for k, v in sorted(table.items())]), ""]
        lines += ["Median of two measured builds after one warm-up; a first impression, not a result.", ""]
        failed = [b for b in smoke_blocks if b.get("status") != "ok"]
        for b in failed:
            lines += [f"### Smoke failure: {b['id']}", "", "```", (b.get("error_tail") or "")[-1800:], "```", ""]

    vt = variance_table(lab)
    if vt:
        lines += ["## Run-to-run variation", ""]
        lines += [md_table(["Project", "Cfg", "Scenario", "Blocks", "Median", "CV within block", "Spread between blocks", "Builds for a 2% half-width"],
                           [[r["project"], r["cfg"], r["scenario"], r["blocks"], f"{r['median_s']} s", f"{r['cv_within_pct']}%",
                             "" if r["between_blocks_pct"] is None else f"{r['between_blocks_pct']}%", r["builds_for_2pct"]] for r in vt]), ""]
        worst = max(r["builds_for_2pct"] for r in vt)
        planned = int(lab.protocol["measured_per_block"]) * int(lab.protocol["sessions"])
        lines += [f"The protocol plans {planned} measured builds per variant and scenario. The largest need in this table is {worst}."
                  + (" The plan is enough." if worst <= planned else " Raise `measured_per_block` or `sessions` in config/protocol.json before the main run."), ""]

    try:
        est = estimate(lab)
        if est["hours_per_session"] > 0:
            lines += ["## Expected duration of the main run", "",
                      f"{est['blocks_per_session']} blocks per session, about {est['hours_per_session']} h per session and {est['hours_total']} h for {est['sessions']} sessions"
                      + (f" ({est['blocks_without_timing']} blocks have no timing yet and are not counted)." if est["blocks_without_timing"] else "."), ""]
    except LabError:
        pass

    lines += ["## What to do next", ""]
    if problems:
        lines += ["Fix the problems above first. Send this file back if a fix is not obvious; it contains what is needed to write a patch.", ""]
    elif not_run:
        lines += ["Run `./lab pilot` again: some configurations have not been verified at their current commit.", ""]
    elif not smoke_blocks:
        lines += ["All verification builds passed. Run `./lab pilot` again to add the smoke test, or go on with `./lab pilot --variance`.", ""]
    else:
        lines += ["Everything passed. Start the main run with `./lab run` inside tmux.", ""]
    out = pdir / "pilot_report.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def _tools(ch: Dict[str, Any]) -> str:
    w = ch.get("task_kinds_did_work", {})
    parts = []
    for k, label in (("ksp", "KSP"), ("kapt_stubs", "kapt stubs"), ("kapt", "kapt")):
        if w.get(k):
            parts.append(f"{label} {w[k]}")
    if ch.get("stub_language_versions"):
        parts.append("stubs at language version " + ", ".join(ch["stub_language_versions"]))
    return ", ".join(parts) or "none"


def _short(path: str, project: str) -> str:
    m = re.search(r"/wc/" + re.escape(project) + r"/[^/]+/(.*)$", path)
    return m.group(1) if m else path


def _advice(lab: Lab, r: Dict[str, Any]) -> List[str]:
    errs = r.get("kotlin_errors", [])
    cfg = r["cfg"]
    if cfg.startswith("k1") and errs:
        n = len(errs)
        if n <= 10:
            return [f"Next step: {n} error(s) may fit the ten-line rule. Send this report back for a patch, or run `./lab find-commit {r['project']}` to move to an earlier commit."]
        return [f"Next step: too many errors for a small patch. Run `./lab find-commit {r['project']} --apply` to find the newest commit that K1 can compile."]
    if "kapt" in cfg or (cfg.startswith("k2-ksp") and lab.project(r["project"])["tool"] == "kapt"):
        return ["Next step: the kapt/KSP conversion of this project needs a fix. Send this report back. The K1-K2 comparison of the project is not affected."]
    return ["Next step: this is the project's normal build. Check the tool versions with `./lab doctor`, then send this report back."]
