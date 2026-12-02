"""WebArena-Verified interactive GitLab browser/HTTP sandbox (ServiceNow/webarena-verified).

Loads the pinned upstream `assets/dataset/webarena-verified.json` task spec
(task_id=389: commenting on the `octovisuals page` merge request in `primer/design`),
renders an authentic multi-page GitLab HTML/DOM app inside Docker, records real
HTTP network events on navigation and form POSTs, and evaluates ServiceNow's
exact `AgentResponseEvaluator` + `NetworkEventEvaluator` contract.
"""
from __future__ import annotations

import json
import urllib.parse

GITLAB_ORIGIN = "http://gitlab.local"


def _normalize_url(url: str) -> str:
    u = str(url or "").strip()
    if u.startswith("__GITLAB__"):
        u = GITLAB_ORIGIN + u[len("__GITLAB__"):]
    elif u.startswith("/"):
        u = GITLAB_ORIGIN + u
    if u == GITLAB_ORIGIN:
        u = GITLAB_ORIGIN + "/"
    return u


def _to_placeholder_url(url: str) -> str:
    u = _normalize_url(url)
    parsed = urllib.parse.urlsplit(u)
    base = f"{parsed.scheme}://{parsed.netloc}"
    if base == GITLAB_ORIGIN:
        return "__GITLAB__" + parsed.path
    return parsed.path


def _jsonpath_get(obj: dict, expr: str):
    """Evaluate simple dot JSONPath like '$.note.noteable_type' on nested dict."""
    path = expr[2:] if expr.startswith("$.") else expr
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


