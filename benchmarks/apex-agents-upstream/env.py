"""APEX-Agents offline professional workspace + app tool sandbox (mercor/apex-agents, CC-BY-4.0).

Runs inside DynBench's offline ``--network none --read-only`` ``script-grader`` Docker container with
read-only bind mounts:
  - ``/assets/world.zip``: the task's pinned world archive (``filesystem/`` + ``.apps_data/``)
  - ``/assets/task_files/<filename>``: any task-specific attached input files

Exposes tools covering APEX-Agents' core workplace applications without unpacking multi-hundred-MB
world archives into tmpfs:
  - ``list_files``, ``read_file`` (renders .docx/.xlsx/.pptx/.pdf/text via ``/opt/office_render.py``),
    ``search_files``
  - ``list_emails``, ``read_email`` (parses ``.apps_data/mail/**/*.mbox``)
  - ``list_chats``, ``read_chat`` (parses ``.apps_data/chat/**/messages.json``)
  - ``list_calendar_events`` (parses ``.apps_data/calendar/**/*.ics``)
  - ``write_file``, ``run_python`` (writes deliverables under ``/tmp/apex_ws/output/``)

``state()`` renders every created/modified deliverable under ``/tmp/apex_ws/output/`` via
``/opt/office_render.py`` so the official APEX-Agents rubric judge evaluates both console answers
and office file deliverables.
"""
from __future__ import annotations

import email
import email.policy
import json
import os
import posixpath
import re
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

WORLD_ZIP = Path("/assets/world.zip")
TASK_FILES_DIR = Path("/assets/task_files")
OUTPUT_DIR = Path("/tmp/apex_ws/output")
MAX_READ_CHARS = 24_000
MAX_WRITE_CHARS = 512_000
MAX_DELIVERABLE_RENDER_CHARS = 40_000
PYTHON_TIMEOUT_S = 20

# Make /opt/office_render.py importable inside script-grader container (or tests via sys.path).
if "/opt" not in sys.path and Path("/opt/office_render.py").is_file():
    sys.path.insert(0, "/opt")


def _render_bytes(name: str, data: bytes) -> str:
    """Render an office/PDF/text file to structured text using office_render.py when available."""
    try:
        import office_render  # type: ignore

        out = office_render.render(name, data)
        if "text" in out:
            return str(out["text"])
        return f"(unable to render {name}: {out.get('error', 'unsupported format')})"
    except Exception:
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext in {"txt", "md", "csv", "tsv", "json", "html", "htm", "xml", "yaml", "yml", "py", "ics"}:
            return data.decode("utf-8", "replace")
        return f"(binary file {name}, {len(data)} bytes)"


def _norm_rel(raw: str) -> str:
    s = str(raw or "").strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    s = s.lstrip("/")
    norm = posixpath.normpath(s) if s else "."
    if norm == ".":
        return ""
    if norm == ".." or norm.startswith("../") or "/../" in norm:
        raise ValueError(f"path escapes workspace: {raw!r}")
    return norm


