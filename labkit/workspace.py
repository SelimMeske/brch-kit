"""Clone the projects and build one working copy per build configuration.

A working copy is a git worktree at the pinned commit, plus:
  1. setup files    (placeholders for private files, local.properties entries)
  2. common changes (small K1-compatibility patches, applied to every cfg of the project)
  3. conversion     (kapt <-> KSP edits, only for the cfg whose tool differs from the project's own)

The tracked-file diff of the finished working copy is saved as a patch and its hash is
remembered, so every measurement block can check that the code is still exactly as prepared.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import KIT_ROOT, Cfg, Lab
from .util import LabError, log, now_iso, read_json, run, sha256_file, sha256_text, write_json

_FLAGS = {"m": re.M, "s": re.S, "i": re.I}


def _git(args: List[str], cwd: Path, check: bool = True):
    return run(["git", "-c", "advice.detachedHead=false", *args], cwd=cwd, check=check)


# ---- source clones --------------------------------------------------------------

def fetch(lab: Lab, pid: str) -> Path:
    """Clone the project once (all commits, file contents on demand) into work/src/<id>."""
    p = lab.project(pid)
    src = lab.src_path(pid)
    if not (src / ".git").exists():
        lab.src_dir.mkdir(parents=True, exist_ok=True)
        log(f"{pid}: cloning {p['repo']}")
        # A clone can fail for a moment (network, server busy); try again before giving up.
        for attempt in (1, 2, 3):
            cp = run(["git", "clone", "--filter=blob:none", "--no-checkout", p["repo"], str(src)], capture=False, check=False)
            if cp.returncode == 0:
                break
            shutil.rmtree(src, ignore_errors=True)
            if attempt == 3:
                raise LabError(f"{pid}: git clone of {p['repo']} failed three times (exit code {cp.returncode})")
            log(f"{pid}: clone failed (exit code {cp.returncode}), trying again in {20 * attempt} s")
            time.sleep(20 * attempt)
    return src


def resolve_commit(src: Path, commit: str) -> str:
    cp = _git(["rev-parse", "--verify", commit + "^{commit}"], src, check=False)
    if cp.returncode != 0:
        _git(["fetch", "--filter=blob:none", "origin"], src, check=False)
        cp = _git(["rev-parse", "--verify", commit + "^{commit}"], src, check=False)
    if cp.returncode != 0:
        raise LabError(f"Commit {commit} not found in {src}")
    return cp.stdout.strip()


# ---- edits engine ---------------------------------------------------------------

def _expand_files(wc: Path, edit: Dict[str, Any]) -> List[Path]:
    if "file" in edit:
        return [wc / edit["file"]]
    pattern = edit["glob"]
    tracked = _git(["ls-files"], wc).stdout.splitlines()
    return [wc / t for t in tracked if fnmatch.fnmatch(t, pattern)]


def apply_edits(wc: Path, edits: List[Dict[str, Any]], label: str) -> List[str]:
    """Apply regex edits and insist on the expected number of matches.

    Each edit: {"file" | "glob", "find", "replace", "count" | "min", "flags"}.
    A wrong match count means the build files differ from what the edit was written for,
    so the kit stops instead of producing a half-converted project.
    """
    notes = []
    for i, e in enumerate(edits):
        flags = 0
        for ch in e.get("flags", "m"):
            flags |= _FLAGS[ch]
        rx = re.compile(e["find"], flags)
        total = 0
        files = _expand_files(wc, e)
        if "file" in e and not files[0].exists():
            raise LabError(f"{label}: edit {i + 1}: file not found: {e['file']}")
        for f in files:
            text = f.read_text(encoding="utf-8")
            new, n = rx.subn(e["replace"], text)
            if n:
                f.write_text(new, encoding="utf-8")
                total += n
        where = e.get("file") or e.get("glob")
        if "count" in e and total != e["count"]:
            raise LabError(
                f"{label}: edit {i + 1} on {where}: expected {e['count']} match(es) of /{e['find']}/, found {total}. "
                "The build files differ from what the conversion was written for."
            )
        if total < e.get("min", 1 if "count" not in e else 0):
            raise LabError(f"{label}: edit {i + 1} on {where}: no match for /{e['find']}/")
        notes.append(f"{where}: {total} replacement(s) [{e.get('why', e['find'][:40])}]")
    return notes


def _apply_setup(lab: Lab, wc: Path, steps: List[Dict[str, Any]], label: str) -> None:
    for s in steps:
        if "copy" in s:
            src_s, dst_s = s["copy"]
            src = (KIT_ROOT / src_s[4:]) if src_s.startswith("lab:") else (wc / src_s)
            if not src.exists():
                if s.get("optional"):
                    continue
                raise LabError(f"{label}: setup: missing {src_s}")
            dst = wc / dst_s
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
        elif "write" in s:
            dst = wc / s["write"]
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text("\n".join(s["lines"]) + "\n", encoding="utf-8")
        elif "mkdir" in s:
            (wc / s["mkdir"]).mkdir(parents=True, exist_ok=True)
        else:
            raise LabError(f"{label}: unknown setup step {s}")


def tracked_diff(wc: Path, volatile: Optional[List[str]] = None) -> str:
    """Diff of tracked files against the commit. `volatile` globs are left out: files that
    the build itself rewrites (exported database schemas, lock files) are not code changes."""
    args = ["diff", "HEAD", "--", "."]
    for g in volatile or []:
        args.append(f":(exclude,glob){g}")
    return _git(args, wc).stdout


def touched_lines(wc: Path, volatile: Optional[List[str]] = None) -> int:
    """Changed source lines against the commit: per file, the larger of added and deleted lines.
    A modified line counts once, which is how the proposal's "about ten changed lines" is meant."""
    args = ["diff", "--numstat", "HEAD", "--", "."]
    for g in volatile or []:
        args.append(f":(exclude,glob){g}")
    total = 0
    for line in _git(args, wc).stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            total += max(int(parts[0]), int(parts[1]))
    return total


