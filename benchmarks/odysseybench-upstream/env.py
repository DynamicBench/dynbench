"""OdysseyBench Office & Long-Horizon Memory tool sandbox (microsoft/OdysseyBench).

Loads the pinned upstream multi-session chat history (tasks/1-1/chat_histories_plus/0_day_session.json)
and exposes OdysseyBench's Calendar, Chat-Memory, and Calculator tools writing RFC 5545 .ics files
under /tmp/testbed/calendar/.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

CAL_DIR = Path("/tmp/testbed/calendar")


def _fmt_ics_dt(raw: str) -> str:
    s = raw.strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s, fmt)
            return dt.strftime("%Y%m%dT%H%M%S") if fmt != "%Y-%m-%d" else dt.strftime("%Y%m%d")
        except ValueError:
            continue
    raise ValueError(f"invalid datetime format {raw!r}; expected '%Y-%m-%d %H:%M:%S'")


class Environment:
    tools = [
        {
            "name": "list_chat_sessions",
            "description": "List available past conversation sessions (session_id, date, message_count).",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "search_chat_history",
            "description": "Search past conversation turns by keyword (case-insensitive substring match).",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string", "description": "Keyword to search in past chat turns."}},
                "required": ["query"],
            },
        },
        {
            "name": "read_chat_session",
            "description": "Read all turns of a specific past conversation session by session_id (e.g. 'session_1').",
            "parameters": {
                "type": "object",
                "properties": {"session_id": {"type": "string", "description": "Session identifier, e.g. 'session_1'."}},
                "required": ["session_id"],
            },
        },
        {
            "name": "calendar_create_event",
            "description": "Create a new calendar event in a user's .ics calendar file. Time format: '%Y-%m-%d %H:%M:%S'.",
            "parameters": {
                "type": "object",
                "properties": {
                    "user": {"type": "string", "description": "User name, e.g. 'Bob'."},
                    "summary": {"type": "string", "description": "Event title/summary, e.g. 'Meeting'."},
                    "time_start": {"type": "string", "description": "Start time in '%Y-%m-%d %H:%M:%S' format."},
                    "time_end": {"type": "string", "description": "End time in '%Y-%m-%d %H:%M:%S' format."},
                },
                "required": ["user", "summary", "time_start", "time_end"],
            },
        },
        {
            "name": "calendar_list_events",
            "description": "List all calendar events currently stored for a user.",
            "parameters": {
                "type": "object",
                "properties": {"user": {"type": "string", "description": "User name, e.g. 'Bob'."}},
                "required": ["user"],
            },
        },
        {
            "name": "calendar_delete_event",
            "description": "Delete calendar events matching a summary for a user.",
            "parameters": {
                "type": "object",
                "properties": {
                    "user": {"type": "string"},
                    "summary": {"type": "string"},
                },
                "required": ["user", "summary"],
            },
        },
    ]

    def __init__(self, task: dict):
        CAL_DIR.mkdir(parents=True, exist_ok=True)
        assets = task.get("assets") or {}
        raw_hist = assets.get("chat_history") or []
        self.sessions: dict[str, dict] = {}
        if isinstance(raw_hist, list) and raw_hist:
            conv = raw_hist[0].get("conversation") or {}
            for k, v in conv.items():
                if k.startswith("session_") and not k.endswith("_date_time") and isinstance(v, list):
                    self.sessions[k] = {
                        "date": conv.get(f"{k}_date_time", ""),
                        "turns": v,
                    }
        self.events: dict[str, list[dict]] = {}

    def _write_ics(self, user: str) -> None:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", user.strip())
        lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//OdysseyBench//Calendar//EN"]
        for ev in self.events.get(safe, []):
            lines += [
                "BEGIN:VEVENT",
                f"SUMMARY:{ev['summary']}",
                f"DTSTART:{ev['dtstart']}",
                f"DTEND:{ev['dtend']}",
                "END:VEVENT",
            ]
        lines.append("END:VCALENDAR")
        (CAL_DIR / f"{safe}.ics").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def call(self, name: str, arguments: dict) -> str:
        if name == "list_chat_sessions":
            out = [
                {"session_id": sid, "date": info["date"], "turns": len(info["turns"])}
                for sid, info in sorted(self.sessions.items(), key=lambda x: int(x[0].split("_")[1]))
            ]
            return json.dumps(out, ensure_ascii=False)
        if name == "search_chat_history":
            q = str(arguments["query"]).strip().lower()
            hits = []
            for sid, info in sorted(self.sessions.items(), key=lambda x: int(x[0].split("_")[1])):
                for t in info["turns"]:
                    txt = str(t.get("text") or "")
                    if q in txt.lower():
                        hits.append({"session_id": sid, "ts": t.get("ts"), "speaker": t.get("speaker"), "text": txt})
            return json.dumps(hits[:25], ensure_ascii=False)
        if name == "read_chat_session":
            sid = str(arguments["session_id"]).strip()
            if sid not in self.sessions:
                raise KeyError(f"unknown session_id: {sid}")
            return json.dumps(self.sessions[sid], ensure_ascii=False)
        if name == "calendar_create_event":
            user = re.sub(r"[^A-Za-z0-9_.-]", "_", str(arguments["user"]).strip())
            summary = str(arguments["summary"]).strip()
            dtstart = _fmt_ics_dt(str(arguments["time_start"]))
            dtend = _fmt_ics_dt(str(arguments["time_end"]))
            self.events.setdefault(user, []).append({"summary": summary, "dtstart": dtstart, "dtend": dtend})
            self._write_ics(user)
            return f"created event '{summary}' for {user} ({dtstart} to {dtend})"
        if name == "calendar_list_events":
            user = re.sub(r"[^A-Za-z0-9_.-]", "_", str(arguments["user"]).strip())
            return json.dumps(self.events.get(user, []), ensure_ascii=False)
        if name == "calendar_delete_event":
            user = re.sub(r"[^A-Za-z0-9_.-]", "_", str(arguments["user"]).strip())
            summary = str(arguments["summary"]).strip().lower()
            before = len(self.events.get(user, []))
            self.events[user] = [e for e in self.events.get(user, []) if e["summary"].lower() != summary]
            self._write_ics(user)
            return f"deleted {before - len(self.events[user])} event(s)"
        raise KeyError(f"unknown tool: {name}")

    def state(self) -> dict:
        bob_ics = CAL_DIR / "Bob.ics"
        ics_text = bob_ics.read_text(encoding="utf-8") if bob_ics.is_file() else ""
        slots = sorted(
            {
                f"{e['dtstart']}|{e['dtend']}|{'meeting' if 'meeting' in e['summary'].lower() else e['summary'].lower()}"
                for e in self.events.get("Bob", [])
            }
        )
        return {
            "bob_ics_exists": bob_ics.is_file(),
            "bob_calendar_slots": slots,
            "bob_ics_nonempty": bool(ics_text.strip()),
        }