def _parse_mbox_bytes(raw: bytes) -> list[dict[str, Any]]:
    """Parse an mbox byte stream into structured email dicts without requiring writable temp files."""
    text = raw.decode("utf-8", "replace")
    # Split on standard mbox 'From ' separator lines at start of message.
    chunks = re.split(r"(?m)^From [^\n]*\n", text)
    messages: list[dict[str, Any]] = []
    for chunk in chunks:
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            msg = email.message_from_string(chunk, policy=email.policy.default)
        except Exception:
            continue
        body_parts: list[str] = []
        if msg.is_multipart():
            for part in msg.walk():
                ctype = (part.get_content_type() or "").lower()
                if ctype in ("text/plain", "text/html") and "attachment" not in str(part.get("Content-Disposition") or "").lower():
                    try:
                        payload = part.get_content()
                    except Exception:
                        b = part.get_payload(decode=True)
                        payload = b.decode("utf-8", "replace") if isinstance(b, bytes) else str(part.get_payload() or "")
                    if ctype == "text/html":
                        payload = re.sub(r"<[^>]+>", " ", str(payload))
                        payload = re.sub(r"\s+", " ", payload)
                    body_parts.append(str(payload).strip())
        else:
            try:
                payload = msg.get_content()
            except Exception:
                b = msg.get_payload(decode=True)
                payload = b.decode("utf-8", "replace") if isinstance(b, bytes) else str(msg.get_payload() or "")
            body_parts.append(str(payload).strip())
        messages.append(
            {
                "id": len(messages),
                "from": str(msg.get("From") or ""),
                "to": str(msg.get("To") or ""),
                "cc": str(msg.get("Cc") or ""),
                "date": str(msg.get("Date") or ""),
                "subject": str(msg.get("Subject") or ""),
                "body": "\n".join(p for p in body_parts if p).strip(),
            }
        )
    return messages


def _parse_ics_events(text: str) -> list[dict[str, str]]:
    events: list[dict[str, str]] = []
    cur: dict[str, str] | None = None
    for raw_line in text.replace("\r\n", "\n").splitlines():
        line = raw_line.strip()
        if line == "BEGIN:VEVENT":
            cur = {}
        elif line == "END:VEVENT" and cur is not None:
            events.append(cur)
            cur = None
        elif cur is not None and ":" in line:
            key_part, val = line.split(":", 1)
            key = key_part.split(";", 1)[0].upper()
            if key in {"SUMMARY", "DTSTART", "DTEND", "LOCATION", "DESCRIPTION", "ORGANIZER", "ATTENDEE"}:
                if key in cur:
                    cur[key] = cur[key] + "; " + val
                else:
                    cur[key] = val
    return events