def dirty_files(wc: Path) -> List[str]:
    out = _git(["status", "--porcelain", "--untracked-files=no"], wc).stdout
    return [l[3:] for l in out.splitlines() if l.strip()]


# ---- working copies ---------------------------------------------------------------

def recipe_hash(lab: Lab, cfg: Cfg, skip_common: bool = False) -> str:
    """Fingerprint of everything that defines the working copy of one cfg.

    It covers the commit, the setup steps, the common changes and, for a converted cfg, the
    conversion, including the contents of the patch and overlay files they name. When
    config/projects.json or a patch file changes, the fingerprint changes and the working copy
    is rebuilt on its next use.
    """
    p = lab.pcfg(cfg)
    spec = {
        "commit": cfg.commit,
        "setup": p.get("setup", []),
        "common": None if skip_common else (p.get("common") or {}),
        "convert": (p.get("convert") or {}) if cfg.converted else None,
        "volatile_paths": p.get("volatile_paths"),
        "change_file": p.get("change_file"),
    }
    named: List[str] = []
    for part in ("common", "convert"):
        sec = spec.get(part) or {}
        if sec.get("patch"):
            named.append(str(sec["patch"]))
    for step in list(spec["setup"]) + list((spec.get("convert") or {}).get("setup") or []):
        src = (step.get("copy") or [""])[0]
        if str(src).startswith("lab:"):
            named.append(str(src)[4:])
    contents = {n: (sha256_file(KIT_ROOT / n) if (KIT_ROOT / n).is_file() else None) for n in sorted(set(named))}
    return sha256_text(json.dumps({"spec": spec, "files": contents}, sort_keys=True, default=str))


def prepared_info(lab: Lab, cfg: Cfg) -> Optional[Dict[str, Any]]:
    f = lab.wc_path(cfg) / ".lab-prepared.json"
    return read_json(f) if f.exists() else None