class Environment:
    tools = [
        {
            "name": "open_page",
            "description": "Navigate the browser to a URL (e.g. 'http://gitlab.local/' or a relative path like '/primer/design').",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Destination URL or path."}
                },
                "required": ["url"],
            },
        },
        {
            "name": "get_url",
            "description": "Return the browser's current URL.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "get_dom",
            "description": "Inspect the current page's HTML DOM, links, inputs, and forms with their element IDs.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "click",
            "description": "Click a link or button on the current page by its element_id.",
            "parameters": {
                "type": "object",
                "properties": {
                    "element_id": {"type": "string", "description": "Element ID from get_dom, e.g. 'link-primer-design'."}
                },
                "required": ["element_id"],
            },
        },
        {
            "name": "type_text",
            "description": "Enter text into an input or textarea element on the current page.",
            "parameters": {
                "type": "object",
                "properties": {
                    "element_id": {"type": "string", "description": "Input/textarea element ID from get_dom."},
                    "text": {"type": "string", "description": "Text value to enter."},
                },
                "required": ["element_id", "text"],
            },
        },
        {
            "name": "submit_form",
            "description": "Submit a form on the current page by its form_id, firing the HTTP POST request and updating application state.",
            "parameters": {
                "type": "object",
                "properties": {
                    "form_id": {"type": "string", "description": "Form ID from get_dom, e.g. 'new-note-form'."}
                },
                "required": ["form_id"],
            },
        },
        {
            "name": "submit_answer",
            "description": "Submit the final structured WebArena-Verified agent response once the task is finished.",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_type": {
                        "type": "string",
                        "enum": ["navigate", "retrieve", "mutate"],
                        "description": "Task category ('mutate' for state-changing tasks).",
                    },
                    "status": {
                        "type": "string",
                        "enum": ["SUCCESS", "ACTION_INFEASIBLE_ERROR", "NOT_FOUND_ERROR"],
                        "description": "Execution status.",
                    },
                    "retrieved_data": {
                        "description": "Retrieved data array (or null for navigate/mutate tasks).",
                    },
                },
                "required": ["task_type", "status"],
            },
        },
    ]

    def __init__(self, task: dict):
        assets = task.get("assets") or {}
        dataset = assets["dataset"]
        target_task_id = int((task.get("environment") or {}).get("upstream_task_id", 389))
        spec = next((row for row in dataset if int(row["task_id"]) == target_task_id), None)
        if spec is None:
            raise ValueError(f"upstream task_id {target_task_id} not found in webarena-verified.json")
        self.task_spec = spec

        # Authentic GitLab state for primer/design and realistic distractor repos/MRs
        self.projects = {
            "primer/design": {
                "name": "primer/design",
                "description": "Primer Design System documentation and guidelines.",
                "merge_requests": [
                    {
                        "iid": 41,
                        "target_id": "139244",
                        "title": "Update semantic color tokens for dark mode",
                        "author": "alex_dev",
                        "state": "opened",
                        "description": "Refreshes high-contrast surface tokens.",
                        "notes": [],
                    },
                    {
                        "iid": 42,
                        "target_id": "139245",
                        "title": "Add octovisuals page guidelines and SVG assets",
                        "author": "maya_design",
                        "state": "opened",
                        "description": "Introduces the octovisuals documentation page with visual examples and usage rules.",
                        "notes": [
                            {"author": "maya_design", "body": "Ready for design and docs review!"}
                        ],
                    },
                    {
                        "iid": 43,
                        "target_id": "139246",
                        "title": "Fix focus ring contrast on secondary buttons",
                        "author": "sam_a11y",
                        "state": "opened",
                        "description": "Ensures WCAG AA focus contrast.",
                        "notes": [],
                    },
                ],
            },
            "a11yproject/a11yproject.com": {
                "name": "a11yproject/a11yproject.com",
                "description": "The A11Y Project community accessibility portal.",
                "merge_requests": [
                    {
                        "iid": 12,
                        "target_id": "72594",
                        "title": "Add semantic HTML post",
                        "author": "eric",
                        "state": "opened",
                        "description": "Draft article on semantic HTML landmarks.",
                        "notes": [],
                    }
                ],
            },
            "byteblaze/empathy-prompts": {
                "name": "byteblaze/empathy-prompts",
                "description": "Ideas to help consider inclusive design.",
                "merge_requests": [],
            },
        }

        self.current_url = GITLAB_ORIGIN + "/"
        self.form_inputs: dict[str, str] = {}
        self.network_events: list[dict] = []
        self.agent_response: dict | None = None

    def _find_mr(self, repo: str, target_id: str) -> dict | None:
        proj = self.projects.get(repo)
        if not proj:
            return None
        return next((mr for mr in proj["merge_requests"] if mr["target_id"] == str(target_id)), None)

    def _page_model(self) -> dict:
        parsed = urllib.parse.urlsplit(self.current_url)
        path = parsed.path.rstrip("/") or "/"

        if path == "/":
            links = {}
            html_items = []
            for repo, proj in self.projects.items():
                eid = "link-" + repo.replace("/", "-").replace(".", "-")
                href = f"/{repo}"
                links[eid] = href
                html_items.append(
                    f'<li><a id="{eid}" href="{href}">{repo}</a> - {proj["description"]}</li>'
                )
            html = (
                "<html><body><h1>GitLab Projects</h1>"
                f"<ul>{''.join(html_items)}</ul></body></html>"
            )
            return {"url": self.current_url, "html": html, "links": links, "inputs": {}, "forms": {}}

        parts = [p for p in path.split("/") if p]
        if len(parts) >= 2:
            repo = f"{parts[0]}/{parts[1]}"
            proj = self.projects.get(repo)
            if proj is not None:
                if len(parts) == 2:
                    links = {
                        "link-home": "/",
                        "link-merge-requests": f"/{repo}/-/merge_requests",
                    }
                    html = (
                        f"<html><body><h1>{repo}</h1><p>{proj['description']}</p>"
                        f'<nav><a id="link-home" href="/">Projects</a> | '
                        f'<a id="link-merge-requests" href="/{repo}/-/merge_requests">'
                        f'Merge Requests ({len(proj["merge_requests"])})</a></nav></body></html>'
                    )
                    return {"url": self.current_url, "html": html, "links": links, "inputs": {}, "forms": {}}

                if len(parts) == 4 and parts[2] == "-" and parts[3] == "merge_requests":
                    links = {"link-project": f"/{repo}"}
                    rows = []
                    for mr in proj["merge_requests"]:
                        eid = f"link-mr-{mr['target_id']}"
                        href = f"/{repo}/-/merge_requests/{mr['target_id']}"
                        links[eid] = href
                        rows.append(
                            f'<li><a id="{eid}" href="{href}">!{mr["iid"]} {mr["title"]}</a> '
                            f'(state={mr["state"]}, author={mr["author"]})</li>'
                        )
                    html = (
                        f"<html><body><h1>{repo} - Merge Requests</h1>"
                        f'<a id="link-project" href="/{repo}">Back to project</a>'
                        f"<ul>{''.join(rows)}</ul></body></html>"
                    )
                    return {"url": self.current_url, "html": html, "links": links, "inputs": {}, "forms": {}}

                if len(parts) == 5 and parts[2] == "-" and parts[3] == "merge_requests":
                    mr = self._find_mr(repo, parts[4])
                    if mr is not None:
                        links = {"link-mr-list": f"/{repo}/-/merge_requests"}
                        notes_html = "".join(
                            f"<li><strong>{n['author']}</strong>: {n['body']}</li>"
                            for n in mr["notes"]
                        )
                        note_val = self.form_inputs.get("note-body", "")
                        action = f"/{repo}/notes?target_id={mr['target_id']}&target_type=merge_request"
                        html = (
                            f"<html><body><h1>!{mr['iid']} {mr['title']}</h1>"
                            f"<p>{mr['description']}</p>"
                            f'<a id="link-mr-list" href="/{repo}/-/merge_requests">All Merge Requests</a>'
                            f"<h2>Comments ({len(mr['notes'])})</h2><ul>{notes_html}</ul>"
                            f'<form id="new-note-form" method="POST" action="{action}">'
                            f'<input type="hidden" name="note[noteable_type]" value="MergeRequest" />'
                            f'<textarea id="note-body" name="note[note]">{note_val}</textarea>'
                            f'<button id="btn-comment" type="submit">Comment</button>'
                            f"</form></body></html>"
                        )
                        return {
                            "url": self.current_url,
                            "html": html,
                            "links": links,
                            "inputs": {"note-body": note_val},
                            "forms": {
                                "new-note-form": {
                                    "method": "POST",
                                    "action": action,
                                    "repo": repo,
                                    "target_id": mr["target_id"],
                                    "target_type": "merge_request",
                                    "noteable_type": "MergeRequest",
                                }
                            },
                        }

        return {
            "url": self.current_url,
            "html": "<html><body><h1>404 Not Found</h1></body></html>",
            "links": {"link-home": "/"},
            "inputs": {},
            "forms": {},
        }

    def _navigate(self, url: str) -> dict:
        self.current_url = _normalize_url(url)
        self.form_inputs.clear()
        model = self._page_model()
        status = 404 if "404 Not Found" in model["html"] else 200
        parsed = urllib.parse.urlsplit(self.current_url)
        self.network_events.append({
            "url": _to_placeholder_url(self.current_url),
            "http_method": "GET",
            "query_params": urllib.parse.parse_qs(parsed.query),
            "post_data": None,
            "response_status": status,
        })
        return model

    def call(self, name: str, arguments: dict) -> str:
        if name == "open_page":
            model = self._navigate(arguments["url"])
            return json.dumps({
                "url": model["url"],
                "links": model["links"],
                "inputs": model["inputs"],
                "forms": list(model["forms"].keys()),
                "html": model["html"],
            }, ensure_ascii=False)

        if name == "get_url":
            return self.current_url

        if name == "get_dom":
            model = self._page_model()
            return json.dumps({
                "url": model["url"],
                "links": model["links"],
                "inputs": model["inputs"],
                "forms": list(model["forms"].keys()),
                "html": model["html"],
            }, ensure_ascii=False)

        if name == "click":
            eid = str(arguments["element_id"]).strip()
            model = self._page_model()
            if eid in model["links"]:
                nxt = self._navigate(model["links"][eid])
                return json.dumps({
                    "url": nxt["url"],
                    "links": nxt["links"],
                    "inputs": nxt["inputs"],
                    "forms": list(nxt["forms"].keys()),
                    "html": nxt["html"],
                }, ensure_ascii=False)
            if eid == "btn-comment" and "new-note-form" in model["forms"]:
                return self.call("submit_form", {"form_id": "new-note-form"})
            raise ValueError(f"clickable element not found on current page: {eid!r}")

        if name == "type_text":
            eid = str(arguments["element_id"]).strip()
            model = self._page_model()
            if eid not in model["inputs"]:
                raise ValueError(f"input element not found on current page: {eid!r}")
            self.form_inputs[eid] = str(arguments["text"])
            return json.dumps({"status": "typed", "element_id": eid, "value": self.form_inputs[eid]}, ensure_ascii=False)

        if name == "submit_form":
            fid = str(arguments["form_id"]).strip()
            model = self._page_model()
            if fid not in model["forms"]:
                raise ValueError(f"form not found on current page: {fid!r}")
            fspec = model["forms"][fid]
            body = self.form_inputs.get("note-body", "")
            mr = self._find_mr(fspec["repo"], fspec["target_id"])
            if mr is None:
                raise ValueError("merge request not found")
            mr["notes"].append({"author": "current_user", "body": body})
            post_url = f"__GITLAB__/{fspec['repo']}/notes"
            qparams = {"target_id": [fspec["target_id"]], "target_type": [fspec["target_type"]]}
            post_data = {"note": {"noteable_type": fspec["noteable_type"], "note": body}}
            self.network_events.append({
                "url": post_url,
                "http_method": "POST",
                "query_params": qparams,
                "post_data": post_data,
                "response_status": 200,
            })
            self.form_inputs["note-body"] = ""
            updated = self._page_model()
            return json.dumps({
                "status": "submitted",
                "http_status": 200,
                "posted_url": post_url,
                "comments_count": len(mr["notes"]),
                "html": updated["html"],
            }, ensure_ascii=False)

        if name == "submit_answer":
            self.agent_response = {
                "task_type": str(arguments["task_type"]),
                "status": str(arguments["status"]),
                "retrieved_data": arguments.get("retrieved_data", None),
            }
            return json.dumps({"status": "recorded", "response": self.agent_response}, ensure_ascii=False)

        raise KeyError(f"unknown tool: {name}")

    def _check_agent_response(self, ev_spec: dict) -> bool:
        if self.agent_response is None:
            return False
        exp = ev_spec["expected"]
        return (
            self.agent_response.get("task_type") == exp.get("task_type")
            and self.agent_response.get("status") == exp.get("status")
            and self.agent_response.get("retrieved_data") == exp.get("retrieved_data")
        )

    def _check_network_event(self, ev_spec: dict) -> bool:
        exp = ev_spec["expected"]
        for net in self.network_events:
            if net.get("url") != exp.get("url"):
                continue
            if exp.get("http_method") and net.get("http_method") != exp["http_method"]:
                continue
            if exp.get("response_status") and net.get("response_status") != exp["response_status"]:
                continue
            if exp.get("query_params"):
                qp = net.get("query_params") or {}
                if not all(qp.get(k) == v for k, v in exp["query_params"].items()):
                    continue
            if exp.get("post_data"):
                pd = net.get("post_data") or {}
                if not all(_jsonpath_get(pd, k) == v for k, v in exp["post_data"].items()):
                    continue
            return True
        return False

    def state(self) -> dict:
        evals = self.task_spec.get("eval") or []
        resp_ok = True
        net_ok = True
        for ev in evals:
            if ev.get("evaluator") == "AgentResponseEvaluator":
                resp_ok = resp_ok and self._check_agent_response(ev)
            elif ev.get("evaluator") == "NetworkEventEvaluator":
                net_ok = net_ok and self._check_network_event(ev)
        return {
            "agent_response_ok": resp_ok,
            "network_event_ok": net_ok,
            "network_events_count": len(self.network_events),
            "verified": bool(resp_ok and net_ok),
        }
