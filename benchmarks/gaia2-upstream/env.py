"""GAIA2 multi-app agent sandbox (meta-agents-research-environments/gaia2).

Loads the pinned GAIA2 execution scenario's real initial app state (Messages,
Contacts, Calendar, Emails, Shopping) from Row 12 of
`execution/validation-00000-of-00001.parquet` (`0077_nhfl8dp2dlgn844d8fhx7mth1tiud6as`),
exposes authentic GAIA2 app tools, and grades final env-state faithfully against
the scenario's oracle mutations.
"""
from __future__ import annotations

import copy
import json
import uuid


def _unwrap_json(raw) -> dict:
    if isinstance(raw, list) and len(raw) == 1 and isinstance(raw[0], dict):
        return copy.deepcopy(raw[0])
    if isinstance(raw, dict):
        return copy.deepcopy(raw)
    if isinstance(raw, str):
        return json.loads(raw)
    raise ValueError(f"unexpected scenario_state asset type: {type(raw).__name__}")


def _norm(s: str) -> str:
    return " ".join(str(s or "").strip().lower().split())


class Environment:
    tools = [
        {
            "name": "messages_list_conversations",
            "description": "List recent conversations in the Messages app, ordered from most recently updated to oldest.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of conversations to return (default 5, max 12).",
                    }
                },
            },
        },
        {
            "name": "contacts_search",
            "description": "Search the user's Contacts by first name, last name, full name, email, or city.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Case-insensitive substring to match against contact fields.",
                    }
                },
                "required": ["query"],
            },
        },
        {
            "name": "calendar_list_events",
            "description": "List events from the user's Calendar, optionally filtered by a YYYY-MM-DD date prefix.",
            "parameters": {
                "type": "object",
                "properties": {
                    "date_prefix": {
                        "type": "string",
                        "description": "Optional date prefix such as '2024-10-20' or '2024-10'.",
                    }
                },
            },
        },
        {
            "name": "calendar_add_event",
            "description": "Add a new event to the user's Calendar.",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Event title, e.g. 'Dinner Party'."},
                    "start_datetime": {
                        "type": "string",
                        "description": "Start time in 'YYYY-MM-DD HH:MM:SS' format.",
                    },
                    "end_datetime": {
                        "type": "string",
                        "description": "End time in 'YYYY-MM-DD HH:MM:SS' format.",
                    },
                    "location": {"type": "string", "description": "Event location, e.g. 'Home'."},
                    "description": {"type": "string", "description": "Optional event description."},
                    "tag": {"type": "string", "description": "Optional category tag."},
                    "attendees": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of attendee names or emails.",
                    },
                },
                "required": ["title", "start_datetime", "end_datetime"],
            },
        },
        {
            "name": "emails_send",
            "description": "Send an email from the user's Emails app.",
            "parameters": {
                "type": "object",
                "properties": {
                    "recipients": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of recipient email addresses.",
                    },
                    "subject": {"type": "string", "description": "Email subject line."},
                    "content": {"type": "string", "description": "Email body text."},
                    "cc": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of CC email addresses.",
                    },
                },
                "required": ["recipients", "subject", "content"],
            },
        },
        {
            "name": "emails_list_sent",
            "description": "List emails currently in the user's SENT folder.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "shopping_search_products",
            "description": "Search products and their variants (with item_id, price, availability, and options) in the Shopping app.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Case-insensitive keyword(s) to search product names and options.",
                    }
                },
                "required": ["query"],
            },
        },
        {
            "name": "shopping_add_to_cart",
            "description": "Add a specific product variant to the Shopping cart by its item_id.",
            "parameters": {
                "type": "object",
                "properties": {
                    "item_id": {"type": "string", "description": "Exact variant item_id from shopping_search_products."},
                    "quantity": {"type": "integer", "description": "Quantity to add (default 1)."},
                },
                "required": ["item_id"],
            },
        },
        {
            "name": "shopping_checkout",
            "description": "Place an order for all items currently in the Shopping cart.",
            "parameters": {
                "type": "object",
                "properties": {
                    "discount_code": {"type": "string", "description": "Optional discount code."}
                },
            },
        },
    ]

    def __init__(self, task: dict):
        assets = task.get("assets") or {}
        scenario = _unwrap_json(assets["scenario_state"])
        self.scenario_id = scenario["scenario_id"]
        self.current_datetime = scenario["current_datetime"]
        self.user_name = scenario["user_name"]
        self.user_email = scenario["user_email"]

        apps = scenario["apps"]
        self.conversations = list(apps["Messages"]["conversations"])
        self.contacts = list(apps["Contacts"]["contacts"])
        self.calendar_events = list(apps["Calendar"]["events"])
        self.initial_calendar_ids = {e["event_id"] for e in self.calendar_events}
        self.inbox_emails = list(apps["Emails"]["inbox"])
        self.sent_emails: list[dict] = list(apps["Emails"].get("sent") or [])
        self.products: dict[str, dict] = dict(apps["Shopping"]["products"])
        self.cart: dict[str, int] = dict(apps["Shopping"].get("cart") or {})
        self.orders: list[dict] = list(apps["Shopping"].get("orders") or [])

        # Index all variants by item_id for fast validation
        self._variants: dict[str, dict] = {}
        for pid, prod in self.products.items():
            for vid, var in (prod.get("variants") or {}).items():
                self._variants[vid] = {
                    "product_id": pid,
                    "product_name": prod["name"],
                    **var,
                }

        self._oracle_events = list(scenario.get("oracle_events") or [])

    def call(self, name: str, arguments: dict) -> str:
        if name == "messages_list_conversations":
            limit = int(arguments.get("limit", 5))
            limit = max(1, min(limit, len(self.conversations)))
            return json.dumps(self.conversations[:limit], ensure_ascii=False)

        if name == "contacts_search":
            q = _norm(arguments.get("query", ""))
            if not q:
                raise ValueError("query must be non-empty")
            tokens = q.split()
            matches = []
            for c in self.contacts:
                hay = _norm(
                    f"{c.get('first_name','')} {c.get('last_name','')} {c.get('email','')} {c.get('city_living','')}"
                )
                if all(tok in hay for tok in tokens):
                    matches.append(c)
            return json.dumps(matches[:25], ensure_ascii=False)

        if name == "calendar_list_events":
            prefix = str(arguments.get("date_prefix", "") or "").strip()
            if prefix:
                hits = [e for e in self.calendar_events if prefix in str(e.get("start_datetime", ""))]
            else:
                hits = self.calendar_events[:20]
            return json.dumps(hits[:30], ensure_ascii=False)

        if name == "calendar_add_event":
            title = str(arguments["title"]).strip()
            start_dt = str(arguments["start_datetime"]).strip()
            end_dt = str(arguments["end_datetime"]).strip()
            if not title or not start_dt or not end_dt:
                raise ValueError("title, start_datetime, and end_datetime are required")
            ev = {
                "event_id": uuid.uuid4().hex,
                "title": title,
                "start_datetime": start_dt,
                "end_datetime": end_dt,
                "location": str(arguments.get("location", "") or "").strip(),
                "description": str(arguments.get("description", "") or "").strip(),
                "tag": str(arguments.get("tag", "") or "").strip(),
                "attendees": list(arguments.get("attendees") or []),
            }
            self.calendar_events.append(ev)
            return json.dumps({"status": "created", "event": ev}, ensure_ascii=False)

        if name == "emails_send":
            recipients = arguments.get("recipients")
            if isinstance(recipients, str):
                recipients = [recipients]
            if not isinstance(recipients, list) or not recipients:
                raise ValueError("recipients must be a non-empty list of email addresses")
            recipients = [str(r).strip() for r in recipients if str(r).strip()]
            subject = str(arguments.get("subject", "")).strip()
            content = str(arguments.get("content", "")).strip()
            cc = arguments.get("cc") or []
            if isinstance(cc, str):
                cc = [cc] if cc.strip() else []
            msg = {
                "email_id": uuid.uuid4().hex,
                "sender": self.user_email,
                "recipients": recipients,
                "cc": [str(x).strip() for x in cc],
                "subject": subject,
                "content": content,
            }
            self.sent_emails.append(msg)
            return json.dumps({"status": "sent", "email_id": msg["email_id"], "recipients": recipients}, ensure_ascii=False)

        if name == "emails_list_sent":
            return json.dumps(self.sent_emails, ensure_ascii=False)

        if name == "shopping_search_products":
            q = _norm(arguments.get("query", ""))
            if not q:
                raise ValueError("query must be non-empty")
            tokens = q.split()
            hits = []
            for pid, prod in self.products.items():
                hay = _norm(prod["name"] + " " + json.dumps(prod.get("variants", {}), ensure_ascii=False))
                if all(tok in hay for tok in tokens):
                    hits.append(prod)
            return json.dumps(hits[:15], ensure_ascii=False)

        if name == "shopping_add_to_cart":
            item_id = str(arguments["item_id"]).strip()
            qty = int(arguments.get("quantity", 1))
            if item_id not in self._variants:
                raise ValueError(f"unknown item_id: {item_id!r}")
            if not self._variants[item_id].get("available", True):
                raise ValueError(f"item_id is out of stock: {item_id!r}")
            if qty <= 0:
                raise ValueError("quantity must be positive")
            self.cart[item_id] = self.cart.get(item_id, 0) + qty
            return json.dumps(
                {
                    "status": "added",
                    "item_id": item_id,
                    "product_name": self._variants[item_id]["product_name"],
                    "quantity_in_cart": self.cart[item_id],
                },
                ensure_ascii=False,
            )

        if name == "shopping_checkout":
            if not self.cart:
                raise ValueError("cart is empty")
            order_items = {k: v for k, v in self.cart.items()}
            total = round(
                sum(float(self._variants[k]["price"]) * qty for k, qty in order_items.items()),
                2,
            )
            order = {
                "order_id": uuid.uuid4().hex,
                "items": order_items,
                "total": total,
                "discount_code": str(arguments.get("discount_code", "") or ""),
            }
            self.orders.append(order)
            self.cart.clear()
            return json.dumps({"status": "ordered", "order": order}, ensure_ascii=False)

        raise KeyError(f"unknown tool: {name}")

    def state(self) -> dict:
        # 1. Calendar check against oracle Calendar.add_calendar_event
        new_events = [e for e in self.calendar_events if e["event_id"] not in self.initial_calendar_ids]
        calendar_ok = any(
            "dinner party" in _norm(e.get("title", ""))
            and "2024-10-20 17:00" in str(e.get("start_datetime", ""))
            and "2024-10-20 21:00" in str(e.get("end_datetime", ""))
            and "home" in _norm(e.get("location", ""))
            for e in new_events
        )

        # 2. Emails check against oracle two separate Emails.send_email calls
        expected_recipients = {"kare.sorensen@gaia2mail.com", "nalinee.srisuk@gaia2mail.com"}
        matched_recipients: set[str] = set()
        unexpected_email = False
        for m in self.sent_emails:
            recips = [r.lower() for r in m.get("recipients", [])]
            body = _norm(m.get("subject", "") + " " + m.get("content", ""))
            if len(recips) == 1 and recips[0] in expected_recipients:
                if "room next door" in body and ("dinner" in body or "party" in body):
                    matched_recipients.add(recips[0])
            else:
                unexpected_email = True
        emails_ok = (matched_recipients == expected_recipients) and not unexpected_email

        # 3. Shopping check against oracle Shopping.add_to_cart + Shopping.checkout
        expected_items = {
            "e6a28b9591674875819577e8fff89358",
            "d808649fdf3f47d6b8fb3f85c3c01e88",
        }
        ordered_items: set[str] = set()
        for o in self.orders:
            for item_id, qty in (o.get("items") or {}).items():
                if qty >= 1:
                    ordered_items.add(item_id)
        shopping_ok = (ordered_items == expected_items) and (len(self.orders) >= 1) and (len(self.cart) == 0)

        return {
            "calendar_ok": calendar_ok,
            "emails_ok": emails_ok,
            "shopping_ok": shopping_ok,
            "sent_email_count": len(self.sent_emails),
            "orders_count": len(self.orders),
            "verified": bool(calendar_ok and emails_ok and shopping_ok),
        }
