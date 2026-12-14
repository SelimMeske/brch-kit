#!/usr/bin/env python3
"""Stand-in for Gradle Profiler and for a project's gradlew, used only by ./lab selftest.

It accepts the same command line as the real tools, takes no time, and writes files in the
real formats (Gradle Profiler's long CSV, the Kotlin plugin's JSON build report in both key
styles). Build times come from a small model with known effects, so the self-test can check
that the analysis finds the effects that were put in.

  profiler mode:  fake_gradle_profiler.py --benchmark --project-dir ... <scenario name>
  gradlew mode:   fake_gradle_profiler.py --as-gradlew <tasks and Gradle arguments>
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import sys
import time
from pathlib import Path

# ---- the model ("truth") -------------------------------------------------------------

TRUTH = {
    # Kotlin compile time: K2 / K1, by phase (K1 share of compile time, K2 multiplier)
    "phases": {"init": (0.06, 0.20), "analysis": (0.44, 0.50), "ir_translation": (0.10, 1.00), "ir_lowering": (0.15, 1.00), "backend": (0.25, 1.00)},
    # annotation processing: KSP time = kapt time * this
    "ksp_over_kapt": 0.45,
    "kapt_stub_share": 0.55,
    "cv": 0.03,
    "session_sd": 0.015,
    "scenario": {"clean": 1.0, "clean_cold": 1.0, "abi": 0.22, "nonabi": 0.10, "uptodate": 0.0},
    "cold_extra_s": 25.0,
}

PROJECTS = {
    # other_s: non-Kotlin work of a clean build; modules: (name, k1 compile seconds, kapt seconds or 0, compose)
    "alpha": {"other_s": 40.0, "new_json": False, "modules": [(":app", 30.0, 12.0, 1), (":core:data", 14.0, 8.0, 0), (":core:model", 4.0, 0.0, 0), (":feature:home", 9.0, 3.0, 1)]},
    "beta": {"other_s": 25.0, "new_json": True, "modules": [(":app", 22.0, 6.0, 0)]},
    "gamma": {"other_s": 60.0, "new_json": False, "modules": [(":app", 18.0, 0.0, 1), (":lib", 26.0, 0.0, 0), (":util", 3.0, 0.0, 0)]},
}


def k2_compile_ratio(size_s: float) -> float:
    """K2/K1 compile-time ratio of a module. Larger modules gain slightly more (an interaction to detect)."""
    base = sum(share * mult for share, mult in TRUTH["phases"].values())
    return base * (1.0 - 0.04 * math.log(max(size_s, 1.0) / 10.0))


def expected_ratios(project: str) -> dict:
    """Clean-build ratios new/old that the analysis should recover (used by the self-test)."""
    p = PROJECTS[project]
    k1 = sum(m[1] for m in p["modules"])
    k2 = sum(m[1] * k2_compile_ratio(m[1]) for m in p["modules"])
    kapt = sum(m[2] for m in p["modules"])
    ksp = kapt * TRUTH["ksp_over_kapt"]
    native_proc = ksp  # the fake projects use KSP natively
    out = {
        "k1k2_kotlin": k2 / k1,
        "k1k2_total": (p["other_s"] + k2 + native_proc) / (p["other_s"] + k1 + native_proc),
    }
    if kapt:
        out["kaptksp_processing"] = TRUTH["ksp_over_kapt"]
        out["kaptksp_total"] = (p["other_s"] + k2 + ksp) / (p["other_s"] + k2 + kapt)
    return out


# ---- helpers -------------------------------------------------------------------------

def _rng(*parts) -> random.Random:
    h = hashlib.sha256("|".join(str(x) for x in parts).encode()).hexdigest()
    return random.Random(int(h[:16], 16))


def _noise(rng: random.Random, cv: float) -> float:
    return math.exp(rng.gauss(0.0, cv))


def _metric_map(values: dict, new_style: bool):
    """The same numbers in the old (name -> ns) or the new (list of [metric object, ns]) JSON layout."""
    if not new_style:
        return {k: int(v) for k, v in values.items()}
    return [[{"name": k, "readableString": k.lower(), "parent": {"name": "COMPILER_PERFORMANCE"}}, int(v)] for k, v in values.items()]


def simulate_build(project: str, compiler: str, tool: str, scenario: str, rng: random.Random, machine_factor: float, session_factor: float, warm_factor: float = 1.0):
    """Return (total wall-clock ms, task records) for one build."""
    p = PROJECTS[project]
    sc = TRUTH["scenario"][scenario]
    new_json = p["new_json"]
    k2_names = {"init": "COMPILER_INITIALIZATION", "analysis": "CODE_ANALYSIS", "ir_translation": "TRANSLATION_TO_IR", "ir_lowering": "IR_LOWERING", "backend": "BACKEND"}
    old_names = {"init": "COMPILER_INITIALIZATION", "analysis": "CODE_ANALYSIS", "ir_translation": "IR_TRANSLATION", "ir_lowering": "IR_LOWERING", "backend": "IR_GENERATION"}
    names = k2_names if new_json else old_names
    records = []
    t0 = 1_800_000_000_000
    total_s = 0.0
    scale = machine_factor * session_factor * warm_factor
    for i, (mod, k1_s, kapt_s, _compose) in enumerate(p["modules"]):
        variant = mod.rsplit(":", 1)[-1].capitalize() if False else "Debug"
        incremental_here = scenario in ("abi", "nonabi")
        # In incremental scenarios only the first module (the changed one) recompiles fully;
        # with an ABI change the others do a little work.
        if scenario == "uptodate":
            work = 0.0
        elif scenario == "nonabi":
            work = sc * 3 if i == 0 else 0.0
        elif scenario == "abi":
            work = sc * 2 if i == 0 else sc * 0.6
        else:
            work = 1.0
        ratio = k2_compile_ratio(k1_s) if compiler == "k2" else 1.0
        phase_ns = {}
        compile_ms = 0.0
        for ph, (share, mult) in TRUTH["phases"].items():
            m = mult if compiler == "k2" else 1.0
            adj = (ratio / sum(s * mm for s, mm in TRUTH["phases"].values())) if compiler == "k2" else 1.0
            ms = k1_s * 1000 * share * m * adj * work * scale * _noise(rng, TRUTH["cv"])
            phase_ns[names[ph]] = ms * 1e6
            compile_ms += ms
        if not new_json:
            phase_ns["CODE_GENERATION"] = phase_ns[names["ir_lowering"]] + phase_ns[names["backend"]]
        phase_ns["COMPILER_PERFORMANCE"] = compile_ms * 1e6
        phase_ns["RUN_COMPILATION"] = compile_ms * 1.03e6
        phase_ns["GRADLE_TASK_ACTION"] = compile_ms * 1.05e6
        phase_ns["SOME_FUTURE_METRIC"] = 1e6  # an unknown name: must surface in QA, not crash
        task_ms = compile_ms * 1.06 + 40
        records.append(
            {
                "path": f"{mod}:compile{variant}Kotlin", "classFqName": "org.jetbrains.kotlin.gradle.tasks.KotlinCompile_Decorated",
                "isFromKotlinPlugin": True, "startTimeMs": t0, "totalTimeMs": int(task_ms), "didWork": work > 0,
                "skipMessage": None if work > 0 else "UP-TO-DATE", "icLogLines": [],
                "buildMetrics": {
                    "buildTimes": {"buildTimesNs": _metric_map(phase_ns, new_json)},
                    "buildPerformanceMetrics": {"myBuildMetrics": _metric_map({"SOURCE_LINES_NUMBER" if new_json else "ANALYZED_LINES_NUMBER": k1_s * 900 * (1 if work > 0 else 0)}, new_json)},
                    "buildAttributes": {"myAttributes": {}},
                },
                "kotlinLanguageVersion": "KOTLIN_1_9" if compiler == "k1" else ("KOTLIN_2_3" if new_json else "KOTLIN_2_1"),
                "compilerArguments": [], "statTags": ["INCREMENTAL" if incremental_here else "NON_INCREMENTAL"],
            }
        )
        total_s += task_ms / 1000
        if kapt_s and tool in ("ksp", "kapt"):
            pwork = work if scenario != "uptodate" else 0.0
            if tool == "ksp":
                ms = kapt_s * 1000 * TRUTH["ksp_over_kapt"] * pwork * scale * _noise(rng, TRUTH["cv"])
                records.append({"path": f"{mod}:ksp{variant}Kotlin", "classFqName": "com.google.devtools.ksp.gradle.KspAATask_Decorated", "isFromKotlinPlugin": False,
                                "startTimeMs": t0, "totalTimeMs": int(ms), "didWork": pwork > 0, "buildMetrics": {"buildTimes": {"buildTimesNs": _metric_map({}, new_json)}}})
                total_s += ms / 1000
            else:
                stubs = kapt_s * 1000 * TRUTH["kapt_stub_share"] * pwork * scale * _noise(rng, TRUTH["cv"])
                proc = kapt_s * 1000 * (1 - TRUTH["kapt_stub_share"]) * pwork * scale * _noise(rng, TRUTH["cv"])
                records.append({"path": f"{mod}:kaptGenerateStubs{variant}Kotlin", "classFqName": "org.jetbrains.kotlin.gradle.internal.KaptGenerateStubsTask_Decorated",
                                "isFromKotlinPlugin": True, "startTimeMs": t0, "totalTimeMs": int(stubs), "didWork": pwork > 0,
                                "kotlinLanguageVersion": "KOTLIN_1_9" if compiler == "k1" else "KOTLIN_2_1",
                                "buildMetrics": {"buildTimes": {"buildTimesNs": _metric_map({"CODE_ANALYSIS": stubs * 0.7e6}, new_json)}}})
                records.append({"path": f"{mod}:kapt{variant}Kotlin", "classFqName": "org.jetbrains.kotlin.gradle.internal.KaptWithoutKotlincTask_Decorated",
                                "isFromKotlinPlugin": True, "startTimeMs": t0, "totalTimeMs": int(proc), "didWork": pwork > 0, "buildMetrics": {"buildTimes": {"buildTimesNs": _metric_map({}, new_json)}}})
                total_s += (stubs + proc) / 1000
    other = p["other_s"] * (1.0 if scenario in ("clean", "clean_cold") else (0.12 if scenario in ("abi", "nonabi") else 0.02)) * scale * _noise(rng, TRUTH["cv"])
    records.append({"path": ":app:mergeDebugResources", "classFqName": "com.android.build.gradle.tasks.MergeResources_Decorated", "isFromKotlinPlugin": False,
                    "startTimeMs": t0, "totalTimeMs": int(other * 600), "didWork": True, "buildMetrics": {}})
    records.append({"path": ":app:compileDebugJavaWithJavac", "classFqName": "org.gradle.api.tasks.compile.JavaCompile_Decorated", "isFromKotlinPlugin": False,
                    "startTimeMs": t0, "totalTimeMs": int(other * 400), "didWork": True, "buildMetrics": {}})
    total_s += other + 1.2  # configuration time
    if scenario == "clean_cold":
        total_s += TRUTH["cold_extra_s"] * machine_factor * _noise(rng, TRUTH["cv"])
    return total_s * 1000, records


_counter = [0]


def write_report(report_dir: Path, project: str, tasks: list, records: list, failed: bool = False) -> None:
    report_dir.mkdir(parents=True, exist_ok=True)
    _counter[0] += 1
    n = _counter[0]
    stamp = time.strftime("%Y-%m-%d-%H-%M-", time.localtime()) + f"{n % 60:02d}"
    name = f"{project}-build-{stamp}-{n // 60}.json"
    data = {"startParameters": {"tasks": tasks, "excludedTasks": [], "projectProperties": []},
            "failureMessages": ["Compilation error"] if failed else [], "buildOperationRecord": records, "aggregatedMetrics": {}}
    (report_dir / name).write_text(json.dumps(data), encoding="utf-8")


def _arg(args: list, prefix: str, default=None):
    for a in args:
        if a.startswith(prefix):
            return a[len(prefix):]
    return default


def _project_of(wc: Path) -> str:
    marker = wc / "FAKE_PROJECT"
    return marker.read_text().strip() if marker.exists() else wc.parent.name


def _tool_of(wc: Path) -> str:
    text = ""
    for f in list(wc.glob("**/build.gradle")):
        text += f.read_text(encoding="utf-8")
    if re.search(r"^\s*kapt ", text, re.M):
        return "kapt"
    if re.search(r"^\s*ksp ", text, re.M):
        return "ksp"
    return "none"


# ---- gradlew mode ----------------------------------------------------------------------

def as_gradlew(argv: list) -> int:
    wc = Path.cwd()
    project = _project_of(wc)
    compiler = _arg(argv, "-Plab.compiler=", "k2")
    report_dir = Path(_arg(argv, "-Pkotlin.build.report.json.directory=", str(wc / "build" / "reports")))
    tasks = [a for a in argv if not a.startswith("-") and a not in ("plain",) and not a.endswith(".gradle") and not Path(a).is_absolute()]
    print(f"LAB-INIT: compiler={compiler} keepWerror=false")
    tool = _tool_of(wc)
    k2only = (wc / "src" / "K2Only.kt").exists()
    broken_kapt = (wc / "BROKEN_KAPT").exists() and tool == "kapt"
    rng = _rng("gradlew", project, compiler, tool)
    _total, records = simulate_build(project, compiler, tool, "clean", rng, 1.0, 1.0)
    if compiler == "k1" and k2only:
        print(f"> Task :app:compileDebugKotlin FAILED")
        print(f"e: file://{wc}/src/K2Only.kt:3:14 Only safe (?.) or non-null asserted (!!.) calls are allowed on a nullable receiver of type String?")
        print(f"e: file://{wc}/src/K2Only.kt:7:5 'if' must have both main and 'else' branches if used as an expression")
        write_report(report_dir, project, tasks, records, failed=True)
        print("\nFAILURE: Build failed with an exception.\n\n* What went wrong:\nExecution failed for task ':app:compileDebugKotlin'.\n> Compilation error. See log for more details\n\n* Try:\n> Run with --stacktrace\n\nBUILD FAILED in 9s")
        return 1
    if broken_kapt:
        print("> Task :app:kaptDebugKotlin FAILED")
        print("\nFAILURE: Build failed with an exception.\n\n* What went wrong:\nExecution failed for task ':app:kaptDebugKotlin'.\n> A failure occurred while executing kapt\n\n* Try:\n> Run with --stacktrace\n\nBUILD FAILED in 5s")
        return 1
    write_report(report_dir, project, tasks, records)
    print("BUILD SUCCESSFUL in 42s\n31 actionable tasks: 31 executed")
    return 0


# ---- profiler mode ---------------------------------------------------------------------

def as_profiler(argv: list) -> int:
    def opt(name, default=None):
        return argv[argv.index(name) + 1] if name in argv else default

    wc = Path(opt("--project-dir"))
    out_dir = Path(opt("--output-dir"))
    scenario_file = Path(opt("--scenario-file"))
    warmups = int(opt("--warmups", "6"))
    iterations = int(opt("--iterations", "10"))
    text = scenario_file.read_text(encoding="utf-8")
    title = json.loads(re.search(r"title = (\".*\")", text).group(1))
    tasks = json.loads(re.search(r"tasks = (\[.*\])", text).group(1))
    gargs = json.loads(re.search(r"gradle-args = (\[.*\])", text).group(1))
    cold = "daemon = cold" in text
    cleanup = "cleanup-tasks" in text
    change = re.search(r"apply-(?:non-)?abi-change-to = (\".*\")", text)
    _title_project, wc_name, scenario = title.split(" ")
    project = _project_of(wc)
    compiler = _arg(gargs, "-Plab.compiler=", "k2")
    report_dir = Path(_arg(gargs, "-Pkotlin.build.report.json.directory="))
    tool = _tool_of(wc)
    machine_factor = float(os.environ.get("LAB_FAKE_MACHINE_FACTOR", "1.0"))
    block_seed = os.environ.get("LAB_FAKE_SEED", "") + str(out_dir)
    session_factor = _noise(_rng("session", out_dir.parent.parent.parent.name, project, scenario), TRUTH["session_sd"])
    rng = _rng("block", block_seed)

    fail_marker = os.environ.get("LAB_FAKE_FAIL", "")
    if fail_marker and fail_marker in title:
        once = out_dir.parent / ".." / ".fake-failed-once"
        flag = Path(str(out_dir.parent) + ".failed-once")
        if not flag.exists():
            flag.write_text("x")
            if change:  # leave the source file changed, as a killed profiler would
                f = wc / json.loads(change.group(1))
                f.write_text(f.read_text(encoding="utf-8") + "\n\npublic fun _mLeftBehind() {}", encoding="utf-8")
            print("* Running warm-up build #1\nFAILURE: Build failed with an exception.")
            return 1

    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"* Writing results to {out_dir}\n* Stopping daemons\n* Running scenario lab using Gradle 9.7.1 (scenario 1/1)")
    rows = []
    original = None
    change_file = None
    if change:
        change_file = wc / json.loads(change.group(1))
        original = change_file.read_text(encoding="utf-8")
    for phase, count in (("WARM_UP", warmups), ("MEASURE", iterations)):
        for i in range(1, count + 1):
            if cleanup:
                write_report(report_dir, project, ["clean"], [{"path": ":app:clean", "classFqName": "org.gradle.api.tasks.Delete_Decorated", "isFromKotlinPlugin": False, "startTimeMs": 1, "totalTimeMs": 300, "didWork": True, "buildMetrics": {}}])
            if change_file is not None:
                change_file.write_text(original + f"\n\npublic fun _m{phase}{i}() {{}}", encoding="utf-8")
            # the first warm-up builds are slower, like a JVM that is still warming up
            warm_factor = 1.0 + (0.6 / i if phase == "WARM_UP" and not cold else 0.0)
            total_ms, records = simulate_build(project, compiler, tool, scenario, rng, machine_factor, session_factor, warm_factor)
            write_report(report_dir, project, tasks, records)
            rows.append((phase, i, total_ms))
            print(f"* Running {'warm-up' if phase == 'WARM_UP' else 'measured'} build #{i}\nExecution time {int(total_ms)} ms")
    if change_file is not None:
        change_file.write_text(original, encoding="utf-8")
    with open(out_dir / "benchmark.csv", "w", encoding="utf-8") as f:
        f.write("Scenario,Tool,Tasks,Phase,Iteration,Sample,Duration,Count\n")
        for phase, i, ms in rows:
            f.write(f"lab,Gradle 9.7.1,{' '.join(tasks)},{phase},{i},total execution time,{ms:.2f},1\n")
    (out_dir / "benchmark.json").write_text(json.dumps({"environment": {"profilerVersion": "fake"}}), encoding="utf-8")
    print("* Stopping daemons\n* Results written to " + str(out_dir))
    return 0


if __name__ == "__main__":
    args = sys.argv[1:]
    if args and args[0] == "--as-gradlew":
        sys.exit(as_gradlew(args[1:]))
    sys.exit(as_profiler(args))
