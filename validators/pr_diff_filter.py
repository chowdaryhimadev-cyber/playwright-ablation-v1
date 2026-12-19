"""PR-diff filtering for selecting impacted Playwright specs."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

_GLOBAL_CONFIG_NAMES = frozenset(
    {
        "playwright.config.ts",
        "playwright.config.js",
        "playwright.config.mjs",
        "playwright.config.cjs",
        "package.json",
        "tsconfig.json",
    }
)
_IMPORT_RE = re.compile(
    r"""(?:import\s+[\s\S]*?\s+from\s+|require\s*\(\s*)['"]([^'"]+)['"]""",
    re.MULTILINE,
)


def _norm_rel(p: str | Path, repo_root: Path | None = None) -> str:
    raw = str(p).replace("\\", "/")
    if repo_root is not None:
        try:
            rel = Path(p).resolve().relative_to(repo_root.resolve())
            return str(rel).replace("\\", "/")
        except Exception:
            pass
    return raw.lstrip("./")


def _module_stem(path_str: str) -> str:
    name = Path(path_str).name.lower()
    for suffix in (
        ".spec.ts",
        ".test.ts",
        ".spec.js",
        ".test.js",
        "page.ts",
        "page.js",
        ".tsx",
        ".ts",
        ".jsx",
        ".js",
    ):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    return re.sub(r"[^a-z0-9]+", "", name)


def get_changed_files(base_ref: str, repo_root: Path | None = None) -> list[str]:
    """Return changed file paths from `git diff --name-only <base_ref>...HEAD` safely."""
    cwd = str(repo_root.resolve()) if repo_root else None
    try:
        proc = subprocess.run(
            ["git", "diff", "--name-only", f"{base_ref}...HEAD"],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if proc.returncode != 0:
            return []
        return [line.strip().replace("\\", "/") for line in proc.stdout.splitlines() if line.strip()]
    except Exception:
        return []


def _extract_local_imports(file_path: Path) -> list[Path]:
    if not file_path.exists() or not file_path.is_file():
        return []
    try:
        text = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    resolved: list[Path] = []
    for match in _IMPORT_RE.finditer(text):
        specifier = match.group(1).strip()
        if not specifier.startswith("."):
            continue
        base = (file_path.parent / specifier).resolve()
        candidates = [base]
        if base.suffix == ".js":
            candidates.append(base.with_suffix(".ts"))
        elif not base.suffix:
            candidates.extend([base.with_suffix(".ts"), base.with_suffix(".tsx"), base.with_suffix(".js"), base / "index.ts"])
        for cand in candidates:
            if cand.exists() and cand.is_file():
                resolved.append(cand)
                break
    return resolved


def filter_specs_by_changed_files(
    spec_paths: list[Path],
    changed_files: list[str],
    repo_root: Path | None = None,
    *,
    base_ref: str = "",
) -> dict[str, Any]:
    """Filter Playwright specs impacted by changed files (direct, 1-hop POM import, stem, or global config)."""
    norm_changed = [_norm_rel(c, repo_root) for c in changed_files if str(c).strip()]
    changed_basenames = {Path(c).name.lower() for c in norm_changed}
    changed_set = {c.lower() for c in norm_changed}
    changed_stems = {s for c in norm_changed if (s := _module_stem(c)) and len(s) >= 3}

    if any(Path(c).name.lower() in _GLOBAL_CONFIG_NAMES for c in norm_changed):
        selected = [str(p) for p in spec_paths]
        return {
            "base_ref": base_ref,
            "changed_files": norm_changed,
            "selected_specs": selected,
            "skipped_specs": [],
            "reasons": {str(p): "global_config_changed" for p in spec_paths},
            "run_all": True,
        }

    selected_specs: list[str] = []
    skipped_specs: list[str] = []
    reasons: dict[str, str] = {}

    for sp in spec_paths:
        sp_path = Path(sp)
        sp_rel = _norm_rel(sp_path, repo_root).lower()
        sp_base = sp_path.name.lower()
        matched_reason: str | None = None

        # 1. Direct match
        if sp_rel in changed_set or sp_base in changed_basenames:
            matched_reason = "direct_spec_changed"
        else:
            # 2. Import / 1-hop POM match
            direct_imports = _extract_local_imports(sp_path)
            hop_imports: list[Path] = list(direct_imports)
            for imp in direct_imports:
                hop_imports.extend(_extract_local_imports(imp))
            for imp in hop_imports:
                imp_rel = _norm_rel(imp, repo_root).lower()
                imp_base = imp.name.lower()
                if imp_rel in changed_set or imp_base in changed_basenames:
                    matched_reason = f"imported_pom_changed:{imp.name}"
                    break

        # 3. Module / stem match
        if matched_reason is None:
            sp_stem = _module_stem(sp_path.name)
            if sp_stem and sp_stem in changed_stems:
                matched_reason = f"module_stem_match:{sp_stem}"

        if matched_reason is not None:
            selected_specs.append(str(sp_path))
            reasons[str(sp_path)] = matched_reason
        else:
            skipped_specs.append(str(sp_path))

    return {
        "base_ref": base_ref,
        "changed_files": norm_changed,
        "selected_specs": selected_specs,
        "skipped_specs": skipped_specs,
        "reasons": reasons,
        "run_all": False,
    }
