"""MCPMark Filesystem tool sandbox (eval-sys/mcpmark).

Serves faithful MCP Filesystem tools over an isolated /tmp/workspace seeded from
the pinned upstream file_context.zip archive, and reports exact verification state
matching tasks/filesystem/easy/file_context/uppercase/verify.py.
"""
from __future__ import annotations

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
            "name": "list_directory",
            "description": "List files and subdirectories inside a workspace directory (pass '.' for the workspace root).",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Relative directory path, e.g. '.' or 'uppercase'."}},
                "required": ["path"],
            },
        },
        {
            "name": "read_file",
            "description": "Read the UTF-8 text contents of a file in the workspace.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Relative file path, e.g. 'file_01.txt'."}},
                "required": ["path"],
            },
        },
        {
            "name": "create_directory",
            "description": "Create a directory (and parents if needed) inside the workspace.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Relative directory path to create, e.g. 'uppercase'."}},
                "required": ["path"],
            },
        },
        {
            "name": "write_file",
            "description": "Write UTF-8 text content to a file inside the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path, e.g. 'uppercase/file_01.txt'."},
                    "content": {"type": "string", "description": "UTF-8 text content to write."},
                },
                "required": ["path", "content"],
            },
        },
    ]

    def __init__(self, task: dict):
        WORKSPACE.mkdir(parents=True, exist_ok=True)
        self.originals: dict[str, str] = {}
        assets = task.get("assets") or {}
        files_map = (task.get("environment") or {}).get("files") or {}
        for filename, asset_key in files_map.items():
            text = str(assets[asset_key])
            dest = _safe_path(filename)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text, encoding="utf-8")
            self.originals[filename] = text

    def call(self, name: str, arguments: dict) -> str:
        if name == "list_directory":
            p = _safe_path(arguments["path"])
            if not p.exists() or not p.is_dir():
                raise FileNotFoundError(f"directory not found: {arguments['path']}")
            entries = sorted(
                (("[DIR] " if c.is_dir() else "[FILE] ") + c.name) for c in p.iterdir()
            )
            return "\n".join(entries) if entries else "(empty directory)"
        if name == "read_file":
            p = _safe_path(arguments["path"])
            if not p.is_file():
                raise FileNotFoundError(f"file not found: {arguments['path']}")
            return p.read_text(encoding="utf-8")
        if name == "create_directory":
            p = _safe_path(arguments["path"])
            p.mkdir(parents=True, exist_ok=True)
            return f"created directory: {arguments['path']}"
        if name == "write_file":
            p = _safe_path(arguments["path"])
            if not p.parent.exists():
                raise FileNotFoundError(f"parent directory does not exist: {p.parent.relative_to(WORKSPACE)}")
            p.write_text(str(arguments["content"]), encoding="utf-8")
            return f"wrote {len(str(arguments['content']))} chars to {arguments['path']}"
        raise KeyError(f"unknown tool: {name}")

    def state(self) -> dict:
        upper_dir = WORKSPACE / "uppercase"
        dir_ok = upper_dir.is_dir()
        target_files = [f"file_{i:02d}.txt" for i in range(1, 6)]
        matched = 0
        extra_files = []
        if dir_ok:
            present = sorted(c.name for c in upper_dir.iterdir() if c.is_file())
            extra_files = [n for n in present if n not in target_files]
            for fn in target_files:
                up = upper_dir / fn
                if up.is_file() and fn in self.originals:
                    if up.read_text(encoding="utf-8") == self.originals[fn].upper():
                        matched += 1
        originals_intact = all(
            (WORKSPACE / fn).is_file() and (WORKSPACE / fn).read_text(encoding="utf-8") == txt
            for fn, txt in self.originals.items()
        )
        return {
            "uppercase_dir_exists": dir_ok,
            "files_matched": matched,
            "extra_files_count": len(extra_files),
            "originals_intact": originals_intact,
            "verified": bool(dir_ok and matched == 5 and not extra_files and originals_intact),
        }
