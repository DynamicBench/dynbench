"""Spider2-V Data Engineering Workspace tool sandbox (xlang-ai/Spider2-V).

Seeds /tmp/workspace with the pinned upstream Jupyter task files
(Athletes_summer_games.csv, Athletes_winter_games.csv, allGames.csv, notebook.ipynb)
from evaluation_examples/examples/jupyter/cad93c85-d12d-4ba3-83d7-ba4e3ec3bfcc/,
exposes workspace file + Python execution tools, and reports the normalized
allGames.csv output for deterministic comparison against upstream gold.csv.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

WORKSPACE = Path("/tmp/workspace")


def _safe_path(rel: str) -> Path:
    if not isinstance(rel, str) or not rel.strip():
        raise ValueError("path must be a non-empty relative path")
    clean = rel.strip().lstrip("/")
    target = (WORKSPACE / clean).resolve()
    root = WORKSPACE.resolve()
    if target != root and not target.is_relative_to(root):
        raise ValueError(f"path escapes workspace: {rel!r}")
    return target


class Environment:
    tools = [
        {
            "name": "list_files",
            "description": "List all files in the data workspace directory.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "read_file",
            "description": "Read up to max_lines lines of a text/CSV/notebook file in the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative filename, e.g. 'allGames.csv'."},
                    "max_lines": {"type": "integer", "description": "Maximum lines to return (default 50)."},
                },
                "required": ["path"],
            },
        },
        {
            "name": "write_file",
            "description": "Write UTF-8 text content to a file in the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
        {
            "name": "run_python",
            "description": "Execute a Python 3 script inside /tmp/workspace (stdlib only; returns stdout and stderr).",
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Python 3 source code to execute."}
                },
                "required": ["code"],
            },
        },
    ]

    def __init__(self, task: dict):
        WORKSPACE.mkdir(parents=True, exist_ok=True)
        assets = task.get("assets") or {}
        files_map = (task.get("environment") or {}).get("files") or {}
        for filename, asset_key in files_map.items():
            dest = _safe_path(filename)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(str(assets[asset_key]), encoding="utf-8")

    def call(self, name: str, arguments: dict) -> str:
        if name == "list_files":
            entries = sorted(f"{p.name} ({p.stat().st_size} bytes)" for p in WORKSPACE.iterdir() if p.is_file())
            return "\n".join(entries)
        if name == "read_file":
            p = _safe_path(arguments["path"])
            if not p.is_file():
                raise FileNotFoundError(f"file not found: {arguments['path']}")
            max_lines = int(arguments.get("max_lines", 50))
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
            shown = lines[:max_lines]
            if len(lines) > max_lines:
                shown.append(f"... ({len(lines) - max_lines} more lines)")
            return "\n".join(shown)
        if name == "write_file":
            p = _safe_path(arguments["path"])
            p.write_text(str(arguments["content"]), encoding="utf-8")
            return f"wrote {len(str(arguments['content']))} chars to {arguments['path']}"
        if name == "run_python":
            proc = subprocess.run(
                [sys.executable, "-c", str(arguments["code"])],
                cwd=str(WORKSPACE),
                capture_output=True,
                text=True,
                timeout=15,
            )
            out = (proc.stdout or "") + (("\nSTDERR:\n" + proc.stderr) if proc.stderr else "")
            if proc.returncode != 0:
                raise RuntimeError(f"python exited with {proc.returncode}:\n{out[:500]}")
            return out[:4000] if out.strip() else "(ok, no output)"
        raise KeyError(f"unknown tool: {name}")

    def state(self) -> dict:
        target = WORKSPACE / "allGames.csv"
        if not target.is_file():
            return {"allGames_csv": ""}
        lines = [ln.strip() for ln in target.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n").splitlines() if ln.strip()]
        return {"allGames_csv": "\n".join(lines)}
