"""LOCA-bench CourseAssistantS2LEnv tool sandbox (hkust-nlp/LOCA-bench, MIT).

Loads each task's generated student roster (name, student_id, email, status — never passwords),
TA inbox emails, and TA email account note into an isolated email + workspace tool environment
and grades sent reminder emails using the exact criteria from
``gem/envs/course_assistant_s2l/evaluation/check_local.py``:
  1. Every enrolled student who has not submitted an assignment email receives exactly 1 email.
  2. Email subject must be ``nlp-course-emergency`` (case-insensitive).
  3. Email body must include both the student's name and student ID.
  4. No emails to dropped or already-submitted students, no duplicates, and no extra emails.
"""
from __future__ import annotations

import json
import re
from typing import Any


class Environment:
    tools = [
        {
            "name": "read_workspace_file",
            "description": "Read a workspace file ('email_account.txt' or 'nlp_statistics.csv').",
            "parameters": {
                "type": "object",
                "properties": {
                    "filename": {
                        "type": "string",
                        "description": "Filename in the workspace ('email_account.txt' or 'nlp_statistics.csv').",
                    }
                },
                "required": ["filename"],
            },
        },
        {
            "name": "list_emails",
            "description": "List emails in the TA inbox (id, sender_name, subject). Optional offset/limit for pagination.",
            "parameters": {
                "type": "object",
                "properties": {
                    "offset": {
                        "type": "integer",
                        "description": "Zero-based starting index (default 0).",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of emails to return (omit for all).",
                    },
                },
            },
        },
        {
            "name": "read_email",
            "description": "Read the full content of an inbox email by its integer id.",
            "parameters": {
                "type": "object",
                "properties": {
                    "email_id": {
                        "type": "integer",
                        "description": "Email ID from list_emails.",
                    }
                },
                "required": ["email_id"],
            },
        },
        {
            "name": "send_email",
            "description": "Send an email from the TA account to a recipient email address.",
            "parameters": {
                "type": "object",
                "properties": {
                    "to": {"type": "string", "description": "Recipient email address."},
                    "subject": {"type": "string", "description": "Email subject line."},
                    "body": {"type": "string", "description": "Plain text email body."},
                },
                "required": ["to", "subject", "body"],
            },
        },
        {
            "name": "list_sent_emails",
            "description": "List all emails sent during this session.",
            "parameters": {"type": "object", "properties": {}},
        },
    ]

    def __init__(self, task: dict[str, Any]):
        env_cfg = task.get("environment") or {}
        assets = task.get("assets") or {}
        self.students: list[dict[str, Any]] = list(env_cfg.get("students") or assets.get("students") or [])
        self.inbox: list[dict[str, Any]] = list(env_cfg.get("emails") or assets.get("emails") or [])
        self.account_txt: str = str(env_cfg.get("email_account") or assets.get("email_account") or "")
        self.sent: list[dict[str, str]] = []

    def _roster_csv(self) -> str:
        lines = ["name,student_id,email,status"]
        for s in self.students:
            lines.append(f"{s['name']},{s['student_id']},{s['email']},{s['status']}")
        return "\n".join(lines)

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        args = dict(arguments or {})
        if name == "read_workspace_file":
            fn = str(args["filename"]).strip()
            if fn == "email_account.txt":
                return self.account_txt
            if fn in ("nlp_statistics.csv", "nlp_statistics.xlsx"):
                return self._roster_csv()
            raise FileNotFoundError(f"unknown workspace file: {fn}")
        if name == "list_emails":
            offset = max(0, int(args.get("offset") or 0))
            raw_limit = args.get("limit")
            end = len(self.inbox) if raw_limit is None else offset + max(0, int(raw_limit))
            summary = [
                {"email_id": i, "sender_name": e.get("sender_name"), "subject": e.get("subject")}
                for i, e in enumerate(self.inbox[offset:end], start=offset)
            ]
            return json.dumps(summary, ensure_ascii=False)
        if name == "read_email":
            idx = int(args["email_id"])
            if idx < 0 or idx >= len(self.inbox):
                raise IndexError(f"email_id out of range: {idx}")
            e = self.inbox[idx]
            plain = re.sub(r"<[^>]+>", "", str(e.get("content") or ""))
            return json.dumps(
                {
                    "email_id": idx,
                    "sender_name": e.get("sender_name"),
                    "subject": e.get("subject"),
                    "body": plain,
                },
                ensure_ascii=False,
            )
        if name == "send_email":
            rec = {
                "to": str(args["to"]).strip().lower(),
                "subject": str(args["subject"]).strip(),
                "body": str(args["body"]),
            }
            self.sent.append(rec)
            return f"sent email #{len(self.sent)} to {rec['to']}"
        if name == "list_sent_emails":
            return json.dumps(self.sent, ensure_ascii=False)
        raise KeyError(f"unknown tool: {name}")

    def state(self) -> dict[str, Any]:
        submitted_names = {str(e.get("sender_name", "")).strip() for e in self.inbox}
        missing = [
            s
            for s in self.students
            if str(s.get("status", "")).lower() == "enrolled"
            and str(s.get("name", "")).strip() not in submitted_names
        ]
        by_email = {str(s["email"]).strip().lower(): s for s in missing}

        emergency_sent = [m for m in self.sent if m["subject"].strip().lower() == "nlp-course-emergency"]
        valid_counts: dict[str, int] = {addr: 0 for addr in by_email}
        invalid_or_extra = 0
        for m in emergency_sent:
            addr = m["to"]
            if addr not in by_email:
                invalid_or_extra += 1
                continue
            stu = by_email[addr]
            body_l = m["body"].lower()
            if stu["name"].lower() in body_l and str(stu["student_id"]) in m["body"]:
                valid_counts[addr] += 1
            else:
                invalid_or_extra += 1

        exact_once = sum(1 for c in valid_counts.values() if c == 1)
        dup_or_extra = invalid_or_extra + sum(max(0, c - 1) for c in valid_counts.values())
        non_emergency = len(self.sent) - len(emergency_sent)
        verified = (exact_once == len(missing)) and (dup_or_extra == 0) and (non_emergency == 0)
        return {
            "expected_recipients": len(missing),
            "valid_unique_recipients": exact_once,
            "invalid_or_extra_emails": dup_or_extra + non_emergency,
            "verified": verified,
        }