def prepare(lab: Lab, cfg: Cfg, force: bool = False, quiet: bool = False, skip_common: bool = False) -> Path:
    """Create (or rebuild) the working copy of one cfg."""
    p = lab.pcfg(cfg)
    label = cfg.key
    src = fetch(lab, cfg.project)
    commit = resolve_commit(src, cfg.commit)
    wc = lab.wc_path(cfg)
    info = prepared_info(lab, cfg)
    volatile = p.get("volatile_paths")
    recipe = recipe_hash(lab, cfg, skip_common)
    if (info and not force and info.get("commit") == commit and info.get("recipe") == recipe
            and info.get("diff_sha256") == sha256_text(tracked_diff(wc, volatile))):
        return wc
    if info and not force and not quiet and info.get("recipe") != recipe:
        log(f"{label}: its definition changed (config or patch files), rebuilding the working copy")

    if (wc / ".git").exists():
        _git(["reset", "--hard", "-q", commit], wc)
    else:
        wc.parent.mkdir(parents=True, exist_ok=True)
        _git(["worktree", "prune"], src, check=False)
        _git(["worktree", "add", "--force", "--detach", str(wc), commit], src)
    if not quiet:
        log(f"{label}: working copy at {commit[:8]}")

    _apply_setup(lab, wc, p.get("setup", []), label)

    notes: List[str] = []
    common = {} if skip_common else (p.get("common") or {})
    if common.get("patch"):
        patch = KIT_ROOT / common["patch"]
        cp = _git(["apply", "--whitespace=nowarn", str(patch)], wc, check=False)
        if cp.returncode != 0:
            raise LabError(f"{label}: patch {common['patch']} does not apply at {commit[:8]}:\n{cp.stderr.strip()[-800:]}")
        notes.append(f"patch {common['patch']}")
    if common.get("edits"):
        notes += apply_edits(wc, common["edits"], label + " (common)")
    common_lines = touched_lines(wc, volatile)

    if cfg.converted:
        conv = p.get("convert")
        if not conv or not (conv.get("edits") or conv.get("patch")):
            raise LabError(f"{label}: no kapt/KSP conversion is defined for this project")
        if conv.get("edits"):
            notes += apply_edits(wc, conv["edits"], label + f" (to {cfg.tool})")
        if conv.get("patch"):
            # applied after the edits; for changes that are easier to keep as a diff
            patch = KIT_ROOT / conv["patch"]
            cp = _git(["apply", "--whitespace=nowarn", str(patch)], wc, check=False)
            if cp.returncode != 0:
                raise LabError(f"{label}: conversion patch {conv['patch']} does not apply at {commit[:8]}:\n{cp.stderr.strip()[-800:]}")
            notes.append(f"conversion patch {conv['patch']}")
        _apply_setup(lab, wc, conv.get("setup", []), label)

    diff = tracked_diff(wc, volatile)
    lab.variant_patch_dir.mkdir(parents=True, exist_ok=True)
    patch_file = lab.variant_patch_dir / f"{cfg.project}__{cfg.wc_name}.patch"
    patch_file.write_text(diff, encoding="utf-8")
    total_lines = touched_lines(wc, volatile)
    change_file = p.get("change_file")
    if change_file and not (wc / change_file).exists():
        raise LabError(
            f"{label}: the file for the incremental scenarios does not exist at this commit: {change_file}\n"
            f"Choose another one with:  ./lab pick-file {cfg.project}"
        )
    write_json(
        wc / ".lab-prepared.json",
        {
            "project": cfg.project,
            "cfg": cfg.wc_name,
            "commit": commit,
            "prepared_at": now_iso(),
            "recipe": recipe,
            "diff_sha256": sha256_text(diff),
            "changed_lines_total": total_lines,
            "changed_lines_common": common_lines,
            "notes": notes,
            "skip_common": skip_common,
            "patch_file": str(patch_file),
        },
    )
    _exclude_marker(wc)
    return wc


def _exclude_marker(wc: Path) -> None:
    """Keep the kit's marker file out of `git status` without touching the project's .gitignore."""
    cp = _git(["rev-parse", "--git-path", "info/exclude"], wc, check=False)
    if cp.returncode != 0:
        return
    excl = Path(cp.stdout.strip())
    if not excl.is_absolute():
        excl = wc / excl
    excl.parent.mkdir(parents=True, exist_ok=True)
    cur = excl.read_text(encoding="utf-8") if excl.exists() else ""
    if ".lab-prepared.json" not in cur:
        excl.write_text(cur + ("\n" if cur and not cur.endswith("\n") else "") + ".lab-prepared.json\n", encoding="utf-8")


def ensure_clean(lab: Lab, cfg: Cfg) -> bool:
    """Return True when the working copy is exactly as prepared; rebuild it otherwise."""
    info = prepared_info(lab, cfg)
    wc = lab.wc_path(cfg)
    volatile = lab.pcfg(cfg).get("volatile_paths")
    if not info or not (wc / ".git").exists():
        prepare(lab, cfg, force=True, quiet=True)  # first use on this machine: nothing was changed
        return True
    if info.get("recipe") != recipe_hash(lab, cfg):
        log(f"{cfg.key}: its definition changed (config or patch files), rebuilding the working copy")
        prepare(lab, cfg, force=True, quiet=True)
        return False
    if info.get("diff_sha256") == sha256_text(tracked_diff(wc, volatile)):
        return True
    log(f"{cfg.key}: working copy changed since preparation, rebuilding it")
    prepare(lab, cfg, force=True, quiet=True)
    return False


def remove(lab: Lab, cfg: Cfg) -> None:
    wc = lab.wc_path(cfg)
    src = lab.src_path(cfg.project)
    if wc.exists() and (src / ".git").exists():
        _git(["worktree", "remove", "--force", str(wc)], src, check=False)
    if wc.exists():
        shutil.rmtree(wc, ignore_errors=True)


def kotlin_version_at(lab: Lab, pid: str, commit: str) -> Optional[str]:
    """Kotlin version declared at a commit, read from the file named in the project config."""
    spec = lab.project(pid).get("kotlin_version")
    if not spec:
        return None
    src = lab.src_path(pid)
    cp = _git(["show", f"{commit}:{spec['file']}"], src, check=False)
    if cp.returncode != 0:
        return None
    m = re.search(spec["regex"], cp.stdout, re.M)
    return m.group(1) if m else None


def disk_free_gb(path: Path) -> float:
    path.mkdir(parents=True, exist_ok=True)
    st = os.statvfs(str(path))
    return st.f_bavail * st.f_frsize / 1e9
