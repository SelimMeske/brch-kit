"""Configuration, paths and the model of build configurations ("cfgs") and comparisons.

Vocabulary used everywhere in the kit:

  project     one of the open-source apps (config/projects.json)
  cfg         one build configuration of a project: <compiler>-<tool>, e.g. k2-ksp, k1-ksp, k2-kapt
  comparison  k1k2    (old = k1-<native tool>, new = k2-<native tool>)
              kaptksp (old = k2-kapt,          new = k2-ksp)
  scenario    clean | abi | nonabi | uptodate | clean_cold
  block       one Gradle Profiler run: warm-ups + measured builds of one cfg and scenario
  session     one randomized pass over all blocks
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from .util import LabError, read_json, write_json

KIT_ROOT = Path(__file__).resolve().parent.parent

SCENARIOS = ("clean", "abi", "nonabi", "uptodate")
COLD_SCENARIO = "clean_cold"
COMPARISONS = ("k1k2", "kaptksp", "release")


@dataclass(frozen=True)
class Cfg:
    project: str
    compiler: str  # k1 | k2
    tool: str  # ksp | kapt | none
    commit: str
    converted: bool  # True when the processor tool differs from the project's own
    shared_commit: bool  # False when this cfg lives at a commit used by only one comparison

    @property
    def name(self) -> str:
        return f"{self.compiler}-{self.tool}"

    @property
    def wc_name(self) -> str:
        return self.name if self.shared_commit else f"{self.name}@{self.commit[:8]}"

    @property
    def key(self) -> str:
        return f"{self.project}/{self.wc_name}"


class Lab:
    """Paths and configuration of one lab installation."""

    def __init__(self, root: Optional[Path] = None, machine: Optional[str] = None):
        self.root = Path(root or os.environ.get("LAB_ROOT") or KIT_ROOT).resolve()
        self.config_dir = self.root / "config"
        self.protocol: Dict[str, Any] = read_json(self.config_dir / "protocol.json")
        self.machines: Dict[str, Any] = read_json(self.config_dir / "machines.json")
        projects = read_json(self.config_dir / "projects.json")
        self.overrides: Dict[str, Any] = read_json(self.config_dir / "overrides.json", default={})
        self.projects: Dict[str, Dict[str, Any]] = {}
        for p in projects["projects"]:
            merged = dict(p)
            merged.update(self.overrides.get(p["id"], {}))
            self.projects[p["id"]] = merged
        self.local: Dict[str, Any] = read_json(self.config_dir / "local.json", default={})
        self.machine = machine or os.environ.get("LAB_MACHINE") or self.local.get("machine")
        work = os.environ.get("LAB_WORK") or self.local.get("work_dir")
        self.work_dir = Path(work).resolve() if work else self.root / "work"
        data = os.environ.get("LAB_DATA") or self.local.get("data_dir")
        self.data_dir = Path(data).resolve() if data else self.root / "data"
        self.tools_dir = self.work_dir / "tools"
        self.src_dir = self.work_dir / "src"
        self.wc_dir = self.work_dir / "wc"
        self.gradle_user_home = self.work_dir / "gradle-user-home"
        self.variant_patch_dir = self.data_dir / "variant-patches"

    # ---- machine -----------------------------------------------------------
    def require_machine(self) -> str:
        if not self.machine:
            raise LabError("No machine name set. Run:  ./lab init --machine server   (or laptop, ci)")
        if self.machine not in self.machines:
            raise LabError(f"Unknown machine '{self.machine}'. Known: {', '.join(self.machines)}")
        return self.machine

    @property
    def machine_cfg(self) -> Dict[str, Any]:
        return self.machines[self.require_machine()]

    def raw_dir(self, machine: Optional[str] = None) -> Path:
        return self.data_dir / "raw" / (machine or self.require_machine())

    @property
    def tidy_dir(self) -> Path:
        return self.data_dir / "tidy"

    @property
    def results_dir(self) -> Path:
        return self.data_dir / "results"

    @property
    def pilot_dir(self) -> Path:
        return self.data_dir / "pilot" / self.require_machine()

    def save_local(self) -> None:
        write_json(self.config_dir / "local.json", self.local)

    def save_override(self, project: str, values: Dict[str, Any]) -> None:
        cur = dict(self.overrides.get(project, {}))
        for k, v in values.items():
            if k == "by_commit":
                merged = dict(cur.get("by_commit") or self.projects[project].get("by_commit") or {})
                for sha, over in v.items():
                    merged[sha] = {**merged.get(sha, {}), **over}
                cur[k] = merged
            else:
                cur[k] = v
        self.overrides[project] = cur
        write_json(self.config_dir / "overrides.json", self.overrides)
        self.projects[project].update(cur)

    # ---- projects ----------------------------------------------------------
    def project(self, pid: str) -> Dict[str, Any]:
        if pid not in self.projects:
            raise LabError(f"Unknown project '{pid}'. Known: {', '.join(self.projects)}")
        return self.projects[pid]

    def pcfg(self, cfg: "Cfg") -> Dict[str, Any]:
        """Project settings as they apply to one cfg.

        "by_commit": {"<sha prefix>": {...}} in the project entry overrides task, change_file,
        setup, common and gradle_args for working copies at that commit. This is how a project
        can use an earlier commit for the K1-K2 comparison only.
        """
        base = dict(self.project(cfg.project))
        for prefix, over in (base.get("by_commit") or {}).items():
            if cfg.commit.startswith(prefix):
                base.update(over)
        return base

    def selected_projects(self, only: Optional[List[str]] = None) -> List[str]:
        """Projects measured on this machine, optionally narrowed by --only."""
        which = self.machine_cfg.get("projects", "all") if self.machine else "all"
        ids = [
            pid
            for pid, p in self.projects.items()
            if p.get("enabled", True) and (which == "all" or p.get("cross_machine", False))
        ]
        if only:
            for o in only:
                self.project(o)
            ids = [i for i in self.projects if i in only]
        return ids

    def cfgs(self, pid: str) -> List[Cfg]:
        p = self.project(pid)
        native = p["tool"]
        base = p["commit"]
        k1k2_commit = p.get("k1k2_commit") or base
        shared = k1k2_commit == base
        out: List[Cfg] = []
        seen = set()

        def add(compiler: str, tool: str, commit: str) -> None:
            c = Cfg(pid, compiler, tool, commit, converted=(tool != native), shared_commit=shared)
            if c.key not in seen:
                seen.add(c.key)
                out.append(c)

        comps = p.get("comparisons", [])
        if "release" in comps:
            # Two Kotlin releases on two commits, each with its own default compiler.
            shared = False
            add("k2", native, base)
            add("k1", native, p["release_old_commit"])
        if "k1k2" in comps:
            add("k2", native, k1k2_commit)
            add("k1", native, k1k2_commit)
        if "kaptksp" in comps:
            if native not in ("ksp", "kapt"):
                raise LabError(f"{pid}: kaptksp comparison needs tool 'ksp' or 'kapt'")
            add("k2", "ksp", base)
            add("k2", "kapt", base)
        return out

    def comparisons(self, pid: str) -> List[Dict[str, Any]]:
        p = self.project(pid)
        by_key = {(c.compiler, c.tool, c.commit): c for c in self.cfgs(pid)}
        native = p["tool"]
        base = p["commit"]
        k1k2_commit = p.get("k1k2_commit") or base
        out = []
        comps = p.get("comparisons", [])
        if "release" in comps:
            out.append(
                {
                    "comparison": "release",
                    "old": by_key[("k1", native, p["release_old_commit"])],
                    "new": by_key[("k2", native, base)],
                }
            )
        if "k1k2" in comps:
            out.append(
                {
                    "comparison": "k1k2",
                    "old": by_key[("k1", native, k1k2_commit)],
                    "new": by_key[("k2", native, k1k2_commit)],
                }
            )
        if "kaptksp" in comps:
            out.append(
                {
                    "comparison": "kaptksp",
                    "old": by_key[("k2", "kapt", base)],
                    "new": by_key[("k2", "ksp", base)],
                }
            )
        return out

    def find_cfg(self, pid: str, wc_name: str) -> Cfg:
        for c in self.cfgs(pid):
            if c.wc_name == wc_name or c.name == wc_name:
                return c
        raise LabError(f"{pid}: no configuration '{wc_name}'. Have: {', '.join(c.wc_name for c in self.cfgs(pid))}")

    def wc_path(self, cfg: Cfg) -> Path:
        return self.wc_dir / cfg.project / cfg.wc_name

    def src_path(self, pid: str) -> Path:
        """Source clone of a project. Two entries of the same repository can share one clone ("source")."""
        return self.src_dir / self.project(pid).get("source", pid)

    # ---- environment for Gradle ---------------------------------------------
    def java_home(self) -> str:
        jh = self.local.get("java_home") or os.environ.get("LAB_JAVA_HOME") or os.environ.get("JAVA_HOME")
        if not jh:
            raise LabError("JAVA_HOME is not known. Run ./lab init again or set java_home in config/local.json")
        return jh

    def android_home(self) -> str:
        ah = (
            self.local.get("android_home")
            or os.environ.get("ANDROID_HOME")
            or os.environ.get("ANDROID_SDK_ROOT")
        )
        if not ah:
            raise LabError("ANDROID_HOME is not known. Run ./lab init again or set android_home in config/local.json")
        return ah

    def build_env(self) -> Dict[str, str]:
        env = dict(os.environ)
        jh = self.java_home()
        env["JAVA_HOME"] = jh
        env["ANDROID_HOME"] = self.android_home()
        env["ANDROID_SDK_ROOT"] = self.android_home()
        env["PATH"] = str(Path(jh) / "bin") + os.pathsep + env.get("PATH", "")
        env["GRADLE_USER_HOME"] = str(self.gradle_user_home)
        # Options that would silently change the JVM or Gradle behaviour of the measured builds.
        for k in ("GRADLE_OPTS", "JAVA_OPTS", "GRADLE_PROFILER_OPTS", "CI_GRADLE_ARG_PROPERTIES"):
            env.pop(k, None)
        env.update(self.local.get("env", {}))
        return env

    def profiler_bin(self) -> Path:
        override = os.environ.get("LAB_PROFILER") or self.local.get("profiler_bin")
        if override:
            return Path(override)
        v = self.protocol["profiler"]["version"]
        return self.tools_dir / f"gradle-profiler-{v}" / "bin" / "gradle-profiler"
