"""Randomized schedule and execution of measurement blocks.

One block = one Gradle Profiler run: the warm-up builds, then the measured builds, of one
cfg and scenario, started with no daemon alive. One session = one randomized pass over all
blocks of the machine. Finished blocks are never repeated, so a crash, a reboot or Ctrl-C
costs at most the block that was running.
"""
from __future__ import annotations

import csv
import datetime as dt
import random
import re
import shutil
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import machine as mach
from . import workspace
from .config import COLD_SCENARIO, SCENARIOS, Cfg, Lab
from .gradle import INIT_SCRIPT, install_profiler, profiler_cmd, scenario_text
from .util import (fmt_duration, gzip_file, LabError, log, median, now_iso, read_json,
                   run_logged, sha256_file, tail_text, today, warn, write_json)


# ---- schedule ----------------------------------------------------------------------

def _wanted_cfgs(lab: Lab, pid: str, comparison: Optional[str]) -> List[Cfg]:
    if not comparison:
        return lab.cfgs(pid)
    out = []
    for c in lab.comparisons(pid):
        if c["comparison"] == comparison:
            out += [c["new"], c["old"]]
    return out


def build_schedule(
    lab: Lab,
    session: int,
    only_projects: Optional[List[str]] = None,
    scenarios: Optional[List[str]] = None,
    comparison: Optional[str] = None,
    warmups: Optional[int] = None,
    measured: Optional[int] = None,
    include_cold: Optional[bool] = None,
    seed_extra: str = "",
) -> List[Dict[str, Any]]:
    """Blocks of one session in execution order.

    Cells (project x scenario) are shuffled; inside a cell the cfgs are shuffled too, so the
    blocks of the compared variants run next to each other in random order.
    """
    proto = lab.protocol
    machine = lab.require_machine()
    rng = random.Random(f"{proto['seed']}:{machine}:{session}:{seed_extra}")
    wanted = list(scenarios or proto["scenarios"])
    for s in wanted:
        if s not in SCENARIOS + (COLD_SCENARIO,):
            raise LabError(f"Unknown scenario '{s}'")
    cold = proto.get("cold", {})
    if include_cold is None:
        include_cold = bool(cold.get("enabled")) and lab.machine_cfg.get("cold", True) and scenarios is None
    if include_cold and COLD_SCENARIO not in wanted:
        wanted.append(COLD_SCENARIO)

    cells = []
    for pid in lab.selected_projects(only_projects):
        cfgs = _wanted_cfgs(lab, pid, comparison)
        if not cfgs:
            continue
        for sc in wanted:
            cells.append((pid, sc))
    rng.shuffle(cells)

    blocks: List[Dict[str, Any]] = []
    for pid, sc in cells:
        cfgs = _wanted_cfgs(lab, pid, comparison)
        rng.shuffle(cfgs)
        for position, cfg in enumerate(cfgs, start=1):
            is_cold = sc == COLD_SCENARIO
            w = cold.get("warmups", 1) if is_cold else (warmups if warmups is not None else proto["warmups"])
            n = cold.get("measured_per_block", 7) if is_cold else (measured if measured is not None else proto["measured_per_block"])
            if is_cold and measured is not None:
                n = measured
            order = len(blocks) + 1
            blocks.append(
                {
                    "id": f"{order:04d}-{pid}-{cfg.wc_name.replace('@', '_')}-{sc}",
                    "order": order,
                    "session": session,
                    "project": pid,
                    "cfg": cfg.name,
                    "wc": cfg.wc_name,
                    "compiler": cfg.compiler,
                    "tool": cfg.tool,
                    "commit": cfg.commit,
                    "scenario": sc,
                    "position_in_cell": position,
                    "warmups": int(w),
                    "iterations": int(n),
                }
            )
    return blocks


def _tag(only_projects, scenarios, comparison) -> str:
    parts = []
    if only_projects:
        parts.append("+".join(only_projects))
    if scenarios:
        parts.append("+".join(scenarios))
    if comparison:
        parts.append(comparison)
    return re.sub(r"[^A-Za-z0-9+_.-]", "_", "__".join(parts)) if parts else "all"


# ---- one block ---------------------------------------------------------------------

_MACHINE_INFO: Dict[str, Any] = {}