class Environment:
    """APEX-Agents offline workspace, mail, chat, calendar, and Python execution environment."""

    tools = [
        {
            "name": "list_files",
            "description": (
                "List files and folders in the workspace. Areas: 'filesystem' (world documents), "
                "'task_files' (task-specific attachments), 'output' (files you created). "
                "Omit path to list top-level folders across all areas."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Optional relative folder path (e.g. '', 'task_files', 'filesystem/Corporate Records').",
                    }
                },
            },
        },
        {
            "name": "read_file",
            "description": (
                "Read a file from the workspace (supports .docx, .xlsx, .pptx, .pdf, .csv, .txt, .md, .json). "
                "Use offset and max_chars to paginate long documents."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path from list_files."},
                    "offset": {"type": "integer", "description": "Character offset to start reading from (default 0)."},
                    "max_chars": {"type": "integer", "description": "Maximum characters to return (default 20000, max 24000)."},
                },
                "required": ["path"],
            },
        },
        {
            "name": "search_files",
            "description": (
                "Search filenames and document contents across the workspace for a keyword or phrase "
                "(case-insensitive). Returns matching file paths and text snippets."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Case-insensitive search query."},
                    "path": {"type": "string", "description": "Optional prefix path to narrow the search."},
                    "max_results": {"type": "integer", "description": "Maximum matches to return (default 20)."},
                },
                "required": ["query"],
            },
        },
        {
            "name": "list_emails",
            "description": "List emails in the world's Mail archive (id, date, from, to, subject). Optional query filter.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Optional case-insensitive filter on subject/sender/body."},
                    "limit": {"type": "integer", "description": "Maximum emails to return (default 50)."},
                },
            },
        },
        {
            "name": "read_email",
            "description": "Read the full headers and body of an email by its integer id from list_emails.",
            "parameters": {
                "type": "object",
                "properties": {
                    "email_id": {"type": "integer", "description": "Integer email id from list_emails."},
                },
                "required": ["email_id"],
            },
        },
        {
            "name": "list_chats",
            "description": "List available Google Chat channels / DM threads in the world.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "read_chat",
            "description": "Read messages in a chat channel from list_chats.",
            "parameters": {
                "type": "object",
                "properties": {
                    "channel": {"type": "string", "description": "Channel name from list_chats."},
                    "limit": {"type": "integer", "description": "Maximum messages to return (default 100)."},
                },
                "required": ["channel"],
            },
        },
        {
            "name": "list_calendar_events",
            "description": "List calendar events from the world's Calendar (.ics) files.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "write_file",
            "description": (
                "Write a text/markdown/csv/json deliverable file into 'output/<path>'. "
                "For .docx/.xlsx/.pptx deliverables, you may also use run_python to write directly into /tmp/apex_ws/output/."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative output filename (e.g. 'Amendment.md' or 'summary.csv')."},
                    "content": {"type": "string", "description": "Full text content to write."},
                },
                "required": ["path", "content"],
            },
        },
        {
            "name": "run_python",
            "description": (
                "Execute Python 3 code for calculations, spreadsheet/data analysis, or generating deliverables "
                "under /tmp/apex_ws/output/. World zip is readable at /assets/world.zip and task attachments at /assets/task_files/."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Python 3 source code to execute."},
                },
                "required": ["code"],
            },
        },
    ]

    def __init__(self, task: dict[str, Any]):
        self.env_cfg = task.get("environment") or {}
        self.world_zip_path = Path(str(self.env_cfg.get("world_zip_path") or WORLD_ZIP))
        self.task_files_dir = Path(str(self.env_cfg.get("task_files_dir") or TASK_FILES_DIR))
        self.output_dir = Path(str(self.env_cfg.get("output_dir") or OUTPUT_DIR))
        self.output_dir.mkdir(parents=True, exist_ok=True)

        self._world_files: list[str] = []
        self._world_file_set: set[str] = set()
        self._mbox_members: list[str] = []
        self._chat_members: dict[str, str] = {}
        self._ics_members: list[str] = []
        self._render_cache: dict[str, str] = {}
        self._emails_cache: list[dict[str, Any]] | None = None
        self._events_cache: list[dict[str, str]] | None = None

        if self.world_zip_path.is_file():
            with zipfile.ZipFile(self.world_zip_path, "r") as zf:
                for info in zf.infolist():
                    name = info.filename
                    if info.is_dir() or name.endswith("/.DS_Store") or "/__MACOSX/" in name or name.startswith("__MACOSX/"):
                        continue
                    if name.startswith("filesystem/"):
                        self._world_files.append(name)
                        self._world_file_set.add(name)
                    elif name.startswith(".apps_data/"):
                        low = name.lower()
                        if low.endswith(".mbox"):
                            self._mbox_members.append(name)
                        elif low.endswith("messages.json") and "/chat/" in low:
                            chan = posixpath.basename(posixpath.dirname(name)) or name
                            self._chat_members[chan] = name
                        elif low.endswith(".ics"):
                            self._ics_members.append(name)
            self._world_files.sort()

        self._task_files: dict[str, Path] = {}
        if self.task_files_dir.is_dir():
            for p in sorted(self.task_files_dir.rglob("*")):
                if p.is_file() and p.name != ".DS_Store":
                    rel = p.relative_to(self.task_files_dir).as_posix()
                    self._task_files[f"task_files/{rel}"] = p

    def _all_file_paths(self) -> list[str]:
        out_files = []
        if self.output_dir.is_dir():
            for p in sorted(self.output_dir.rglob("*")):
                if p.is_file():
                    out_files.append(f"output/{p.relative_to(self.output_dir).as_posix()}")
        return sorted(self._task_files.keys()) + self._world_files + out_files

    def _read_raw(self, path: str) -> tuple[str, bytes]:
        norm = _norm_rel(path)
        # 1. Exact task_files match (or bare filename match in task_files)
        if norm in self._task_files:
            return norm, self._task_files[norm].read_bytes()
        if f"task_files/{norm}" in self._task_files:
            key = f"task_files/{norm}"
            return key, self._task_files[key].read_bytes()
        # 2. Output files (reject symlinks)
        out_rel = norm[len("output/"):] if norm.startswith("output/") else None
        if out_rel is not None:
            raw_cand = self.output_dir / out_rel
            if raw_cand.is_symlink():
                raise ValueError(f"symlinked output file is forbidden: {path!r}")
            candidate = raw_cand.resolve()
            if candidate.is_relative_to(self.output_dir.resolve()) and candidate.is_file():
                return f"output/{out_rel}", candidate.read_bytes()
        # 3. World filesystem match (with or without 'filesystem/' prefix)
        wf_key = norm if norm in self._world_file_set else f"filesystem/{norm}" if f"filesystem/{norm}" in self._world_file_set else None
        if wf_key is None:
            # Case-insensitive basename fallback when unambiguous
            low = norm.lower()
            hits = [k for k in self._world_files if k.lower() == low or k.lower().endswith("/" + low)]
            if len(hits) == 1:
                wf_key = hits[0]
        if wf_key is not None and self.world_zip_path.is_file():
            with zipfile.ZipFile(self.world_zip_path, "r") as zf:
                return wf_key, zf.read(wf_key)
        raise FileNotFoundError(f"file not found in workspace: {path!r}")

    def _read_rendered(self, path: str) -> tuple[str, str]:
        resolved, data = self._read_raw(path)
        if resolved not in self._render_cache or resolved.startswith("output/"):
            self._render_cache[resolved] = _render_bytes(resolved, data)
        return resolved, self._render_cache[resolved]

    def _load_emails(self) -> list[dict[str, Any]]:
        if self._emails_cache is None:
            all_msgs: list[dict[str, Any]] = []
            if self.world_zip_path.is_file():
                with zipfile.ZipFile(self.world_zip_path, "r") as zf:
                    for member in sorted(self._mbox_members):
                        parsed = _parse_mbox_bytes(zf.read(member))
                        for m in parsed:
                            m["id"] = len(all_msgs)
                            all_msgs.append(m)
            self._emails_cache = all_msgs
        return self._emails_cache

    def _load_events(self) -> list[dict[str, str]]:
        if self._events_cache is None:
            events: list[dict[str, str]] = []
            if self.world_zip_path.is_file():
                with zipfile.ZipFile(self.world_zip_path, "r") as zf:
                    for member in sorted(self._ics_members):
                        events.extend(_parse_ics_events(zf.read(member).decode("utf-8", "replace")))
            self._events_cache = events
        return self._events_cache

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        args = dict(arguments or {})
        if name == "list_files":
            prefix = _norm_rel(str(args.get("path") or ""))
            all_paths = self._all_file_paths()
            if not prefix:
                # Show task_files directly plus top-level directories under filesystem/ and output/
                entries: list[str] = []
                if self._task_files:
                    entries.extend(sorted(self._task_files.keys()))
                fs_children: set[str] = set()
                for p in self._world_files:
                    rest = p[len("filesystem/"):]
                    head = rest.split("/", 1)[0]
                    fs_children.add(f"filesystem/{head}/" if "/" in rest else f"filesystem/{head}")
                entries.extend(sorted(fs_children))
                out_files = [p for p in all_paths if p.startswith("output/")]
                entries.extend(out_files)
                return json.dumps(
                    {
                        "total_files": len(all_paths),
                        "entries": entries,
                        "hint": "Pass any folder path (e.g. 'filesystem/...') to list files inside it.",
                    },
                    ensure_ascii=False,
                )
            p_slash = prefix + "/"
            matched = [p for p in all_paths if p == prefix or p.startswith(p_slash)]
            if not matched and not prefix.startswith("filesystem/"):
                p_slash = f"filesystem/{prefix}/"
                matched = [p for p in all_paths if p == f"filesystem/{prefix}" or p.startswith(p_slash)]
            return json.dumps({"path": prefix, "count": len(matched), "files": matched[:200]}, ensure_ascii=False)

        if name == "read_file":
            resolved, text = self._read_rendered(str(args["path"]))
            offset = max(0, int(args.get("offset") or 0))
            max_chars = max(100, min(MAX_READ_CHARS, int(args.get("max_chars") or 20_000)))
            chunk = text[offset:offset + max_chars]
            more = offset + len(chunk) < len(text)
            header = f"=== {resolved} (chars {offset}..{offset + len(chunk)} of {len(text)}) ==="
            footer = f"\n...[truncated; call read_file with offset={offset + len(chunk)} to continue]" if more else ""
            return f"{header}\n{chunk}{footer}"

        if name == "search_files":
            query = str(args.get("query") or "").strip()
            if not query:
                raise ValueError("query must be non-empty")
            q_low = query.lower()
            prefix = _norm_rel(str(args.get("path") or ""))
            max_results = max(1, min(50, int(args.get("max_results") or 20)))
            candidates = self._all_file_paths()
            if prefix:
                candidates = [
                    p for p in candidates
                    if p.startswith(prefix) or p.startswith(f"filesystem/{prefix}")
                ]
            hits: list[dict[str, Any]] = []
            # First check filename matches, then content matches (capped for speed on large worlds)
            for p in candidates:
                if q_low in p.lower():
                    hits.append({"path": p, "match": "filename"})
                    if len(hits) >= max_results:
                        break
            if len(hits) < max_results:
                scanned = 0
                for p in candidates:
                    if scanned >= 80 or len(hits) >= max_results:
                        break
                    ext = p.rsplit(".", 1)[-1].lower() if "." in p else ""
                    if ext not in {"docx", "xlsx", "pptx", "pdf", "txt", "md", "csv", "tsv", "json", "html", "xml", "yaml", "yml"}:
                        continue
                    scanned += 1
                    try:
                        _, txt = self._read_rendered(p)
                    except Exception:
                        continue
                    idx = txt.lower().find(q_low)
                    if idx != -1:
                        start = max(0, idx - 120)
                        end = min(len(txt), idx + len(query) + 180)
                        hits.append({"path": p, "match": "content", "offset": idx, "snippet": txt[start:end]})
            return json.dumps({"query": query, "hits": hits}, ensure_ascii=False)

        if name == "list_emails":
            emails = self._load_emails()
            q = str(args.get("query") or "").strip().lower()
            limit = max(1, min(100, int(args.get("limit") or 50)))
            out = []
            for m in emails:
                if q and not (q in m["subject"].lower() or q in m["from"].lower() or q in m["body"].lower()):
                    continue
                out.append({"id": m["id"], "date": m["date"], "from": m["from"], "to": m["to"], "subject": m["subject"]})
                if len(out) >= limit:
                    break
            return json.dumps({"total": len(emails), "returned": len(out), "emails": out}, ensure_ascii=False)

        if name == "read_email":
            emails = self._load_emails()
            eid = int(args["email_id"])
            if eid < 0 or eid >= len(emails):
                raise IndexError(f"email_id out of range: {eid} (0..{len(emails) - 1})")
            m = emails[eid]
            body = m["body"]
            if len(body) > MAX_READ_CHARS:
                body = body[:MAX_READ_CHARS] + "\n...[truncated]"
            return json.dumps({**m, "body": body}, ensure_ascii=False)

        if name == "list_chats":
            return json.dumps({"channels": sorted(self._chat_members.keys())}, ensure_ascii=False)

        if name == "read_chat":
            chan = str(args["channel"]).strip()
            if chan not in self._chat_members:
                raise KeyError(f"unknown chat channel {chan!r}; available: {sorted(self._chat_members.keys())}")
            limit = max(1, min(200, int(args.get("limit") or 100)))
            with zipfile.ZipFile(self.world_zip_path, "r") as zf:
                raw = json.loads(zf.read(self._chat_members[chan]).decode("utf-8", "replace"))
            msgs = raw.get("messages") if isinstance(raw, dict) else raw
            if isinstance(msgs, list):
                msgs = msgs[:limit]
            return json.dumps({"channel": chan, "messages": msgs}, ensure_ascii=False)[:MAX_READ_CHARS]

        if name == "list_calendar_events":
            events = self._load_events()
            return json.dumps({"count": len(events), "events": events[:100]}, ensure_ascii=False)

        if name == "write_file":
            rel = _norm_rel(str(args["path"]))
            if rel.startswith("output/"):
                rel = rel[len("output/"):]
            if not rel:
                raise ValueError("path must point to a filename")
            content = str(args["content"])
            if len(content) > MAX_WRITE_CHARS:
                raise ValueError(f"content exceeds limit ({len(content)} > {MAX_WRITE_CHARS})")
            target = (self.output_dir / rel).resolve()
            if self.output_dir.resolve() not in target.parents:
                raise ValueError(f"path escapes output directory: {args['path']!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            return f"Wrote output/{rel} ({len(content)} chars)."

        if name == "run_python":
            code = str(args["code"])
            preamble = (
                "import os as _apex_os\n"
                "WORLD_ZIP = _apex_os.environ['APEX_WORLD_ZIP']\n"
                "TASK_FILES_DIR = _apex_os.environ['APEX_TASK_FILES_DIR']\n"
                "OUTPUT_DIR = _apex_os.environ['APEX_OUTPUT_DIR']\n"
                "del _apex_os\n"
            )
            child_env = {
                "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
                "HOME": str(self.output_dir),
                "TMPDIR": "/tmp",
                "PYTHONNOUSERSITE": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
                "APEX_WORLD_ZIP": str(self.world_zip_path),
                "APEX_TASK_FILES_DIR": str(self.task_files_dir),
                "APEX_OUTPUT_DIR": str(self.output_dir),
            }
            try:
                proc = subprocess.run(
                    [sys.executable, "-I", "-"],
                    input=preamble + code + "\n",
                    cwd=str(self.output_dir),
                    env=child_env,
                    capture_output=True,
                    text=True,
                    timeout=PYTHON_TIMEOUT_S,
                )
                out_s = proc.stdout or ""
                err_s = proc.stderr or ""
                status_note = f"\n[exit_code={proc.returncode}]" if proc.returncode != 0 else ""
            except subprocess.TimeoutExpired as exc:
                out_s = (exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or ""))
                err_s = (exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or ""))
                status_note = f"\n[timeout after {PYTHON_TIMEOUT_S}s]"
            combined = out_s + (("\n[stderr]\n" + err_s) if err_s else "") + status_note
            if not combined.strip():
                combined = "(completed with no output)"
            return combined[:MAX_READ_CHARS]

        raise KeyError(f"unknown tool: {name}")

    def state(self) -> dict[str, Any]:
        """Observable deliverables written under output/, rendered to structured text (symlinks rejected)."""
        deliverables: dict[str, str] = {}
        if self.output_dir.is_dir():
            root_resolved = self.output_dir.resolve()
            for p in sorted(self.output_dir.rglob("*")):
                if p.is_symlink() or not p.is_file():
                    continue
                try:
                    resolved = p.resolve(strict=True)
                except OSError:
                    continue
                if not resolved.is_relative_to(root_resolved):
                    continue
                rel = p.relative_to(self.output_dir).as_posix()
                text = _render_bytes(rel, resolved.read_bytes())
                deliverables[rel] = text[:MAX_DELIVERABLE_RENDER_CHARS]
        return {"deliverables": deliverables, "deliverable_count": len(deliverables)}
