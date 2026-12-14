"""Find the newest commit of a project that the K1 compiler can still build.

The proposal's selection rule: use the most recent commit that compiles with both compilers
after about ten changed lines at most; otherwise move back, at most to the first commit after
the project upgraded to Kotlin 2.0. This command automates the "move back" part.

It assumes that code only becomes more K2-specific over time: once a commit fails with K1,
later commits fail too. Under that assumption a binary search over the first-parent history
needs about a dozen probe builds. Probes use the project's unpatched code.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import modules, pilot, workspace
from .config import Cfg, Lab
from .util import LabError, log, now_iso, read_json, run, warn, write_json


def _git(args: List[str], cwd: Path, check: bool = True) -> str:
    return run(["git", *args], cwd=cwd, check=check).stdout


def _version_tuple(v: Optional[str]) -> Tuple[int, ...]:
    if not v:
        return (0,)
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


def candidate_commits(lab: Lab, pid: str) -> List[str]:
    """First-parent commits from the first one on Kotlin >= 2.0 up to the pinned one, oldest first."""
    p = lab.project(pid)
    spec = p.get("kotlin_version")
    if not spec:
        raise LabError(f"{pid}: 'kotlin_version' (file and regex) is needed in config/projects.json for this search")
    src = workspace.fetch(lab, pid)
    head = workspace.resolve_commit(src, p["commit"])
    touching = _git(["log", "--first-parent", "--format=%H", head, "--", spec["file"]], src).split()
    lower = None
    for sha in touching:  # newest first
        v = workspace.kotlin_version_at(lab, pid, sha)
        if v and _version_tuple(v) >= (2, 0):
            lower = sha
        elif v:
            break
    if lower is None:
        raise LabError(f"{pid}: could not find a commit on Kotlin 2.0 or later by reading {spec['file']}")
    revs = _git(["rev-list", "--first-parent", "--reverse", f"{lower}^..{head}"], src).split()
    if lower not in revs:
        revs = [lower] + revs
    return revs


def probe(lab: Lab, pid: str, commit: str, out_dir: Path) -> Dict[str, Any]:
    """Build one commit with K1 and classify the outcome: good, bad (Kotlin errors) or unknown."""
    p = lab.project(pid)
    cfg = Cfg(pid, "k1", p["tool"], commit, converted=False, shared_commit=False)
    cache = out_dir / pid / cfg.wc_name.replace("@", "_") / "verify.json"
    if cache.exists():
        r = read_json(cache)
    else:
        try:
            workspace.prepare(lab, cfg, force=True, skip_common=True)
            r = pilot.verify_cfg(lab, cfg, out_dir)
        except LabError as e:
            r = {"built": False, "error": str(e), "kotlin_errors": []}
        finally:
            workspace.remove(lab, cfg)
    if r.get("built") and not r.get("checks", {}).get("problems"):
        verdict = "good"
    elif r.get("kotlin_errors"):
        verdict = "bad"
    else:
        verdict = "unknown"
    date = _git(["log", "-1", "--format=%cs", commit], lab.src_path(pid)).strip()
    kv = workspace.kotlin_version_at(lab, pid, commit)
    log(f"   {commit[:8]} ({date}, Kotlin {kv}): {verdict}" + (f", {len(r.get('kotlin_errors', []))} Kotlin error(s)" if verdict == "bad" else ""))
    return {"commit": commit, "date": date, "kotlin": kv, "verdict": verdict, "kotlin_errors": len(r.get("kotlin_errors", [])),
            "detail": (r.get("error") or r.get("what_went_wrong") or "")[:400]}


def find(lab: Lab, pid: str, apply: bool = False, max_probes: int = 16) -> Dict[str, Any]:
    out_dir = lab.pilot_dir / "find-commit"
    revs = candidate_commits(lab, pid)
    log(f"{pid}: {len(revs)} candidate commits between the Kotlin 2.0 upgrade and the pinned commit")
    probes: List[Dict[str, Any]] = []

    def do(i: int) -> str:
        r = probe(lab, pid, revs[i], out_dir)
        r["index"] = i
        probes.append(r)
        return r["verdict"]

    def do_near(i: int, lo: int, hi: int) -> Tuple[Optional[int], str]:
        """Probe i; when the outcome is unknown, try up to three neighbours on each side."""
        for off in (0, 1, -1, 2, -2, 3, -3):
            j = i + off
            if lo < j < hi and len(probes) < max_probes:
                v = do(j)
                if v != "unknown":
                    return j, v
        return None, "unknown"

    result: Dict[str, Any] = {"project": pid, "when": now_iso(), "candidates": len(revs), "probes": probes}
    hi = len(revs) - 1
    v_hi = do(hi)
    if v_hi == "good":
        result.update({"found": revs[hi], "note": "the pinned commit already builds with K1 unpatched"})
    else:
        lo = 0
        v_lo = do(lo)
        if v_lo != "good":
            j, v = do_near(1, 0, hi)
            if v == "good" and j is not None:
                lo = j
            else:
                result.update({"found": None, "note": "the first commits on Kotlin 2.0 do not build with K1 here; see the probe details"})
                write_json(out_dir / f"{pid}.json", result)
                return result
        while hi - lo > 1 and len(probes) < max_probes:
            mid = (lo + hi) // 2
            j, v = do_near(mid, lo, hi)
            if j is None:
                warn("no usable probe between the current bounds; stopping the search")
                break
            if v == "good":
                lo = j
            else:
                hi = j
        result.update({"found": revs[lo], "first_failing": revs[hi], "exact": hi - lo == 1})
    found = result.get("found")
    if found:
        info = next(p for p in probes if p["commit"] == found)
        result["found_date"] = info["date"]
        result["found_kotlin"] = info["kotlin"]
        log(f"{pid}: newest commit that K1 builds: {found[:8]} ({info['date']}, Kotlin {info['kotlin']})")
        if apply:
            apply_commit(lab, pid, found)
            result["applied"] = True
    write_json(out_dir / f"{pid}.json", result)
    return result


def apply_commit(lab: Lab, pid: str, commit: str) -> None:
    """Use `commit` for the K1-K2 comparison of the project (config/overrides.json)."""
    p = lab.project(pid)
    over: Dict[str, Any] = {"common": {}}
    # The file for the incremental scenarios may not exist at the older commit: pick one there.
    cfg = Cfg(pid, "k2", p["tool"], commit, converted=False, shared_commit=False)
    wc = workspace.prepare(lab, cfg, force=True, skip_common=True)
    if not p.get("change_file") or not (wc / p["change_file"]).exists():
        picked = modules.pick_change_file(wc)
        if picked:
            over["change_file"] = picked
            log(f"{pid}: file for the incremental scenarios at {commit[:8]}: {picked}")
    workspace.remove(lab, cfg)
    if "kaptksp" in p.get("comparisons", []):
        lab.save_override(pid, {"k1k2_commit": commit, "by_commit": {commit[:12]: over}})
    else:
        values: Dict[str, Any] = {"commit": commit, "k1k2_commit": None, "common": {}}
        if "change_file" in over:
            values["change_file"] = over["change_file"]
        lab.save_override(pid, values)
    log(f"{pid}: saved in config/overrides.json. Run ./lab pilot {pid} to verify the new commit.")
