"""Static facts about the source code: module characteristics and widely used files.

Counting rule (the same as Table 4.1 of the proposal): all non-test source sets of every
Gradle module, build logic excluded.
"""
from __future__ import annotations

import collections
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_SKIP_DIR = re.compile(r"(^|/)(build|\.gradle|\.git|\.idea|\.kotlin|node_modules)(/|$)")
_TEST_SET = re.compile(r"^(test|androidTest|sharedTest|testShared|test-common|testFixtures|benchmark|screenshotTest)|Test$|^test[A-Z]|^androidTest[A-Z]")
_BUILD_LOGIC = re.compile(r"(^|/)(build-logic|buildSrc|plugins)(/|$)")
_PROCESSOR_ANN = re.compile(
    r"@(Entity|Dao|Database|Module|Inject|HiltViewModel|AndroidEntryPoint|HiltAndroidApp|JsonClass|Provides|Binds|Component|GlideModule|AssistedInject|HiltWorker)\b"
)
_PKG = re.compile(r"^\s*package\s+([\w.]+)", re.M)
_DECL = re.compile(r"^(?:(?:public|internal|open|abstract|sealed|data|enum|annotation|value|inline|fun)\s+)*(?:class|interface|object)\s+(\w+)", re.M)
_IMPORT = re.compile(r"^\s*import\s+([\w.]+)", re.M)


def module_dirs(root: Path) -> Dict[str, Path]:
    """Gradle module path (':core:data') -> directory, found by build files."""
    out: Dict[str, Path] = {}
    for d, dirs, files in os.walk(root):
        rel = os.path.relpath(d, root).replace(os.sep, "/")
        rel = "" if rel == "." else rel
        if _SKIP_DIR.search(rel + "/") or _BUILD_LOGIC.search(rel + "/"):
            dirs[:] = []
            continue
        if any(f in ("build.gradle", "build.gradle.kts") for f in files):
            out[":" + rel.replace("/", ":") if rel else ":"] = Path(d)
    return out


def _source_files(module_dir: Path, nested: List[Path]) -> List[Tuple[str, Path]]:
    """(source set, file) for .kt and .java files of one module, excluding nested modules and tests."""
    out = []
    src = module_dir / "src"
    if not src.is_dir():
        return out
    for d, dirs, files in os.walk(src):
        dp = Path(d)
        if any(n == dp or n in dp.parents for n in nested):
            dirs[:] = []
            continue
        rel = dp.relative_to(src).parts
        if not rel:
            continue
        if _TEST_SET.search(rel[0]):
            dirs[:] = []
            continue
        for f in files:
            if f.endswith((".kt", ".java")):
                out.append((rel[0], dp / f))
    return out


def characteristics(root: Path) -> List[Dict[str, Any]]:
    """One row per Gradle module with size and content measures."""
    mods = module_dirs(root)
    rows = []
    for mpath, mdir in sorted(mods.items()):
        nested = [d for p2, d in mods.items() if p2 != mpath and mdir in d.parents]
        files = _source_files(mdir, nested)
        kt = [f for _s, f in files if f.suffix == ".kt"]
        java = [f for _s, f in files if f.suffix == ".java"]
        kt_lines = 0
        compose_files = 0
        annotated_files = 0
        for f in kt:
            try:
                text = f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            kt_lines += text.count("\n") + 1
            if "androidx.compose" in text or "@Composable" in text:
                compose_files += 1
            if _PROCESSOR_ANN.search(text):
                annotated_files += 1
        java_lines = 0
        for f in java:
            try:
                java_lines += f.read_text(encoding="utf-8", errors="replace").count("\n") + 1
            except OSError:
                pass
        build_text = ""
        for name in ("build.gradle.kts", "build.gradle"):
            bf = mdir / name
            if bf.exists():
                build_text = bf.read_text(encoding="utf-8", errors="replace")
                break
        rows.append(
            {
                "module": mpath,
                "kotlin_files": len(kt),
                "java_files": len(java),
                "kotlin_lines": kt_lines,
                "java_lines": java_lines,
                "compose_files": compose_files,
                "compose_share": round(compose_files / len(kt), 3) if kt else 0.0,
                "processor_annotated_files": annotated_files,
                "android": int(bool(re.search(r"com\.android\.|android\s*\{|libs\.plugins\.android|nowinandroid\.android", build_text))),
                "declares_ksp": int(bool(re.search(r"\bksp\b", build_text))),
                "declares_kapt": int(bool(re.search(r"\bkapt\b", build_text))),
            }
        )
    return rows


def rank_change_files(root: Path, top: int = 15) -> List[Dict[str, Any]]:
    """Kotlin files ordered by how many other Kotlin files import a declaration from them."""
    mods = module_dirs(root)
    file_mod: Dict[Path, str] = {}
    for mpath, mdir in mods.items():
        nested = [d for p2, d in mods.items() if p2 != mpath and mdir in d.parents]
        for _s, f in _source_files(mdir, nested):
            if f.suffix == ".kt":
                file_mod[f] = mpath
    decls: Dict[Path, set] = {}
    imports: Dict[Path, set] = {}
    meta: Dict[Path, Tuple[int, bool]] = {}
    for f in file_mod:
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        m = _PKG.search(text)
        pkg = m.group(1) if m else ""
        decls[f] = {f"{pkg}.{n}" for n in _DECL.findall(text)}
        imports[f] = set(_IMPORT.findall(text))
        meta[f] = (text.count("\n") + 1, bool(_PROCESSOR_ANN.search(text)) or "@Composable" in text)
    owner: Dict[str, Path] = {}
    for f, ds in decls.items():
        for d in ds:
            owner.setdefault(d, f)
    count: collections.Counter = collections.Counter()
    using_mods: Dict[Path, set] = collections.defaultdict(set)
    for f, imps in imports.items():
        seen = set()
        for i in imps:
            o = owner.get(i)
            if o is not None and o != f and o not in seen:
                seen.add(o)
                count[o] += 1
                using_mods[o].add(file_mod[f])
    rows = []
    for f, c in count.most_common(top):
        rows.append(
            {
                "file": str(f.relative_to(root)).replace(os.sep, "/"),
                "module": file_mod[f],
                "importers": c,
                "importing_modules": len(using_mods[f]),
                "lines": meta[f][0],
                "annotated": meta[f][1],
            }
        )
    return rows


def pick_change_file(root: Path) -> Optional[str]:
    """Most widely imported Kotlin file without processor or Compose annotations.

    Among the ten most imported files, a file used by more modules is preferred, so that in
    a multi-module project the public change reaches other modules.
    """
    rows = [r for r in rank_change_files(root, 40) if not r["annotated"]]
    if not rows:
        return None
    head = rows[:10]
    head.sort(key=lambda r: (-r["importing_modules"], -r["importers"]))
    return head[0]["file"]
