#!/usr/bin/env python3
"""Sync single-source developer skills (`skills/<name>/SKILL.md`) to all 4 coding-agent roots.

Discovery roots maintained by this script:
  - Claude Code : .claude/skills/<name>/SKILL.md
  - Codex       : .codex/skills/<name>/SKILL.md AND .agents/skills/<name>/SKILL.md
  - Antigravity : .agents/skills/<name>/SKILL.md
  - Cursor      : .cursor/skills/<name>/SKILL.md AND .cursor/rules/dynbench.mdc

Usage:
  python scripts/harness/sync_agent_skills.py           # sync all mirrors
  python scripts/harness/sync_agent_skills.py --check   # exit non-zero if any mirror is stale/missing
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MIRROR_ROOTS = (
    Path(".claude/skills"),
    Path(".codex/skills"),
    Path(".agents/skills"),
    Path(".cursor/skills"),
)
CURSOR_RULE_PATH = Path(".cursor/rules/dynbench.mdc")


def discover_skills(root: Path) -> list[tuple[str, Path]]:
    skills_dir = root / "skills"
    if not skills_dir.is_dir():
        return []
    found: list[tuple[str, Path]] = []
    for child in sorted(skills_dir.iterdir()):
        skill_md = child / "SKILL.md"
        if child.is_dir() and skill_md.is_file():
            found.append((child.name, skill_md))
    return found


def parse_frontmatter(text: str) -> dict[str, str]:
    match = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.S)
    if not match:
        return {}
    meta: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ":" in line:
            key, val = line.split(":", 1)
            meta[key.strip()] = val.strip()
    return meta


def render_cursor_rule(skills: list[tuple[str, Path]]) -> str:
    bullet_lines = []
    for name, skill_md in skills:
        meta = parse_frontmatter(skill_md.read_text(encoding="utf-8"))
        desc = meta.get("description") or f"DynBench `{name}` workflow."
        bullet_lines.append(
            f"- **`{name}`** (`skills/{name}/SKILL.md`, mirrored at `.cursor/skills/{name}/SKILL.md`): {desc}"
        )
    skill_section = "\n".join(bullet_lines) if bullet_lines else "- (no skills discovered under `skills/`)"
    return (
        "---\n"
        "description: DynBench repository conventions, non-interactive CLI rules, and developer skills\n"
        "alwaysApply: true\n"
        "---\n\n"
        "# DynBench Agent Rules (Generated — do not edit by hand)\n\n"
        "Read `AGENTS.md` first for all non-interactive CLI commands, credential safety rules, and\n"
        "repository guardrails. Never commit `.env`, `.local/`, raw benchmark datasets, or API keys;\n"
        "always reference keys via `key_env`.\n\n"
        "## Repository Developer Skills\n\n"
        "Single source of truth lives under `skills/<name>/SKILL.md` and is synced to `.claude/skills/`,\n"
        "`.codex/skills/`, `.agents/skills/`, `.cursor/skills/`, and this rule via\n"
        "`python scripts/harness/sync_agent_skills.py`:\n\n"
        f"{skill_section}\n\n"
        "## Core Verification Commands\n\n"
        "- Unit tests: `python -m pytest -q`\n"
        "- Schema & capability contracts: `python scripts/ci/check_contracts.py`\n"
        "- Skill mirror parity check: `python scripts/harness/sync_agent_skills.py --check`\n"
        "- Benchmark merge gate: `python scripts/ci/certify_changed.py --base main`\n"
    )


def expected_outputs(root: Path) -> tuple[list[str], dict[Path, str]]:
    skills = discover_skills(root)
    names = [name for name, _ in skills]
    outputs: dict[Path, str] = {}
    for name, src in skills:
        content = src.read_text(encoding="utf-8")
        for mirror_root in MIRROR_ROOTS:
            outputs[mirror_root / name / "SKILL.md"] = content
    outputs[CURSOR_RULE_PATH] = render_cursor_rule(skills)
    return names, outputs


def sync(root: Path, *, check: bool = False) -> dict:
    skill_names, outputs = expected_outputs(root)
    stale: list[str] = []
    synced: list[str] = []
    extra: list[str] = []

    for rel_path, expected in sorted(outputs.items()):
        dest = root / rel_path
        current = dest.read_text(encoding="utf-8") if dest.is_file() else None
        if current != expected:
            if check:
                stale.append(str(rel_path))
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(expected, encoding="utf-8")
                synced.append(str(rel_path))

    # Detect orphaned mirrored SKILL.md files whose source skill was removed.
    expected_set = set(outputs)
    for mirror_root in MIRROR_ROOTS:
        mirror_dir = root / mirror_root
        if not mirror_dir.is_dir():
            continue
        for existing in sorted(mirror_dir.glob("*/SKILL.md")):
            rel = existing.relative_to(root)
            if rel not in expected_set:
                if check:
                    extra.append(str(rel))
                else:
                    existing.unlink()
                    try:
                        existing.parent.rmdir()
                    except OSError:
                        pass
                    synced.append(f"removed:{rel}")

    ok = not stale and not extra
    return {
        "ok": ok,
        "mode": "check" if check else "sync",
        "skills": skill_names,
        "targets": len(outputs),
        "synced": synced,
        "stale": stale,
        "extra": extra,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="verify all mirrors are up to date without writing files")
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root (defaults to checkout root)")
    args = parser.parse_args(argv)
    report = sync(args.root.resolve(), check=args.check)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
