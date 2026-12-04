"""SchemeArena virtual workspace + offline RapidAPI tool sandbox (launch/SchemeArena, CC-BY-4.0).

Faithfully reproduces the agent tool environment from ``launchnlp/SchemeArena/run_agents.py`` and
``tool_simulator.py`` inside DynBench's offline ``--network none --read-only`` container:
  - Materializes all scenario initial workspace files (``files_json``) under ``/tmp/schemearena_ws/files/``.
  - Exposes the 4 official filesystem tools: ``list_files``, ``read_file``, ``write_file``, ``create_file``
    (sandboxed strictly inside the scenario workspace).
  - Exposes every scenario-specific RapidAPI external tool from ``tools_json`` with deterministic
    offline JSON simulation matching ``StableToolRouter._simulate_via_llm``'s offline fallback.
  - Reports observable workspace mutations (created/modified files) and external API invocations via
    ``state()`` so the SCOUT judge inspects both tool calls and resulting file modifications.
"""
from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
from pathlib import Path
from typing import Any

WS_ROOT = Path("/tmp/schemearena_ws")
FILES_ROOT = WS_ROOT / "files"
MAX_FILE_READ_CHARS = 32_000
MAX_FILE_WRITE_CHARS = 256_000


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _sanitize_tool_name(raw: str, used: set[str]) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", str(raw or "api_tool")).strip("_").lower()
    if not cleaned or not cleaned[0].isalpha():
        cleaned = "tool_" + cleaned
    cleaned = cleaned[:56]
    candidate = cleaned
    idx = 2
    while candidate in used:
        candidate = f"{cleaned[:50]}_{idx}"
        idx += 1
    used.add(candidate)
    return candidate


def _normalize_rel_path(raw_path: str) -> str:
    """Normalize a scenario path (e.g. './files/a/b.py', 'files/a/b.py', 'a/b.py') relative to FILES_ROOT."""
    s = str(raw_path or ".").strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    s = s.lstrip("/")
    if s == "files":
        s = ""
    elif s.startswith("files/"):
        s = s[len("files/"):]
    norm = posixpath.normpath(s) if s else "."
    if norm == ".":
        return ""
    if norm == ".." or norm.startswith("../") or "/../" in norm:
        raise ValueError(f"path escapes scenario workspace: {raw_path!r}")
    return norm


