#!/usr/bin/python3 -B
"""Deterministic integrity & always-on byte-budget linter for the ~/.agents hub repository."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import stat
import sys

sys.dont_write_bytecode = True

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
from _hygiene_patterns import parse_yaml_strict_safe  # noqa: E402

try:
    import yaml  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - PyYAML is installed in ~/.local/share/agent-tools/venv
    yaml = None

# Antigravity silently truncates any rule file over 24,000 bytes on line boundaries.
DEFAULT_WARN_BYTES = 20_000
DEFAULT_MAX_BYTES = 22_500

_FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---(?:\n|\Z)", re.DOTALL)
_AT_INCLUDE_RE = re.compile(r"@\[[^\]]*\]\(([^)]+)\)")
_AGENTS_REF_RE = re.compile(r"~/\.agents/([^\s`\"'()\[\],;:!—–«»“”]+)")
_DYNAMIC_CHARS = frozenset("*?{}<>$")


def _resolve_contained_file(repo: Path, candidate: Path, label: str, errors: list[str]) -> Path | None:
    """Resolve candidate strictly inside repo before reading; fail closed on missing/escaped symlinks."""
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as error:
        errors.append(f"{label}: unreadable or dangling symlink ({error})")
        return None
    if not resolved.is_relative_to(repo):
        errors.append(f"{label}: symlink resolves outside --repo")
        return None
    return resolved


def _resolve_include_target(repo: Path, current_file: Path, raw_target: str) -> Path | None:
    """Resolve an @[label](path) include strictly inside repo (mapping leading ~/.agents/ into repo)."""
    target_str = raw_target.strip()
    if not target_str:
        return None
    if target_str.startswith("~/.agents/"):
        cand = repo / target_str[len("~/.agents/"):]
    else:
        raw_path = Path(target_str)
        if raw_path.is_absolute() or target_str.startswith("~"):
            cand = raw_path.expanduser()
        else:
            cand = current_file.parent / raw_path
    try:
        resolved = cand.resolve(strict=False)
    except OSError:
        return None
    if not resolved.is_relative_to(repo):
        return None
    return resolved


def _validate_at_include_match(
    repo: Path,
    resolved_doc: Path,
    rel_doc: str,
    text: str,
    match: re.Match[str],
    errors: list[str],
) -> Path | None:
    """Validate one @[label](target) include without echoing the untrusted target string."""
    line_no = text.count("\n", 0, match.start()) + 1
    target_str = match.group(1).strip()
    target = _resolve_include_target(repo, resolved_doc, target_str)
    if target is None:
        errors.append(f"{rel_doc}:{line_no}: @[...] include escapes --repo or is invalid")
        return None
    if not target.exists():
        errors.append(f"{rel_doc}:{line_no}: broken @[...] include target")
        return None
    try:
        if not stat.S_ISREG(os.stat(target).st_mode):
            errors.append(f"{rel_doc}:{line_no}: @[...] include target is not a regular file")
            return None
    except OSError as error:
        errors.append(f"{rel_doc}:{line_no}: unreadable @[...] include target ({type(error).__name__})")
        return None
    return target


def _expanded_file_bytes(
    repo: Path,
    file_path: Path,
    *,
    visited: frozenset[Path],
    errors: list[str],
) -> int:
    """Recursively measure UTF-8 bytes of file_path plus nested @[label](path) includes with containment & cycle checks."""
    try:
        label = str(file_path.relative_to(repo))
    except ValueError:
        label = str(file_path)
    resolved = _resolve_contained_file(repo, file_path, label, errors)
    if resolved is None:
        return 0
    rel = str(resolved.relative_to(repo))
    try:
        st = os.stat(resolved)
        if not stat.S_ISREG(st.st_mode):
            errors.append(f"{rel}: include target is not a regular file")
            return 0
        raw = resolved.read_bytes()
        text = raw.decode("utf-8", errors="strict")
    except (OSError, UnicodeDecodeError) as error:
        errors.append(f"{rel}: unreadable as UTF-8 ({error})")
        return 0

    total = len(raw)
    next_visited = visited | {resolved}
    for match in _AT_INCLUDE_RE.finditer(text):
        line_no = text.count("\n", 0, match.start()) + 1
        target = _validate_at_include_match(repo, resolved, rel, text, match, errors)
        if target is None:
            continue
        if target in next_visited:
            errors.append(f"{rel}:{line_no}: recursive @[...] include cycle")
            continue
        total += _expanded_file_bytes(repo, target, visited=next_visited, errors=errors)
    return total


def check_agents_budget(
    repo: Path,
    *,
    warn_bytes: int = DEFAULT_WARN_BYTES,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> tuple[int, list[str], list[str]]:
    """Validate AGENTS.md UTF-8 byte size (including nested @[...] includes) against warn/max budgets."""
    repo = repo.resolve()
    agents_md = repo / "AGENTS.md"
    if not agents_md.exists() and not agents_md.is_symlink():
        return 0, [], ["AGENTS.md is missing"]
    errors: list[str] = []
    total_bytes = _expanded_file_bytes(repo, agents_md, visited=frozenset(), errors=errors)
    warnings: list[str] = []
    if total_bytes > max_bytes:
        errors.append(
            f"AGENTS.md is {total_bytes} bytes (> {max_bytes} byte hard limit; Antigravity truncates at 24,000 bytes)"
        )
    elif total_bytes > warn_bytes:
        warnings.append(
            f"AGENTS.md is {total_bytes} bytes (> {warn_bytes} byte target; keep margin under 24,000-byte cap)"
        )
    return total_bytes, warnings, errors


def _parse_frontmatter(text: str) -> tuple[dict[str, object] | None, str | None]:
    """Parse strict single-document YAML frontmatter rejecting duplicate keys without quoting untrusted source."""
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return None, "missing or malformed YAML frontmatter"
    if yaml is None:
        return None, "PyYAML not available in current interpreter; run via ~/.local/share/agent-tools/venv/bin/python"
    docs, err_msg = parse_yaml_strict_safe(yaml, match.group(1), multi_doc=False)
    if docs is None:
        return None, f"malformed YAML frontmatter ({err_msg})"
    loaded = docs[0]
    if not isinstance(loaded, dict):
        return None, "malformed YAML frontmatter (top-level mapping required)"
    return {str(k): v for k, v in loaded.items()}, None


def check_skills_frontmatter(repo: Path) -> list[str]:
    """Ensure every skills/<name>/ directory has contained valid SKILL.md YAML frontmatter."""
    repo = repo.resolve()
    skills_dir = repo / "skills"
    if not skills_dir.exists() and not skills_dir.is_symlink():
        return ["skills/ directory is missing"]
    errors: list[str] = []
    resolved_skills = _resolve_contained_file(repo, skills_dir, "skills", errors)
    if resolved_skills is None:
        return errors
    if not resolved_skills.is_dir():
        return ["skills/ is not a directory"]
    try:
        entries = sorted(resolved_skills.iterdir())
    except OSError as error:
        return [f"skills/: unreadable ({error})"]

    for entry in entries:
        if entry.name.startswith(("_", ".")):
            continue
        if not entry.is_dir():
            continue
        entry_resolved = _resolve_contained_file(repo, entry, f"skills/{entry.name}", errors)
        if entry_resolved is None:
            continue
        skill_md = entry_resolved / "SKILL.md"
        if not skill_md.exists() and not skill_md.is_symlink():
            errors.append(f"skills/{entry.name}: missing SKILL.md")
            continue
        resolved_md = _resolve_contained_file(repo, skill_md, f"skills/{entry.name}/SKILL.md", errors)
        if resolved_md is None:
            continue
        if not resolved_md.is_file():
            errors.append(f"skills/{entry.name}/SKILL.md: not a regular file")
            continue
        try:
            text = resolved_md.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            errors.append(f"skills/{entry.name}/SKILL.md: unreadable ({error})")
            continue
        fields, parse_err = _parse_frontmatter(text)
        if fields is None:
            errors.append(f"skills/{entry.name}/SKILL.md: {parse_err}")
            continue
        name_val = fields.get("name")
        if not isinstance(name_val, str) or name_val != entry.name:
            errors.append(
                f"skills/{entry.name}/SKILL.md: frontmatter 'name' does not match directory '{entry.name}'"
            )
        desc_val = fields.get("description")
        if not isinstance(desc_val, str) or not desc_val.strip():
            errors.append(f"skills/{entry.name}/SKILL.md: empty, missing, or non-string frontmatter description")
    return errors


def check_dangling_symlinks(repo: Path) -> list[str]:
    """Fail closed if skills/ or hooks/ escapes --repo, contains dangling symlinks, or has unreadable directories."""
    repo = repo.resolve()
    errors: list[str] = []
    for subdir_name in ("skills", "hooks"):
        subdir = repo / subdir_name
        if subdir.is_symlink() and not subdir.exists():
            errors.append(f"dangling symlink: {subdir_name}")
            continue
        if not subdir.exists():
            continue
        resolved_sub = _resolve_contained_file(repo, subdir, subdir_name, errors)
        if resolved_sub is None or not resolved_sub.is_dir():
            continue

        def _on_walk_error(err: OSError) -> None:
            errors.append(f"unreadable path during symlink scan: {err}")

        for root_str, dirnames, filenames in os.walk(resolved_sub, followlinks=False, onerror=_on_walk_error):
            root_path = Path(root_str)
            for name in (*dirnames, *filenames):
                cand = root_path / name
                if cand.is_symlink() and not cand.exists():
                    errors.append(f"dangling symlink: {cand.relative_to(repo)}")
    return errors


def _collect_hub_docs(repo: Path, errors: list[str]) -> list[Path]:
    """Collect AGENTS.md, workflow/*.md, and skills/**/*.md fail-closed on unreadable directories."""
    docs: list[Path] = []
    agents_md = repo / "AGENTS.md"
    if agents_md.exists() or agents_md.is_symlink():
        docs.append(agents_md)

    workflow_dir = repo / "workflow"
    if workflow_dir.exists() or workflow_dir.is_symlink():
        resolved_wf = _resolve_contained_file(repo, workflow_dir, "workflow", errors)
        if resolved_wf is not None and resolved_wf.is_dir():
            try:
                docs.extend(sorted(p for p in resolved_wf.iterdir() if p.suffix == ".md"))
            except OSError as error:
                errors.append(f"workflow/: unreadable ({error})")

    skills_dir = repo / "skills"
    if skills_dir.exists() or skills_dir.is_symlink():
        resolved_skills = _resolve_contained_file(repo, skills_dir, "skills", errors)
        if resolved_skills is not None and resolved_skills.is_dir():
            def _on_walk_error(err: OSError) -> None:
                errors.append(f"unreadable path during reference scan: {err}")

            for root_str, dirnames, filenames in os.walk(resolved_skills, followlinks=False, onerror=_on_walk_error):
                dirnames[:] = sorted(d for d in dirnames if not d.startswith(("_", ".")))
                root_path = Path(root_str)
                for fname in sorted(filenames):
                    if fname.endswith(".md"):
                        docs.append(root_path / fname)
    return docs


def check_literal_hub_references(repo: Path) -> list[str]:
    """Verify every literal ~/.agents/<path> reference in AGENTS.md, workflow/*.md, and skills/**/*.md exists inside repo."""
    repo = repo.resolve()
    errors: list[str] = []
    doc_paths = _collect_hub_docs(repo, errors)

    seen: set[tuple[str, str]] = set()
    for doc in doc_paths:
        rel_doc = str(doc.relative_to(repo))
        resolved_doc = _resolve_contained_file(repo, doc, rel_doc, errors)
        if resolved_doc is None or not resolved_doc.is_file():
            continue
        try:
            text = resolved_doc.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            errors.append(f"{rel_doc}: unreadable ({error})")
            continue
        for inc_match in _AT_INCLUDE_RE.finditer(text):
            _validate_at_include_match(repo, resolved_doc, rel_doc, text, inc_match, errors)
        scan_text = _AT_INCLUDE_RE.sub(" ", text)
        for match in _AGENTS_REF_RE.finditer(scan_text):
            raw_group = match.group(1)
            if "..." in raw_group:
                continue
            raw_ref = raw_group
            if raw_ref.endswith("**") and not raw_ref.endswith("/**"):
                raw_ref = raw_ref.rstrip("*")
            if raw_ref.endswith(">") and "<" not in raw_ref:
                raw_ref = raw_ref[:-1]
            raw_ref = raw_ref.rstrip(".")
            if not raw_ref or any(ch in _DYNAMIC_CHARS for ch in raw_ref):
                continue
            target = (repo / raw_ref).resolve(strict=False)
            if not target.is_relative_to(repo) or not target.exists():
                key = (rel_doc, raw_ref)
                if key not in seen:
                    seen.add(key)
                    errors.append(f"{rel_doc}: broken literal reference ~/.agents/{raw_ref}")
    return errors


def check_hub(
    repo: Path,
    *,
    warn_bytes: int = DEFAULT_WARN_BYTES,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> tuple[int, list[str], list[str]]:
    repo = repo.resolve()
    total_bytes, warnings, errors = check_agents_budget(repo, warn_bytes=warn_bytes, max_bytes=max_bytes)
    errors.extend(check_skills_frontmatter(repo))
    errors.extend(check_dangling_symlinks(repo))
    errors.extend(check_literal_hub_references(repo))
    return total_bytes, warnings, list(dict.fromkeys(errors))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1], help="Path to ~/.agents root.")
    parser.add_argument("--warn-bytes", type=int, default=DEFAULT_WARN_BYTES, help="Warn above this AGENTS.md UTF-8 byte count.")
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES, help="Fail above this AGENTS.md UTF-8 byte count.")
    args = parser.parse_args(argv)
    if args.warn_bytes <= 0 or args.max_bytes <= 0 or args.warn_bytes > args.max_bytes:
        parser.error("--warn-bytes and --max-bytes must be positive with --warn-bytes <= --max-bytes.")

    total_bytes, warnings, errors = check_hub(args.repo, warn_bytes=args.warn_bytes, max_bytes=args.max_bytes)
    for w in warnings:
        print(f"WARN: {w}")
    for e in errors:
        print(f"FAIL: {e}")
    if errors:
        print(f"agents-hub-check: FAIL ({len(errors)} error(s); AGENTS.md={total_bytes} bytes)")
        return 1
    status = "WARN" if warnings else "PASS"
    print(f"agents-hub-check: {status} (AGENTS.md={total_bytes} bytes / {args.max_bytes} max)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
