#!/usr/bin/env python3
"""Self-test: runs the whole pipeline against simulated builds.

It creates three small git repositories and a temporary lab folder, then runs the real
kit code: working copies, patches and conversions, verification, commit search, smoke test,
two measurement sessions on two "machines" (with one injected failure), collection, analysis
and packaging. Gradle Profiler and gradlew are replaced by tests/fake_gradle_profiler.py,
which writes files in the real formats from a model with known effects. At the end the
test checks that the analysis recovers those effects.

Needs: git, Python 3.9+, and for the analysis step numpy, pandas, scipy, matplotlib.
No JDK, no Android SDK, no network.
"""
from __future__ import annotations

import csv
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

KIT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / "tests"))

FAKE = KIT / "tests" / "fake_gradle_profiler.py"
CHECKS = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    print(("  ok    " if ok else "  FAIL  ") + name + (f"   [{detail}]" if detail and not ok else ""))


def git(args, cwd):
    env = dict(os.environ, GIT_AUTHOR_NAME="lab", GIT_AUTHOR_EMAIL="lab@localhost", GIT_COMMITTER_NAME="lab", GIT_COMMITTER_EMAIL="lab@localhost")
    return subprocess.run(["git", *args], cwd=cwd, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True).stdout.strip()


def make_repo(root: Path, name: str, modules: list, with_ksp: bool, history: bool) -> dict:
    """A tiny project with Gradle-looking files. Returns named commits."""
    import fake_gradle_profiler as fake

    repo = root / name
    repo.mkdir(parents=True)
    git(["init", "-q", "-b", "main"], repo)
    (repo / "FAKE_PROJECT").write_text(name + "\n")
    (repo / "settings.gradle").write_text("rootProject.name = '%s'\n%s" % (name, "".join(f"include '{m}'\n" for m, *_ in modules)))
    (repo / "gradle").mkdir()
    (repo / "gradle" / "libs.versions.toml").write_text('[versions]\nkotlin = "1.9.24"\n')
    gw = repo / "gradlew"
    gw.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" --as-gradlew "$@"\n')
    gw.chmod(0o755)
    for mod, k1_s, kapt_s, compose in modules:
        mdir = repo / mod.strip(":").replace(":", "/")
        src = mdir / "src" / "main" / "kotlin" / "demo"
        src.mkdir(parents=True)
        lines = ["apply plugin: 'com.android.library'"]
        if with_ksp and kapt_s:
            lines += ["apply plugin: 'com.google.devtools.ksp'", "", "dependencies {", "    ksp libs.room.compiler", "}"]
        (mdir / "build.gradle").write_text("\n".join(lines) + "\n")
        body = "\n".join(f"    fun f{i}() = {i}" for i in range(int(k1_s * 30)))
        head = "package demo\n\n" + ("import androidx.compose.runtime.Composable\n\n" if compose else "")
        cls = mod.strip(":").replace(":", "_").title().replace("_", "")
        (src / f"{cls}.kt").write_text(f"{head}class {cls} {{\n{body}\n}}\n")
        (mdir / "src" / "test" / "kotlin").mkdir(parents=True)
        (mdir / "src" / "test" / "kotlin" / "T.kt").write_text("class T\n")
    app = repo / "app" / "src" / "main" / "kotlin" / "demo"
    (app / "Widely.kt").write_text("package demo\n\nobject Widely {\n    fun value(x: String?): Int {\n        if (x == null) return 0\n        return x.length\n    }\n}\n")
    (app / "User.kt").write_text("package demo\n\nimport demo.Widely\n\nclass User { fun v() = Widely.value(\"a\") }\n")
    git(["add", "-A"], repo)
    git(["commit", "-q", "-m", "c1 kotlin 1.9.24"], repo)
    commits = {"c1": git(["rev-parse", "HEAD"], repo)}
    (repo / "gradle" / "libs.versions.toml").write_text('[versions]\nkotlin = "2.0.0"\n')
    git(["commit", "-qam", "c2 kotlin 2.0.0"], repo)
    commits["c2"] = git(["rev-parse", "HEAD"], repo)
    if history:
        for i in (3, 4, 5):
            (repo / f"note{i}.txt").write_text(f"{i}\n")
            git(["add", "-A"], repo)
            git(["commit", "-q", "-m", f"c{i}"], repo)
            commits[f"c{i}"] = git(["rev-parse", "HEAD"], repo)
        (repo / "src").mkdir()
        (repo / "src" / "K2Only.kt").write_text("fun f(x: String?) {\n    if (!x.isNullOrEmpty()) {\n        println(x.length)\n    }\n}\n")
        git(["add", "-A"], repo)
        git(["commit", "-q", "-m", "c6 code that only K2 accepts"], repo)
        commits["c6"] = git(["rev-parse", "HEAD"], repo)
        (repo / "gradle" / "libs.versions.toml").write_text('[versions]\nkotlin = "2.1.0"\n')
        git(["commit", "-qam", "c7 kotlin 2.1.0"], repo)
        commits["c7"] = git(["rev-parse", "HEAD"], repo)
    commits["head"] = git(["rev-parse", "HEAD"], repo)
    return commits


