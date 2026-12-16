"""Command-line entry point:  ./lab <command> [options]"""
from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import List, Optional

from . import collect as collect_mod
from . import findcommit, modules, pilot, runner, workspace
from . import machine as mach
from .config import KIT_ROOT, Lab
from .gradle import install_profiler
from .util import LabError, fmt_duration, log, md_table, read_json, today, warn, write_json


# ---- init / doctor ---------------------------------------------------------------------

def _java_major(java_home: str) -> Optional[int]:
    return mach.machine_info(java_home).get("java_major")


def _detect_java(want: int) -> Optional[str]:
    cands: List[str] = []
    for var in ("LAB_JAVA_HOME", "JAVA_HOME"):
        if os.environ.get(var):
            cands.append(os.environ[var])
    if platform.system() == "Darwin":
        try:
            out = subprocess.run(["/usr/libexec/java_home", "-v", str(want)], text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout.strip()
            if out:
                cands.append(out)
        except OSError:
            pass
        cands += [str(p) for p in Path("/Library/Java/JavaVirtualMachines").glob(f"*{want}*/Contents/Home")]
        cands += [str(p) for p in Path.home().glob(f"Library/Java/JavaVirtualMachines/*{want}*/Contents/Home")]
    else:
        cands += [str(p) for p in sorted(Path("/usr/lib/jvm").glob(f"*{want}*"))]
    for c in cands:
        if (Path(c) / "bin" / "java").exists() and _java_major(c) == want:
            return c
    return None


def _detect_android() -> Optional[str]:
    cands = [os.environ.get("ANDROID_HOME"), os.environ.get("ANDROID_SDK_ROOT"), str(Path.home() / "Android" / "Sdk"),
             str(Path.home() / "Library" / "Android" / "sdk"), str(Path.home() / "android-sdk"), "/opt/android-sdk"]
    for c in cands:
        if c and Path(c).is_dir() and ((Path(c) / "platforms").exists() or (Path(c) / "licenses").exists() or (Path(c) / "cmdline-tools").exists()):
            return c
    return None


def cmd_init(lab: Lab, args) -> int:
    if args.machine not in lab.machines:
        raise LabError(f"Unknown machine '{args.machine}'. Choose one of: {', '.join(lab.machines)}")
    want = int(lab.protocol.get("java_major", 21))
    java = args.java_home or _detect_java(want)
    if not java:
        raise LabError(f"No JDK {want} found. Install Temurin {want} (setup/setup_ubuntu.sh or `brew install --cask temurin@{want}`), or pass --java-home.")
    android = args.android_home or _detect_android()
    if not android:
        raise LabError("No Android SDK found. Run setup/setup_ubuntu.sh, or pass --android-home (on a Mac: ~/Library/Android/sdk).")
    lab.local.update({"machine": args.machine, "java_home": java, "android_home": android})
    if args.work_dir:
        lab.local["work_dir"] = str(Path(args.work_dir).resolve())
    lab.save_local()
    lab2 = Lab(lab.root)
    install_profiler(lab2)
    log(f"Machine '{args.machine}' configured. JDK: {java}. Android SDK: {android}.")
    return cmd_doctor(lab2, args)


def cmd_doctor(lab: Lab, args) -> int:
    rows = []
    bad = 0

    def check(name: str, ok: bool, detail: str) -> None:
        nonlocal bad
        rows.append([name, "ok" if ok else "PROBLEM", detail])
        bad += 0 if ok else 1

    check("Python", sys.version_info >= (3, 9), platform.python_version())
    check("git", shutil.which("git") is not None, shutil.which("git") or "not found")
    try:
        m = lab.require_machine()
        check("Machine name", True, m)
    except LabError as e:
        check("Machine name", False, str(e))
    want = int(lab.protocol.get("java_major", 21))
    try:
        jh = lab.java_home()
        info = mach.machine_info(jh)
        check(f"JDK {want}", info.get("java_major") == want, f"{jh}: {info.get('java_version')}")
        check("CPU and memory", True, f"{info.get('cpu_model')}, {info.get('physical_cores') or info.get('cpu_count')} cores, {info.get('ram_gb')} GB")
    except LabError as e:
        check(f"JDK {want}", False, str(e))
    try:
        ah = Path(lab.android_home())
        lic = (ah / "licenses").is_dir() and any((ah / "licenses").iterdir())
        check("Android SDK", ah.is_dir(), str(ah))
        check("Android SDK licences accepted", lic, "needed so the Android plugin can download missing SDK parts" if not lic else "yes")
    except LabError as e:
        check("Android SDK", False, str(e))
    pb = lab.profiler_bin()
    check("Gradle Profiler", pb.exists(), str(pb))
    free = workspace.disk_free_gb(lab.work_dir)
    need = float(lab.protocol.get("min_free_disk_gb", 20))
    check("Free disk space", free >= need, f"{free:.0f} GB free under {lab.work_dir} (need {need:.0f} GB or more)")
    notes = mach.tune_report()
    check("Quiet machine", not notes, "; ".join(notes) if notes else "no IDE, emulator or foreign daemon found")
    print(md_table(["Check", "Result", "Detail"], rows))
    return 1 if bad else 0


# ---- preparation and pilot ----------------------------------------------------------------

def cmd_prepare(lab: Lab, args) -> int:
    for pid in lab.selected_projects(args.projects or None):
        for cfg in lab.cfgs(pid):
            workspace.prepare(lab, cfg, force=args.force)
            info = workspace.prepared_info(lab, cfg) or {}
            log(f"{cfg.key}: ready, {info.get('changed_lines_total', 0)} changed line(s), of which {info.get('changed_lines_common', 0)} shared by all variants")
    return 0


def cmd_pilot(lab: Lab, args) -> int:
    install_profiler(lab)
    only = args.projects or None
    if args.report_only:
        log(f"Report: {pilot.write_report(lab)}")
        return 0
    results = pilot.verify(lab, only, redo=args.redo, comparison=args.comparison)
    good = [r for r in results if r.get("built") and not r.get("checks", {}).get("problems")]
    log(f"Verification: {len(good)} of {len(results)} configurations are fine.")
    if not args.verify_only:
        sm = pilot.smoke(lab, only)
        log(f"Smoke test: {sum(1 for b in sm if b.get('status') == 'ok')} of {len(sm)} blocks are fine.")
    if args.variance:
        pilot.variance(lab, only)
    out = pilot.write_report(lab)
    log(f"Report: {out}")
    return 0 if len(good) == len(results) else 2


def cmd_find_commit(lab: Lab, args) -> int:
    r = findcommit.find(lab, args.project, apply=args.apply, max_probes=args.max_probes)
    rows = [[p["commit"][:8], p["date"], p["kotlin"], p["verdict"], p["kotlin_errors"]] for p in r["probes"]]
    print(md_table(["Commit", "Date", "Kotlin", "K1 build", "Kotlin errors"], rows))
    if r.get("found"):
        print(f"\nNewest commit that K1 builds: {r['found']}  ({r.get('found_date')}, Kotlin {r.get('found_kotlin')})")
        if not args.apply:
            print(f"Use it with:  ./lab find-commit {args.project} --apply")
    else:
        print("\nNo usable commit found: " + r.get("note", ""))
    return 0 if r.get("found") else 2


def cmd_pick_file(lab: Lab, args) -> int:
    pid = args.project
    cfgs = [c for c in lab.cfgs(pid) if not c.converted]
    cfg = cfgs[0]
    wc = workspace.prepare(lab, cfg)
    rows = modules.rank_change_files(wc, 15)
    print(md_table(["#", "Importing files", "Importing modules", "Lines", "Annotated", "File"],
                   [[i + 1, r["importers"], r["importing_modules"], r["lines"], "yes" if r["annotated"] else "", r["file"]] for i, r in enumerate(rows)]))
    print(f"\nCurrent choice: {lab.pcfg(cfg).get('change_file')}")
    if args.use:
        chosen = rows[args.use - 1]["file"]
        lab.save_override(pid, {"change_file": chosen})
        print(f"Saved: {chosen}")
    return 0


def cmd_estimate(lab: Lab, args) -> int:
    e = pilot.estimate(lab)
    print(f"{e['blocks_per_session']} blocks per session. About {e['hours_per_session']} h per session, {e['hours_total']} h for {e['sessions']} sessions.")
    if e["blocks_without_timing"]:
        print(f"{e['blocks_without_timing']} blocks have no timing from the pilot yet and are not counted.")
    return 0


# ---- measurement ----------------------------------------------------------------------------

def cmd_run(lab: Lab, args) -> int:
    sessions = [args.session] if args.session else None
    s = runner.run_sessions(lab, sessions, args.projects or None, args.scenario or None, args.comparison,
                            wait_days=not args.no_wait, force=args.force, max_blocks=args.max_blocks)
    log(f"Done: {s['ok']} blocks measured now, {s['failed']} failed, {s['skipped']} were already complete.")
    return 0 if s["failed"] == 0 else 2


def cmd_status(lab: Lab, args) -> int:
    st = runner.status(lab)
    rows = [[s["session"], s["blocks"], s["ok"], s["failed"], s["pending"], s["hours_spent"],
             "" if s["hours_left_estimate"] is None else s["hours_left_estimate"]] for s in st["sessions"]]
    if not rows:
        print("No session has started on this machine.")
        return 0
    print(md_table(["Session", "Blocks", "Done", "Failed", "To do", "Hours spent", "Hours left (estimate)"], rows))
    for s in st["sessions"]:
        for bid in s["failed_ids"]:
            print(f"failed: {s['session']}/{bid}  (log: {lab.raw_dir() / s['session'] / 'blocks' / bid})")
    return 0


def cmd_collect(lab: Lab, args) -> int:
    n = collect_mod.collect(lab, args.machines or None)
    log(f"Tables written to {lab.tidy_dir}: {n['blocks']} blocks, {n['builds']} builds, {n['task_rows']} task rows.")
    if n["qa_errors"]:
        warn(f"{n['qa_errors']} quality problem(s) need a look: {lab.tidy_dir / 'qa.csv'}")
    elif n["qa_notes"]:
        log(f"{n['qa_notes']} note(s) in {lab.tidy_dir / 'qa.csv'}")
    return 0


def _analysis_python(lab: Lab) -> str:
    for cand in (lab.work_dir / "venv" / "bin" / "python", lab.root / ".venv" / "bin" / "python"):
        if cand.exists():
            return str(cand)
    return sys.executable


def cmd_analyze(lab: Lab, args) -> int:
    py = _analysis_python(lab)
    cmd = [py, str(KIT_ROOT / "analysis" / "analyze.py"), "--tidy", str(lab.tidy_dir), "--out", str(lab.results_dir)]
    if args.bootstrap:
        cmd += ["--bootstrap", str(args.bootstrap)]
    return subprocess.call(cmd)


def cmd_package(lab: Lab, args) -> int:
    out = lab.data_dir / f"replication-package-{today()}.zip"
    include = ["README.md", "lab", "labkit", "analysis", "config", "gradle", "patches", "overlays", "ci", "setup", "tests"]
    data_parts = ["tidy", "results", "variant-patches", "pilot"] + (["raw"] if args.with_raw else [])
    n = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name in include:
            src = KIT_ROOT / name
            files = [src] if src.is_file() else [f for f in src.rglob("*") if f.is_file()]
            for f in files:
                rel = f.relative_to(KIT_ROOT)
                if "__pycache__" in rel.parts or rel.name == "local.json" or rel.suffix == ".pyc" or "build" in rel.parts or ".gradle" in rel.parts:
                    continue
                z.write(f, Path("k2ksp-lab") / rel)
                n += 1
        for part in data_parts:
            src = lab.data_dir / part
            if not src.exists():
                continue
            for f in src.rglob("*"):
                if f.is_file() and f.name != "collected.json.gz" and "kotlin-reports" not in f.parts[-3:] or (args.with_raw and f.is_file()):
                    z.write(f, Path("k2ksp-lab") / "data" / f.relative_to(lab.data_dir))
                    n += 1
    log(f"Replication package: {out} ({n} files, {out.stat().st_size / 1e6:.1f} MB)")
    return 0


def cmd_import(lab: Lab, args) -> int:
    """Merge raw results copied from another machine (or downloaded CI artifacts) into data/raw.

    Session folders are found anywhere below the given folder. The machine name is read from
    the schedule file inside each session folder, so the folder layout does not matter.
    """
    src_root = Path(args.folder).resolve()
    if not src_root.is_dir():
        raise LabError(f"Not a folder: {src_root}")
    n_blocks = 0
    n_sessions = 0
    target_root = (lab.data_dir / "raw").resolve()
    for sdir in sorted(src_root.rglob("session-*")):
        if not sdir.is_dir() or not (sdir / "blocks").is_dir() or target_root in sdir.resolve().parents:
            continue
        machine = getattr(args, "import_machine", None)
        schedules = sorted(sdir.glob("schedule-*.json"))
        if not machine and schedules:
            machine = read_json(schedules[0]).get("machine")
        if not machine:
            warn(f"Skipped {sdir}: no schedule file says which machine it is from (use --machine)")
            continue
        dst = lab.data_dir / "raw" / machine / sdir.name
        dst.mkdir(parents=True, exist_ok=True)
        for f in schedules:
            shutil.copyfile(f, dst / f.name)
        if (sdir / "session.json").exists() and not (dst / "session.json").exists():
            shutil.copyfile(sdir / "session.json", dst / "session.json")
        for b in (sdir / "blocks").glob("*"):
            if (b / "block.json").exists():
                shutil.copytree(b, dst / "blocks" / b.name, dirs_exist_ok=True)
                n_blocks += 1
        n_sessions += 1
    if not n_sessions:
        raise LabError(f"No session-NN folders with blocks found under {src_root}")
    log(f"Imported {n_blocks} blocks from {n_sessions} session folder(s) into {lab.data_dir / 'raw'}. Next: ./lab collect")
    return 0


def cmd_selftest(lab: Lab, args) -> int:
    # work/venv holds the analysis packages on a machine set up by the setup scripts;
    # with it the self-test also covers the analysis.
    return subprocess.call([_analysis_python(lab), str(KIT_ROOT / "tests" / "test_pipeline.py")] + (["--keep"] if args.keep else []))


# ---- parser -----------------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="lab", description="K2/KSP build-time study: preparation, measurement and analysis.")
    ap.add_argument("--machine", help="machine name (default: the one set by ./lab init)")
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="configure this machine and download Gradle Profiler")
    p.add_argument("--machine", dest="machine", required=True)
    p.add_argument("--java-home")
    p.add_argument("--android-home")
    p.add_argument("--work-dir", help="where clones, working copies and the Gradle user home live (default: ./work)")
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("doctor", help="check tools, disk space and machine noise")
    p.set_defaults(fn=cmd_doctor)

    p = sub.add_parser("prepare", help="clone the projects and create the working copies")
    p.add_argument("projects", nargs="*")
    p.add_argument("--force", action="store_true", help="rebuild working copies that already exist")
    p.set_defaults(fn=cmd_prepare)

    p = sub.add_parser("pilot", help="verify every configuration, smoke-test the measurement path, write the pilot report")
    p.add_argument("projects", nargs="*")
    p.add_argument("--variance", action="store_true", help="also run full-length repeated blocks to measure run-to-run variation")
    p.add_argument("--verify-only", action="store_true", help="skip the smoke test")
    p.add_argument("--redo", action="store_true", help="repeat verification builds that already passed")
    p.add_argument("--report-only", action="store_true", help="only rewrite the report from existing pilot data")
    p.add_argument("--comparison", choices=["k1k2", "kaptksp", "release"], help="verify only the cfgs of one comparison")
    p.set_defaults(fn=cmd_pilot)

    p = sub.add_parser("find-commit", help="find the newest commit of a project that K1 can build")
    p.add_argument("project")
    p.add_argument("--apply", action="store_true", help="use the commit for the K1-K2 comparison")
    p.add_argument("--max-probes", type=int, default=16)
    p.set_defaults(fn=cmd_find_commit)

    p = sub.add_parser("pick-file", help="list widely used Kotlin files for the incremental scenarios")
    p.add_argument("project")
    p.add_argument("--use", type=int, help="save the file with this number")
    p.set_defaults(fn=cmd_pick_file)

    p = sub.add_parser("estimate", help="expected duration of the main run, from pilot timings")
    p.set_defaults(fn=cmd_estimate)

    p = sub.add_parser("run", help="run the measurement sessions (safe to interrupt and restart)")
    p.add_argument("projects", nargs="*")
    p.add_argument("--session", type=int, help="run only this session")
    p.add_argument("--scenario", action="append", help="limit to a scenario (repeatable)")
    p.add_argument("--comparison", choices=["k1k2", "kaptksp"], help="limit to the cfgs of one comparison")
    p.add_argument("--no-wait", action="store_true", help="do not wait for the next day between sessions")
    p.add_argument("--force", action="store_true", help="measure even if an IDE or foreign daemon is running")
    p.add_argument("--max-blocks", type=int, help="stop after this many blocks")
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("status", help="progress of the sessions on this machine")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("collect", help="turn raw results of all machines under data/raw into tidy tables")
    p.add_argument("machines", nargs="*")
    p.set_defaults(fn=cmd_collect)

    p = sub.add_parser("import", help="merge raw results from another machine or from downloaded CI artifacts")
    p.add_argument("folder", help="a folder that contains session-NN folders somewhere inside")
    p.add_argument("--machine", dest="import_machine", help="machine name, if the session folders have no schedule file")
    p.set_defaults(fn=cmd_import)

    p = sub.add_parser("analyze", help="statistics, figures and the results summary")
    p.add_argument("--bootstrap", type=int, help="bootstrap resamples (default 5000)")
    p.set_defaults(fn=cmd_analyze)

    p = sub.add_parser("package", help="zip scripts, configuration, tidy data and results as a replication package")
    p.add_argument("--with-raw", action="store_true", help="include the raw block folders (large)")
    p.set_defaults(fn=cmd_package)

    p = sub.add_parser("selftest", help="run the whole pipeline against simulated builds (no Android tools needed)")
    p.add_argument("--keep", action="store_true", help="keep the temporary lab folder")
    p.set_defaults(fn=cmd_selftest)
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        lab = Lab(machine=getattr(args, "machine", None) if args.command != "init" else None)
        return int(args.fn(lab, args) or 0)
    except LabError as e:
        print(f"\nERROR: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted. Finished blocks are kept; run the same command again to continue.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