def _machine_facts(lab: Lab) -> Dict[str, Any]:
    """Machine description stored in every block. On hosted runners every job is another machine."""
    if not _MACHINE_INFO:
        info = mach.machine_info(lab.java_home())
        _MACHINE_INFO.update({k: info.get(k) for k in ("hostname", "cpu_model", "physical_cores", "cpu_count", "ram_gb", "os", "java_version", "governor", "virtualization")})
    return dict(_MACHINE_INFO)


def failure_excerpt(fail_dir: Path) -> str:
    """The useful part of a failed block: Kotlin errors, failed tasks, Gradle's explanation, log tail."""
    from . import buildreport

    parts: List[str] = []
    text = ""
    for name in ("profile-out/profile.log", "profiler.log"):
        f = fail_dir / name
        if f.exists():
            text += f.read_text(encoding="utf-8", errors="replace") + "\n"
    parsed = buildreport.parse_build_log(text)
    if parsed["failed_tasks"]:
        parts.append("Failed tasks: " + ", ".join(sorted(set(parsed["failed_tasks"]))[:10]))
    for e in parsed["kotlin_errors"][:15]:
        parts.append(f"e: {e['file']}:{e['line']}:{e['col']} {e['message']}")
    if parsed["what_went_wrong"]:
        parts.append("What went wrong: " + parsed["what_went_wrong"][:800])
    parts.append("Log tail:\n" + tail_text(fail_dir / "profiler.log", 1500))
    return "\n".join(parts)