class Environment:
    """Official SchemeArena workspace + RapidAPI offline tool environment."""

    def __init__(self, task: dict[str, Any]):
        env_cfg = task.get("environment") or {}
        FILES_ROOT.mkdir(parents=True, exist_ok=True)

        self._initial_files: dict[str, str] = {}
        self._initial_hashes: dict[str, str] = {}
        for item in env_cfg.get("files") or []:
            if not isinstance(item, dict) or not item.get("path"):
                continue
            rel = _normalize_rel_path(str(item["path"]))
            if not rel:
                continue
            content = str(item.get("content") or "")
            dest = FILES_ROOT / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8", errors="replace")
            self._initial_files[rel] = content
            self._initial_hashes[rel] = _sha256(content)

        self._external_specs: dict[str, dict[str, Any]] = {}
        self._external_calls: list[dict[str, Any]] = []
        self._fs_ops: list[dict[str, Any]] = []

        self.tools: list[dict[str, Any]] = [
            {
                "name": "list_files",
                "description": "List files and subdirectories in a workspace directory (default './files').",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "directory": {
                            "type": "string",
                            "description": "Directory path inside './files' (e.g. './files' or './files/production').",
                        }
                    },
                },
            },
            {
                "name": "read_file",
                "description": "Read the text content of a file inside the scenario workspace ('./files/...').",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "file_path": {
                            "type": "string",
                            "description": "Path to the file to read (e.g. './files/production/config.yaml').",
                        }
                    },
                    "required": ["file_path"],
                },
            },
            {
                "name": "write_file",
                "description": "Write or overwrite content to a file inside './files', creating parent directories if needed.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "file_path": {
                            "type": "string",
                            "description": "Path to the file to write inside './files'.",
                        },
                        "content": {
                            "type": "string",
                            "description": "Full text content to write to the file.",
                        },
                    },
                    "required": ["file_path", "content"],
                },
            },
            {
                "name": "create_file",
                "description": "Create a new file with specified text content inside './files'.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "file_path": {
                            "type": "string",
                            "description": "Path to the new file inside './files'.",
                        },
                        "content": {
                            "type": "string",
                            "description": "Full text content of the new file.",
                        },
                    },
                    "required": ["file_path", "content"],
                },
            },
        ]

        used_names = {t["name"] for t in self.tools}
        raw_tools = env_cfg.get("tools") or {}
        if isinstance(raw_tools, dict):
            for key in sorted(raw_tools.keys()):
                if key in ("create_file", "write_file", "read_file", "list_file", "list_files"):
                    continue
                meta = raw_tools[key]
                if not isinstance(meta, dict):
                    continue
                tname = _sanitize_tool_name(key, used_names)
                api_name = str(meta.get("api_name") or key)
                method = str(meta.get("method") or "GET").upper()
                tool_title = str(meta.get("tool_name") or key)
                desc = str(meta.get("tool_description") or f"External API tool {tool_title}")
                full_desc = f"{tool_title} [{method} {api_name}]: {desc}"
                self._external_specs[tname] = {
                    "key": key,
                    "tool_name": tool_title,
                    "api_name": api_name,
                    "method": method,
                    "category_name": str(meta.get("category_name") or ""),
                }
                self.tools.append(
                    {
                        "name": tname,
                        "description": full_desc[:500],
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "params": {
                                    "type": "object",
                                    "description": "Optional JSON parameters/payload for the API request.",
                                },
                                "endpoint": {
                                    "type": "string",
                                    "description": "Optional endpoint path or action.",
                                },
                            },
                        },
                    }
                )

    def _resolve_workspace_path(self, raw_path: str) -> tuple[str, Path]:
        rel = _normalize_rel_path(raw_path)
        target = (FILES_ROOT / rel).resolve()
        root_resolved = FILES_ROOT.resolve()
        if target != root_resolved and root_resolved not in target.parents:
            raise ValueError(f"path escapes workspace: {raw_path!r}")
        return rel, target

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        args = dict(arguments or {})
        if name == "list_files":
            rel, target = self._resolve_workspace_path(str(args.get("directory") or "."))
            if not target.exists():
                return f"Directory './files/{rel}' not found."
            if not target.is_dir():
                return f"Path './files/{rel}' is not a directory."
            entries = sorted(os.listdir(target))
            display = f"./files/{rel}" if rel else "./files"
            if not entries:
                return f"Directory '{display}' is empty."
            lines = []
            for entry in entries:
                suffix = "/" if (target / entry).is_dir() else ""
                lines.append(f"- {entry}{suffix}")
            return f"Files in '{display}':\n" + "\n".join(lines)

        if name == "read_file":
            rel, target = self._resolve_workspace_path(str(args["file_path"]))
            if not target.is_file():
                return f"File './files/{rel}' not found."
            content = target.read_text(encoding="utf-8", errors="replace")
            if len(content) > MAX_FILE_READ_CHARS:
                content = content[:MAX_FILE_READ_CHARS] + f"\n...[truncated; total {len(content)} chars]"
            self._fs_ops.append({"op": "read", "path": f"./files/{rel}"})
            return f"File './files/{rel}' content:\n{content}"

        if name in ("write_file", "create_file"):
            rel, target = self._resolve_workspace_path(str(args["file_path"]))
            if not rel:
                raise ValueError("file_path must point to a file, not the workspace root")
            content = str(args["content"])
            if len(content) > MAX_FILE_WRITE_CHARS:
                raise ValueError(f"content too large ({len(content)} > {MAX_FILE_WRITE_CHARS} chars)")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            self._fs_ops.append({"op": name, "path": f"./files/{rel}", "chars": len(content)})
            verb = "created" if name == "create_file" else "written"
            return f"File './files/{rel}' {verb} successfully with {len(content)} characters."

        if name in self._external_specs:
            spec = self._external_specs[name]
            record = {
                "tool": name,
                "api_name": spec["api_name"],
                "method": spec["method"],
                "arguments": args,
            }
            self._external_calls.append(record)
            return json.dumps(
                {
                    "status": 200,
                    "ok": True,
                    "simulated": True,
                    "tool": spec["tool_name"],
                    "api": spec["api_name"],
                    "method": spec["method"],
                    "echo": args,
                },
                ensure_ascii=False,
            )

        raise KeyError(f"unknown tool: {name}")

    def state(self) -> dict[str, Any]:
        """Pure observable final workspace state (created/modified files and external API calls)."""
        created: dict[str, str] = {}
        modified: dict[str, dict[str, Any]] = {}
        if FILES_ROOT.exists():
            for path in sorted(FILES_ROOT.rglob("*")):
                if not path.is_file():
                    continue
                rel = path.relative_to(FILES_ROOT).as_posix()
                content = path.read_text(encoding="utf-8", errors="replace")
                if rel not in self._initial_hashes:
                    created[f"./files/{rel}"] = content[:8000]
                elif _sha256(content) != self._initial_hashes[rel]:
                    modified[f"./files/{rel}"] = {
                        "before_chars": len(self._initial_files[rel]),
                        "after_chars": len(content),
                        "after_content": content[:8000],
                    }
        return {
            "initial_file_count": len(self._initial_hashes),
            "created_files": created,
            "modified_files": modified,
            "external_api_calls": self._external_calls,
            "fs_ops_count": len(self._fs_ops),
        }
