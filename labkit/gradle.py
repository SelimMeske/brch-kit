"""Gradle arguments, Gradle Profiler scenario files and tool downloads."""
from __future__ import annotations

import json
import os
import shutil
import stat
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import COLD_SCENARIO, KIT_ROOT, Cfg, Lab
from .util import LabError, log, sha256_file

INIT_SCRIPT = KIT_ROOT / "gradle" / "lab.init.gradle"


def gradle_args(lab: Lab, cfg: Cfg, report_dir: Path, offline: Optional[bool] = None) -> List[str]:
    """Command-line arguments shared by every measured build of one cfg."""
    p = lab.pcfg(cfg)
    proto = lab.protocol
    args = ["--init-script", str(INIT_SCRIPT), f"-Plab.compiler={cfg.compiler}"]
    args += list(proto.get("gradle_args", []))
    args += [
        "-Pkotlin.build.report.output=json",
        f"-Pkotlin.build.report.json.directory={report_dir}",
        "-Pkotlin.build.report.include_compiler_arguments=false",
    ]
    if offline if offline is not None else proto.get("offline", True):
        args.append("--offline")
    args += list(p.get("gradle_args", []))
    return args


def scenario_text(lab: Lab, cfg: Cfg, scenario: str, report_dir: Path, name: str = "lab") -> str:
    """One Gradle Profiler scenario in HOCON. Strings are written as JSON strings, which HOCON accepts."""
    p = lab.pcfg(cfg)
    q = json.dumps
    lines = [f"{name} {{"]
    lines.append(f"    title = {q(f'{cfg.project} {cfg.wc_name} {scenario}')}")
    lines.append(f"    tasks = [{q(p['task'])}]")
    lines.append("    gradle-args = [" + ", ".join(q(a) for a in gradle_args(lab, cfg, report_dir)) + "]")
    if scenario in ("clean", COLD_SCENARIO):
        lines.append("    cleanup-tasks = [" + ", ".join(q(t) for t in p.get("clean_tasks", ["clean"])) + "]")
    if scenario == COLD_SCENARIO:
        lines.append("    daemon = cold")
    else:
        lines.append("    daemon = warm")
    if scenario == "abi":
        lines.append(f"    apply-abi-change-to = {q(p['change_file'])}")
    if scenario == "nonabi":
        lines.append(f"    apply-non-abi-change-to = {q(p['change_file'])}")
    lines.append("}")
    return "\n".join(lines) + "\n"


def profiler_cmd(lab: Lab, wc: Path, scenario_file: Path, out_dir: Path, warmups: int, iterations: int, name: str = "lab",
                 extra: Optional[List[str]] = None) -> List[str]:
    return [
        str(lab.profiler_bin()),
        "--benchmark",
        *(extra or []),
        "--project-dir", str(wc),
        "--scenario-file", str(scenario_file),
        "--output-dir", str(out_dir),
        "--gradle-user-home", str(lab.gradle_user_home),
        "--csv-format", "long",
        "--warmups", str(warmups),
        "--iterations", str(iterations),
        name,
    ]


def gradlew_cmd(lab: Lab, cfg: Cfg, wc: Path, report_dir: Path, tasks: List[str], extra: Optional[List[str]] = None) -> List[str]:
    """Direct wrapper call, used for the online verification build (not for measurements)."""
    wrapper = wc / "gradlew"
    if not wrapper.exists():
        raise LabError(f"{cfg.key}: no gradlew in {wc}")
    mode = wrapper.stat().st_mode
    if not mode & stat.S_IXUSR:
        wrapper.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return [
        str(wrapper),
        "-g", str(lab.gradle_user_home),
        "--console=plain",
        *tasks,
        *gradle_args(lab, cfg, report_dir, offline=False),
        *(extra or []),
    ]


def install_profiler(lab: Lab) -> Path:
    """Download the pinned Gradle Profiler release into work/tools and check its SHA-256."""
    spec = lab.protocol["profiler"]
    target = lab.profiler_bin()
    if target.exists():
        return target
    if os.environ.get("LAB_PROFILER") or lab.local.get("profiler_bin"):
        raise LabError(f"Configured profiler not found: {target}")
    lab.tools_dir.mkdir(parents=True, exist_ok=True)
    zip_path = lab.tools_dir / f"gradle-profiler-{spec['version']}.zip"
    if not zip_path.exists():
        log(f"Downloading Gradle Profiler {spec['version']}")
        tmp = zip_path.with_suffix(".part")
        with urllib.request.urlopen(spec["url"], timeout=120) as r, open(tmp, "wb") as f:
            shutil.copyfileobj(r, f)
        os.replace(tmp, zip_path)
    digest = sha256_file(zip_path)
    if spec.get("sha256") and digest != spec["sha256"]:
        zip_path.unlink()
        raise LabError(f"Gradle Profiler download has an unexpected checksum ({digest}). Not installed.")
    with zipfile.ZipFile(zip_path) as z:
        z.extractall(lab.tools_dir)
    for f in (target.parent).glob("*"):
        f.chmod(f.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    if not target.exists():
        raise LabError(f"Gradle Profiler was unpacked but {target} is missing")
    return target