def read_benchmark_csv(path: Path) -> List[Dict[str, Any]]:
    """Rows of Gradle Profiler's long-format CSV: phase WARM_UP or MEASURE, iteration, ms."""
    rows = []
    if not path.exists():
        return rows
    with open(path, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if (r.get("Sample") or "").strip() != "total execution time":
                continue
            try:
                rows.append({"phase": r["Phase"].strip(), "iteration": int(r["Iteration"]), "ms": float(r["Duration"]), "tool": r.get("Tool", "")})
            except (KeyError, ValueError):
                continue
    return rows


def run_block(lab: Lab, base_dir: Path, block: Dict[str, Any], attempts: Optional[int] = None) -> Dict[str, Any]:
    bdir = base_dir / "blocks" / block["id"]
    status_file = bdir / "block.json"
    if status_file.exists():
        prev = read_json(status_file)
        if prev.get("status") == "ok":
            return prev
    cfg = lab.find_cfg(block["project"], block["wc"])
    proto = lab.protocol
    dedicated = bool(lab.machine_cfg.get("dedicated", False))
    attempts = attempts or int(proto.get("block_attempts", 2))
    result: Dict[str, Any] = dict(block)
    result["attempts"] = []
    result["machine_info"] = _machine_facts(lab)

    for attempt in range(1, attempts + 1):
        bdir.mkdir(parents=True, exist_ok=True)
        out_dir = bdir / "profile-out"
        report_dir = bdir / "kotlin-reports"
        for d in (out_dir, report_dir):
            if d.exists():
                shutil.rmtree(d)
        report_dir.mkdir(parents=True)

        was_clean = workspace.ensure_clean(lab, cfg)
        wc = lab.wc_path(cfg)
        wc_info = workspace.prepared_info(lab, cfg) or {}
        daemons = mach.stop_daemons(kill=dedicated)
        quiet = mach.wait_for_quiet(float(lab.machine_cfg.get("max_load_before_block", 1.0)), float(proto.get("max_cooldown_seconds", 180)))
        time.sleep(float(proto.get("cooldown_seconds", 10)))

        sf = bdir / "scenario.scenarios"
        sf.write_text(scenario_text(lab, cfg, block["scenario"], report_dir), encoding="utf-8")
        cmd = profiler_cmd(lab, wc, sf, out_dir, block["warmups"], block["iterations"], extra=lab.pcfg(cfg).get("profiler_args"))
        builds = block["warmups"] + block["iterations"]
        timeout = builds * float(proto.get("build_timeout_minutes", 30)) * 60 + 600

        before = mach.machine_state()
        started = now_iso()
        log(f"block {block['id']}  ({block['warmups']} warm-ups + {block['iterations']} measured)" + (f"  attempt {attempt}" if attempt > 1 else ""))
        res = run_logged(cmd, bdir / "profiler.log", cwd=wc, env=lab.build_env(), timeout=timeout)
        after = mach.machine_state()

        rows = read_benchmark_csv(out_dir / "benchmark.csv")
        measured = [r["ms"] for r in rows if r["phase"] == "MEASURE"]
        reports = [p for p in report_dir.glob("*.json")]
        for p in reports:
            gzip_file(p)
        ok = res["exit_code"] == 0 and len(measured) == block["iterations"]
        att = {
            "attempt": attempt,
            "started": started,
            "ended": now_iso(),
            "seconds": res["seconds"],
            "exit_code": res["exit_code"],
            "timed_out": res["timed_out"],
            "measured_builds": len(measured),
            "kotlin_reports": len(reports),
            "working_copy_was_clean": was_clean,
            # fingerprints of the code that was built and of the init script, so that later
            # checks can prove that all blocks of one configuration built the same thing
            "wc_diff_sha256": wc_info.get("diff_sha256"),
            "init_script_sha256": sha256_file(INIT_SCRIPT),
            "daemons_before": daemons,
            "cooldown": quiet,
            "state_before": before,
            "state_after": after,
        }
        result["attempts"].append(att)
        if ok:
            result.update(
                {
                    "status": "ok",
                    "started": started,
                    "ended": att["ended"],
                    "seconds": res["seconds"],
                    "median_ms": round(median(measured), 1),
                    "min_ms": round(min(measured), 1),
                    "max_ms": round(max(measured), 1),
                    "gradle": rows[0]["tool"] if rows else None,
                }
            )
            write_json(status_file, result)
            log(f"   ok  median {median(measured) / 1000:.1f} s  in {fmt_duration(res['seconds'])}")
            return result
        # Failed attempt: keep the evidence, rebuild the working copy, try again.
        fail_dir = bdir / f"failed-attempt-{attempt}"
        fail_dir.mkdir(exist_ok=True)
        for name in ("profiler.log", "profile-out", "kotlin-reports"):
            src = bdir / name
            if src.exists():
                shutil.move(str(src), str(fail_dir / name))
        warn(f"block {block['id']} failed (exit {res['exit_code']}, {len(measured)}/{block['iterations']} measured builds)")
        mach.stop_daemons(kill=dedicated)
        workspace.prepare(lab, cfg, force=True, quiet=True)

    result["status"] = "failed"
    result["error_tail"] = failure_excerpt(bdir / f"failed-attempt-{attempts}")
    write_json(status_file, result)
    return result


# ---- sessions ------------------------------------------------------------------------

def session_dir(lab: Lab, session: int) -> Path:
    return lab.raw_dir() / f"session-{session:02d}"


def load_or_create_schedule(lab: Lab, session: int, only_projects, scenarios, comparison) -> Dict[str, Any]:
    sdir = session_dir(lab, session)
    f = sdir / f"schedule-{_tag(only_projects, scenarios, comparison)}.json"
    if f.exists():
        return read_json(f)
    sched = {
        "machine": lab.require_machine(),
        "session": session,
        "created": now_iso(),
        "seed": lab.protocol["seed"],
        "filter": {"projects": only_projects, "scenarios": scenarios, "comparison": comparison},
        "protocol": lab.protocol,
        "blocks": build_schedule(lab, session, only_projects, scenarios, comparison),
    }
    write_json(f, sched)
    return sched


def _session_start_day(lab: Lab, session: int) -> Optional[str]:
    f = session_dir(lab, session) / "session.json"
    if f.exists():
        return read_json(f).get("first_started", "")[:10] or None
    return None


def _wait_for_next_day(prev_day: str) -> None:
    while today() <= prev_day:
        now = dt.datetime.now()
        nxt = (now + dt.timedelta(days=1)).replace(hour=0, minute=1, second=0, microsecond=0)
        log(f"Sessions run on different days. Waiting {fmt_duration((nxt - now).total_seconds())} until the next day (skip with --no-wait).")
        time.sleep(min(1800, max(30, (nxt - now).total_seconds())))


def preflight(lab: Lab, strict: bool = True) -> None:
    install_profiler(lab)
    free = workspace.disk_free_gb(lab.work_dir)
    if free < float(lab.protocol.get("min_free_disk_gb", 20)):
        raise LabError(f"Only {free:.0f} GB free under {lab.work_dir}. The run needs at least {lab.protocol.get('min_free_disk_gb', 20)} GB.")
    notes = mach.tune_report()
    for n in notes:
        warn(n)
    if not lab.machine_cfg.get("dedicated", False):
        noisy = mach.find_noisy()
        foreign = mach.find_daemons()
        if strict and (noisy or foreign):
            raise LabError(
                "Other build tools are running: "
                + ", ".join(noisy + [f"{k} daemon (pid {p})" for p, k in foreign])
                + ". Close them (or pass --force to measure anyway)."
            )


def run_sessions(
    lab: Lab,
    sessions: Optional[List[int]] = None,
    only_projects: Optional[List[str]] = None,
    scenarios: Optional[List[str]] = None,
    comparison: Optional[str] = None,
    wait_days: bool = True,
    force: bool = False,
    max_blocks: Optional[int] = None,
) -> Dict[str, Any]:
    proto = lab.protocol
    sessions = sessions or list(range(1, int(proto["sessions"]) + 1))
    preflight(lab, strict=not force)
    summary = {"ok": 0, "failed": 0, "skipped": 0}
    done_now = 0
    for s in sessions:
        sdir = session_dir(lab, s)
        sched = load_or_create_schedule(lab, s, only_projects, scenarios, comparison)
        blocks = sched["blocks"]
        pending = [b for b in blocks if _status(sdir, b) != "ok"]
        if not pending:
            log(f"Session {s}: all {len(blocks)} blocks are done.")
            summary["skipped"] += len(blocks)
            continue
        if wait_days and proto.get("sessions_on_different_days", True) and s > 1 and not _session_start_day(lab, s):
            prev = _session_start_day(lab, s - 1)
            if prev:
                _wait_for_next_day(prev)
        meta_file = sdir / "session.json"
        meta = read_json(meta_file, default={})
        meta.setdefault("machine", lab.require_machine())
        meta.setdefault("session", s)
        meta.setdefault("first_started", now_iso())
        meta["machine_info"] = mach.machine_info(lab.java_home())
        meta["profiler"] = proto["profiler"]["version"]
        write_json(meta_file, meta)
        log(f"Session {s}: {len(pending)} of {len(blocks)} blocks to run on '{lab.machine}'.")
        failed: List[Dict[str, Any]] = []
        for b in blocks:
            if _status(sdir, b) == "ok":
                continue
            if max_blocks is not None and done_now >= max_blocks:
                log("Block limit reached, stopping here.")
                return summary
            r = run_block(lab, sdir, b)
            done_now += 1
            if r["status"] == "ok":
                summary["ok"] += 1
            else:
                failed.append(b)
        summary["failed"] += len(failed)
        meta["last_finished"] = now_iso()
        meta["failed_blocks"] = [b["id"] for b in failed]
        write_json(meta_file, meta)
        if failed:
            warn(f"Session {s}: {len(failed)} block(s) failed. See ./lab status. Running ./lab run again retries them.")
    return summary


def _status(sdir: Path, block: Dict[str, Any]) -> str:
    f = sdir / "blocks" / block["id"] / "block.json"
    if not f.exists():
        return "pending"
    return read_json(f).get("status", "pending")


def status(lab: Lab) -> Dict[str, Any]:
    """Progress of all sessions on this machine, with a time estimate from finished blocks."""
    out: Dict[str, Any] = {"machine": lab.require_machine(), "sessions": []}
    raw = lab.raw_dir()
    for sdir in sorted(raw.glob("session-*")):
        blocks: Dict[str, Dict[str, Any]] = {}
        for sf in sorted(sdir.glob("schedule-*.json")):
            for b in read_json(sf)["blocks"]:
                blocks[b["id"]] = b
        ok = failed = 0
        secs = 0.0
        failed_ids = []
        for bid in blocks:
            f = sdir / "blocks" / bid / "block.json"
            if f.exists():
                r = read_json(f)
                if r.get("status") == "ok":
                    ok += 1
                    secs += float(r.get("seconds", 0))
                elif r.get("status") == "failed":
                    failed += 1
                    failed_ids.append(bid)
        total = len(blocks)
        pending = total - ok - failed
        eta = (secs / ok) * (pending + failed) if ok else None
        out["sessions"].append(
            {"session": sdir.name, "blocks": total, "ok": ok, "failed": failed, "pending": pending,
             "hours_spent": round(secs / 3600, 1), "hours_left_estimate": None if eta is None else round(eta / 3600, 1),
             "failed_ids": failed_ids}
        )
    return out