def main() -> int:
    keep = "--keep" in sys.argv
    tmp = Path(tempfile.mkdtemp(prefix="k2ksp-selftest-"))
    print(f"Self-test folder: {tmp}")
    os.environ["LAB_SKIP_DAEMON_CONTROL"] = "1"
    os.environ["LAB_PROFILER"] = str(FAKE)
    for var in ("LAB_ROOT", "LAB_WORK", "LAB_DATA", "LAB_MACHINE"):
        os.environ.pop(var, None)
    FAKE.chmod(0o755)

    import fake_gradle_profiler as fake
    from labkit import collect, findcommit, pilot, runner, workspace
    from labkit.config import Cfg, Lab

    repos = tmp / "repos"
    c_alpha = make_repo(repos, "alpha", fake.PROJECTS["alpha"]["modules"], True, False)
    c_beta = make_repo(repos, "beta", fake.PROJECTS["beta"]["modules"], True, True)
    c_gamma = make_repo(repos, "gamma", fake.PROJECTS["gamma"]["modules"], False, False)

    root = tmp / "lab"
    (root / "config").mkdir(parents=True)
    kv = {"file": "gradle/libs.versions.toml", "regex": "^kotlin\\s*=\\s*\"([^\"]+)\""}
    conv = {"edits": [
        {"glob": "**/build.gradle", "find": r"^apply plugin: 'com\.google\.devtools\.ksp'\n", "replace": "apply plugin: 'kotlin-kapt'\n", "min": 1, "why": "plugin"},
        {"glob": "**/build.gradle", "find": r"^(\s+)ksp (libs\.)", "replace": r"\1kapt \2", "min": 1, "why": "deps"},
    ]}
    change = "app/src/main/kotlin/demo/Widely.kt"
    projects = {"projects": [
        {"id": "alpha", "name": "Alpha", "repo": str(repos / "alpha"), "commit": c_alpha["head"], "task": ":app:assembleDebug", "tool": "ksp",
         "comparisons": ["k1k2", "kaptksp"], "cross_machine": True, "change_file": change, "kotlin_version": kv, "setup": [{"write": "local.properties", "lines": ["x=1"]}],
         "common": {"edits": [{"file": change, "find": r"return x\.length", "replace": "return x!!.length", "count": 1, "why": "smart cast"}]}, "convert": conv},
        {"id": "beta", "name": "Beta", "repo": str(repos / "beta"), "commit": c_beta["head"], "task": ":app:assembleDebug", "tool": "ksp",
         "comparisons": ["k1k2", "kaptksp"], "cross_machine": False, "change_file": change, "kotlin_version": kv, "setup": [], "common": {}, "convert": conv},
        {"id": "gamma", "name": "Gamma", "repo": str(repos / "gamma"), "commit": c_gamma["head"], "task": ":app:assembleDebug", "tool": "none",
         "comparisons": ["k1k2"], "cross_machine": True, "change_file": change, "kotlin_version": kv, "setup": [], "common": {}},
        {"id": "beta_release", "name": "Beta (two releases)", "source": "beta", "repo": str(repos / "beta"), "commit": c_beta["c2"], "release_old_commit": c_beta["c1"],
         "task": ":app:assembleDebug", "tool": "ksp", "comparisons": ["release"], "cross_machine": False, "change_file": change, "kotlin_version": kv, "setup": [], "common": {}},
    ]}
    (root / "config" / "projects.json").write_text(json.dumps(projects, indent=2))
    protocol = json.loads((KIT / "config" / "protocol.json").read_text())
    protocol.update({"sessions": 2, "warmups": 2, "measured_per_block": 6, "cold": {"enabled": True, "warmups": 1, "measured_per_block": 4},
                     "cooldown_seconds": 0, "max_cooldown_seconds": 0, "min_free_disk_gb": 0, "block_attempts": 2})
    (root / "config" / "protocol.json").write_text(json.dumps(protocol, indent=2))
    machines = json.loads((KIT / "config" / "machines.json").read_text())
    for m in machines.values():
        m["dedicated"] = False
        m["max_load_before_block"] = 1e9
    (root / "config" / "machines.json").write_text(json.dumps(machines, indent=2))
    (root / "config" / "local.json").write_text(json.dumps({"machine": "server", "java_home": str(tmp / "no-jdk"), "android_home": str(tmp / "no-sdk")}))

    lab = Lab(root)

    print("\n1. Working copies, patches and conversions")
    for pid in lab.projects:
        for cfg in lab.cfgs(pid):
            workspace.prepare(lab, cfg)
    a_k2 = lab.find_cfg("alpha", "k2-ksp")
    a_kapt = lab.find_cfg("alpha", "k2-kapt")
    info = workspace.prepared_info(lab, a_k2)
    check("common edit applied and counted as one changed line", info["changed_lines_common"] == 1, str(info))
    kapt_build = (lab.wc_path(a_kapt) / "app" / "build.gradle").read_text()
    check("conversion rewrote plugin and dependency", "kotlin-kapt" in kapt_build and "kapt libs.room" in kapt_build and "ksp" not in kapt_build)
    check("variant patch saved", (lab.variant_patch_dir / "alpha__k2-kapt.patch").read_text().count("kapt") >= 2)
    (lab.wc_path(a_k2) / change).write_text("broken\n")
    check("a changed working copy is detected and rebuilt", workspace.ensure_clean(lab, a_k2) is False and "x!!.length" in (lab.wc_path(a_k2) / change).read_text())
    lab.projects["alpha"]["convert"]["edits"].append({"file": "app/build.gradle", "find": "\\Z", "replace": "\n// lab: extra line\n", "count": 1, "flags": "s"})
    workspace.prepare(lab, a_kapt)
    check("a changed conversion rebuilds the working copy without --force", "// lab: extra line" in (lab.wc_path(a_kapt) / "app" / "build.gradle").read_text())
    lab.projects["alpha"]["convert"]["edits"].pop()
    workspace.prepare(lab, a_kapt)
    check("and the working copy follows when the change is taken back", "// lab: extra line" not in (lab.wc_path(a_kapt) / "app" / "build.gradle").read_text())
    try:
        bad = dict(conv)
        from labkit.workspace import apply_edits
        apply_edits(lab.wc_path(a_k2), [{"file": "app/build.gradle", "find": "nothing-like-this", "replace": "", "count": 1}], "test")
        check("an edit that does not match stops the preparation", False)
    except Exception as e:
        check("an edit that does not match stops the preparation", "expected 1 match" in str(e), str(e))

    print("\n2. Verification builds")
    res = pilot.verify(lab)
    by = {(r["project"], r["cfg"]): r for r in res}
    check("alpha builds with K2, K1 and kapt", all(by[("alpha", c)]["built"] and not by[("alpha", c)]["checks"]["problems"] for c in ("k2-ksp", "k1-ksp", "k2-kapt")), str({k: v.get("checks") for k, v in by.items() if k[0] == "alpha"}))
    check("K1 check reads language version 1.9 from the report", by[("alpha", "k1-ksp")]["checks"]["language_versions"] == ["1.9"])
    check("kapt variant shows kapt tasks and no KSP task", "kapt" in by[("alpha", "k2-kapt")]["checks"]["task_kinds_did_work"] and "ksp" not in by[("alpha", "k2-kapt")]["checks"]["task_kinds_did_work"])
    check("beta fails with K1 and the Kotlin errors are captured", not by[("beta", "k1-ksp")]["built"] and len(by[("beta", "k1-ksp")]["kotlin_errors"]) == 2)
    check("new-style JSON report (Kotlin 2.3.20+) is parsed", by[("beta", "k2-ksp")]["checks"]["language_versions"] == ["2.3"], str(by[("beta", "k2-ksp")]["checks"]))
    check("two-release cfgs are verified", by[("beta_release", f"k1-ksp@{c_beta['c1'][:8]}")]["built"] and by[("beta_release", f"k2-ksp@{c_beta['c2'][:8]}")]["built"])

    print("\n3. Commit search for beta")
    # A probe builds the project's own code: verification must not put the common changes back.
    probe_cfg = Cfg("alpha", "k1", "ksp", c_alpha["head"], converted=False, shared_commit=False)
    workspace.prepare(lab, probe_cfg, force=True, skip_common=True)
    pilot.verify_cfg(lab, probe_cfg, tmp / "probe-verify")
    check("verification keeps a probe's working copy without the common changes", "x!!.length" not in (lab.wc_path(probe_cfg) / change).read_text())
    workspace.remove(lab, probe_cfg)
    found = findcommit.find(lab, "beta", apply=True)
    check("newest commit that K1 builds is found", found.get("found") == c_beta["c5"], f"{found.get('found')} expected {c_beta['c5']}; probes {[(p['commit'][:6], p['verdict']) for p in found['probes']]}")
    lab = Lab(root)
    names = [c.wc_name for c in lab.cfgs("beta")]
    check("beta now uses the older commit for K1-K2 only", f"k1-ksp@{c_beta['c5'][:8]}" in names and f"k2-kapt@{c_beta['head'][:8]}" in names, str(names))
    res = pilot.verify(lab)
    check("all configurations verify after the commit change", all(r["built"] and not r["checks"]["problems"] for r in res), str([(r["project"], r["cfg"], r.get("built")) for r in res]))

    print("\n4. Smoke test, variation, pilot report")
    sm = pilot.smoke(lab)
    check("smoke blocks ran for every cfg and scenario", len(sm) == sum(len(lab.cfgs(p)) for p in lab.projects) * 5 and all(b["status"] == "ok" for b in sm), f"{len(sm)} blocks")
    pilot.variance(lab, repetitions=2)
    vt = pilot.variance_table(lab)
    check("variation table has rows with a plausible CV", len(vt) > 0 and all(0.2 < r["cv_within_pct"] < 12 for r in vt), str([r for r in vt if not 0.2 < r["cv_within_pct"] < 12][:2]))
    est = pilot.estimate(lab)
    check("duration estimate is available", est["hours_total"] > 0 and est["blocks_without_timing"] == 0, str(est))
    report = pilot.write_report(lab).read_text()
    check("pilot report is complete", "Verification builds" in report and "Run-to-run variation" in report and "Everything passed" in report)

    print("\n5. Measurement sessions")
    os.environ["LAB_FAKE_FAIL"] = "alpha k2-ksp abi"
    s1 = runner.run_sessions(lab, wait_days=False, force=True, max_blocks=7)
    check("a run can be stopped after some blocks", s1["ok"] + s1["failed"] == 7, str(s1))
    s2 = runner.run_sessions(lab, wait_days=False, force=True)
    per_session = len(runner.build_schedule(lab, 1))
    check("resuming finishes all blocks without repeating finished ones", s1["ok"] + s2["ok"] == 2 * per_session and s2["failed"] == 0, f"{s1} {s2} per session {per_session}")
    st = runner.status(lab)
    check("status reports two complete sessions", [s["pending"] for s in st["sessions"]] == [0, 0] and [s["failed"] for s in st["sessions"]] == [0, 0], str(st))
    sched1 = [b["id"] for b in runner.load_or_create_schedule(lab, 1, None, None, None)["blocks"]]
    sched2 = [b["id"].split("-", 1)[1] for b in runner.load_or_create_schedule(lab, 2, None, None, None)["blocks"]]
    check("the two sessions run the blocks in different random orders", [b.split("-", 1)[1] for b in sched1] != sched2)
    os.environ.pop("LAB_FAKE_FAIL")
    os.environ["LAB_FAKE_MACHINE_FACTOR"] = "1.6"
    lap = Lab(root, machine="laptop")
    s3 = runner.run_sessions(lap, wait_days=False, force=True)
    check("the laptop measures only the cross-machine projects", s3["failed"] == 0 and {b["project"] for b in runner.build_schedule(lap, 1)} == {"alpha", "gamma"})
    os.environ.pop("LAB_FAKE_MACHINE_FACTOR")

    print("\n6. Collection")
    n = collect.collect(lab)
    builds = list(csv.DictReader(open(lab.tidy_dir / "builds.csv")))
    measured = [b for b in builds if b["phase"] == "MEASURE"]
    check("every measured build has a matching Kotlin report", all(b["report_matched"] == "True" for b in measured), f"{sum(b['report_matched'] != 'True' for b in measured)} unmatched")
    check("every build ran with the intended compiler", all(b["lv_ok"] == "True" for b in measured))
    qa = list(csv.DictReader(open(lab.tidy_dir / "qa.csv")))
    issues = {q["issue"] for q in qa}
    check("the injected failure is on record", "block needed a second attempt" in issues, str(issues))
    check("an unknown metric name is reported, not dropped", any("SOME_FUTURE_METRIC" in q["detail"] for q in qa))
    check("no quality errors", n["qa_errors"] == 0, str([q for q in qa if q["severity"] == "error"][:3]))
    blocks = list(csv.DictReader(open(lab.tidy_dir / "blocks.csv")))
    check("every block records the code and the init script it built", all(b["wc_diff"] and b["init_script"] for b in blocks if b["status"] == "ok"))
    one = sorted((lab.data_dir / "raw" / "server" / "session-01" / "blocks").glob("*/block.json"))[0]
    saved = one.read_text()
    tampered = json.loads(saved)
    tampered["attempts"][-1]["wc_diff_sha256"] = "0" * 64
    one.write_text(json.dumps(tampered))
    n2 = collect.collect(lab)
    qa2 = list(csv.DictReader(open(lab.tidy_dir / "qa.csv")))
    check("blocks of one configuration that built different code are reported", n2["qa_errors"] >= 1 and any("built different code" in q["issue"] for q in qa2))
    one.write_text(saved)
    n = collect.collect(lab)
    check("and the report is clean again after the block is restored", n["qa_errors"] == 0)
    mods = list(csv.DictReader(open(lab.tidy_dir / "modules.csv")))
    check("module characteristics were extracted", {m["module"] for m in mods if m["project"] == "alpha"} >= {":app", ":core:data", ":core:model", ":feature:home"})

    print("\n7. Analysis")
    try:
        import matplotlib  # noqa: F401
        import numpy  # noqa: F401
        import pandas as pd
        import scipy  # noqa: F401
    except ImportError as e:
        print(f"  skipped: {e}. Install with:  pip install -r analysis/requirements.txt")
        pd = None
    if pd is not None:
        rc = subprocess.call([sys.executable, str(KIT / "analysis" / "analyze.py"), "--tidy", str(lab.tidy_dir), "--out", str(lab.results_dir), "--bootstrap", "1000"])
        check("analysis ran", rc == 0)
        t = lab.results_dir / "tables"
        k = pd.read_csv(t / "rq1_k1_k2.csv")
        kk = pd.read_csv(t / "rq2_kapt_ksp.csv")

        def got(df, project, measure, scenario="clean", machine="server"):
            r = df[(df.project == project) & (df.measure == measure) & (df.scenario == scenario) & (df.machine == machine)]
            return float(r["ratio"].iloc[0]) if len(r) else float("nan")

        for project in ("alpha", "gamma"):
            exp = fake.expected_ratios(project)
            g1, g2 = got(k, project, "Kotlin compilation time"), got(k, project, "Total build time")
            check(f"{project}: K2/K1 compile-time ratio recovered", abs(g1 / exp["k1k2_kotlin"] - 1) < 0.03, f"{g1:.3f} expected {exp['k1k2_kotlin']:.3f}")
            check(f"{project}: K2/K1 total-time ratio recovered", abs(g2 / exp["k1k2_total"] - 1) < 0.03, f"{g2:.3f} expected {exp['k1k2_total']:.3f}")
        exp = fake.expected_ratios("alpha")
        g = got(kk, "alpha", "Annotation-processing time")
        check("alpha: KSP/kapt processing ratio recovered", abs(g / exp["kaptksp_processing"] - 1) < 0.03, f"{g:.3f} expected {exp['kaptksp_processing']:.3f}")
        g = got(kk, "alpha", "Total build time")
        check("alpha: KSP/kapt total-time ratio recovered", abs(g / exp["kaptksp_total"] - 1) < 0.03, f"{g:.3f} expected {exp['kaptksp_total']:.3f}")
        check("beta is compared at its two commits", len(k[k.project == "beta"]) > 0 and len(kk[kk.project == "beta"]) > 0)
        check("intervals contain the point estimate", bool(((k.ci_lo <= k.ratio) & (k.ratio <= k.ci_hi)).all()))
        ph = pd.read_csv(t / "rq3_phases.csv")
        a = ph[(ph.project == "alpha") & (ph.comparison == "k1k2")].set_index("phase")
        check("phase ratios recovered (analysis about 0.5, initialization about 0.2)", abs(a.loc["Analysis", "ratio"] / 0.5 - 1) < 0.12 and abs(a.loc["Initialization", "ratio"] / 0.2 - 1) < 0.15,
              f"analysis {a.loc['Analysis', 'ratio']:.3f} init {a.loc['Initialization', 'ratio']:.3f}")
        check("early phases carry the whole gain in the model data", a.loc[["Initialization", "Analysis"], "share_of_gain_pct"].sum() > 90)
        am = pd.read_csv(t / "rq3_amdahl.csv")
        r = am[(am.project == "alpha") & (am.comparison == "k1k2") & (am.scenario == "clean")].iloc[0]
        check("Amdahl prediction matches observed task time", abs(r.predicted_ratio - r.observed_ratio_task_time) < 0.02, f"{r.predicted_ratio:.3f} vs {r.observed_ratio_task_time:.3f}")
        mm = pd.read_csv(t / "rq3_modules.csv")
        check("module table has all modules of alpha and gamma", len(mm[mm.project == "alpha"]) == 4 and len(mm[mm.project == "gamma"]) == 3, str(mm[["project", "module"]].values.tolist()))
        check("larger modules gain more, as built into the model", mm.sort_values("kotlin_lines").iloc[0]["ratio"] > mm.sort_values("kotlin_lines").iloc[-1]["ratio"])
        mc = pd.read_csv(t / "rq4_machines.csv")
        check("machine table compares server and laptop", len(mc) > 0 and {"ratio_server", "ratio_laptop"} <= set(mc.columns))
        check("direction agrees between machines in the model data", bool((mc[mc.scenario == "clean"]["direction"] == "faster on all machines").all()), str(mc[["project", "comparison", "scenario", "direction"]].values.tolist()))
        cw = pd.read_csv(t / "rq4_cold_warm.csv")
        check("cold and warm ratios are both present", len(cw) > 0 and bool((cw.median_old_cold_s > cw.median_old_warm_s).all()))
        rel = pd.read_csv(t / "rq1_two_release_design.csv")
        check("two-release comparison is analysed", len(rel) > 0)
        vr = pd.read_csv(t / "rq4_variation.csv")
        check("variation is near the model's 3%", abs(vr[vr.scenario == "clean"]["cv_within_block_pct"].median() - 3.0) < 2.0, str(vr[vr.scenario == "clean"]["cv_within_block_pct"].median()))
        figs = sorted(p.name for p in (lab.results_dir / "figures").glob("*.png"))
        check("eight figures were written", len(figs) == 8, str(figs))
        summary = (lab.results_dir / "summary.md").read_text()
        check("summary has all four research questions and hypothesis lines", all(s in summary for s in ("## RQ1", "## RQ2", "## RQ3", "## RQ4", "**H1.**", "**H2.**", "**H3.**", "**H4.**")))

    print("\n8. Replication package")
    from labkit import cli
    rc = cli.cmd_package(lab, type("A", (), {"with_raw": False})())
    zips = list(lab.data_dir.glob("replication-package-*.zip"))
    check("replication package was written", rc == 0 and len(zips) == 1 and zips[0].stat().st_size > 20000)

    failed = [c for c in CHECKS if not c[1]]
    print(f"\n{len(CHECKS) - len(failed)} of {len(CHECKS)} checks passed.")
    if keep or failed:
        print(f"Folder kept: {tmp}")
    else:
        shutil.rmtree(tmp, ignore_errors=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
