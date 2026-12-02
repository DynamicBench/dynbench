"""MCP-Universe GitHub Repository Management MCP sandbox (SalesforceAIResearch/MCP-Universe).

Loads the pinned upstream task config `github_task_0022.json`, serves faithful
GitHub MCP server tools inside Docker (with an offline public repo search index
and mutable personal account repositories/branches/files), and evaluates every
official `evaluators` rule from the upstream JSON spec deterministically.
"""
from __future__ import annotations

import copy
import json

ACCOUNT_OWNER = "mcp-agent"

PUBLIC_CATALOG = [
    {
        "owner": "modelcontextprotocol",
        "name": "modelcontextprotocol",
        "full_name": "modelcontextprotocol/modelcontextprotocol",
        "html_url": "https://github.com/modelcontextprotocol/modelcontextprotocol",
        "description": "Official specification and documentation for the Model Context Protocol (MCP).",
        "default_branch": "main",
    },
    {
        "owner": "github",
        "name": "github-mcp-server",
        "full_name": "github/github-mcp-server",
        "html_url": "https://github.com/github/github-mcp-server",
        "description": "GitHub's official MCP Server for repository management, issues, pull requests, and code search.",
        "default_branch": "main",
    },
    {
        "owner": "SalesforceAIResearch",
        "name": "MCP-Universe",
        "full_name": "SalesforceAIResearch/MCP-Universe",
        "html_url": "https://github.com/SalesforceAIResearch/MCP-Universe",
        "description": "Benchmarking Large Language Models with Real-World Model Context Protocol Servers.",
        "default_branch": "main",
    },
    {
        "owner": "modelcontextprotocol",
        "name": "python-sdk",
        "full_name": "modelcontextprotocol/python-sdk",
        "html_url": "https://github.com/modelcontextprotocol/python-sdk",
        "description": "The official Python SDK for Model Context Protocol servers and clients.",
        "default_branch": "main",
    },
]


def _unwrap_task(raw) -> dict:
    if isinstance(raw, list) and len(raw) == 1 and isinstance(raw[0], dict):
        return copy.deepcopy(raw[0])
    if isinstance(raw, dict):
        return copy.deepcopy(raw)
    if isinstance(raw, str):
        return json.loads(raw)
    raise ValueError(f"unexpected task_json asset type: {type(raw).__name__}")


def _clean_path(path: str) -> str:
    p = str(path or "").strip().lstrip("/")
    if not p or ".." in p.split("/"):
        raise ValueError(f"invalid repository path: {path!r}")
    return p


class Environment:
    tools = [
        {
            "name": "get_me",
            "description": "Return the authenticated GitHub personal account username for creating repositories.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "search_repositories",
            "description": "Search GitHub repositories by keywords to find official repository names and URLs.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search keywords, e.g. 'modelcontextprotocol' or 'github mcp server'."}
                },
                "required": ["query"],
            },
        },
        {
            "name": "create_repository",
            "description": "Create a new GitHub repository under the authenticated personal account.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Repository name, e.g. 'MCP-Universe-Research'."},
                    "description": {"type": "string", "description": "Optional repository description."},
                    "autoInit": {"type": "boolean", "description": "If true, initialize the 'main' branch immediately."},
                },
                "required": ["name"],
            },
        },
        {
            "name": "list_branches",
            "description": "List all branch names in a repository.",
            "parameters": {
                "type": "object",
                "properties": {
                    "owner": {"type": "string", "description": "Repository owner username."},
                    "repo": {"type": "string", "description": "Repository name."},
                },
                "required": ["owner", "repo"],
            },
        },
        {
            "name": "create_branch",
            "description": "Create a new branch in a repository by branching from an existing branch (defaults to 'main'), copying all files from the base branch.",
            "parameters": {
                "type": "object",
                "properties": {
                    "owner": {"type": "string", "description": "Repository owner username."},
                    "repo": {"type": "string", "description": "Repository name."},
                    "branch": {"type": "string", "description": "New branch name, e.g. 'dev'."},
                    "from_branch": {"type": "string", "description": "Base branch to branch from (default 'main')."},
                },
                "required": ["owner", "repo", "branch"],
            },
        },
        {
            "name": "create_or_update_file",
            "description": "Create or update a file in a repository on a specified branch.",
            "parameters": {
                "type": "object",
                "properties": {
                    "owner": {"type": "string", "description": "Repository owner username."},
                    "repo": {"type": "string", "description": "Repository name."},
                    "path": {"type": "string", "description": "File path inside repository, e.g. 'README.md' or 'benchmark/__init__.py'."},
                    "content": {"type": "string", "description": "UTF-8 file content."},
                    "message": {"type": "string", "description": "Commit message."},
                    "branch": {"type": "string", "description": "Target branch name."},
                },
                "required": ["owner", "repo", "path", "content", "message", "branch"],
            },
        },
        {
            "name": "get_file_contents",
            "description": "Read a file's contents from a repository branch.",
            "parameters": {
                "type": "object",
                "properties": {
                    "owner": {"type": "string", "description": "Repository owner username."},
                    "repo": {"type": "string", "description": "Repository name."},
                    "path": {"type": "string", "description": "File path inside repository."},
                    "branch": {"type": "string", "description": "Branch name (default 'main')."},
                },
                "required": ["owner", "repo", "path"],
            },
        },
    ]

    def __init__(self, task: dict):
        assets = task.get("assets") or {}
        self.task_spec = _unwrap_task(assets["task_json"])
        self.owner = ACCOUNT_OWNER
        # repos[(owner, repo)] = {"description": str, "branches": {branch_name: {path: content}}}
        self.repos: dict[tuple[str, str], dict] = {}

    def _get_repo(self, owner: str, repo: str) -> dict:
        key = (str(owner).strip(), str(repo).strip())
        if key not in self.repos:
            raise FileNotFoundError(f"repository not found: {key[0]}/{key[1]}")
        return self.repos[key]

    def call(self, name: str, arguments: dict) -> str:
        if name == "get_me":
            return json.dumps({"login": self.owner, "html_url": f"https://github.com/{self.owner}"})

        if name == "search_repositories":
            q = str(arguments.get("query", "")).strip().lower()
            if not q:
                raise ValueError("query must be non-empty")
            tokens = [t for t in q.replace("/", " ").replace("-", " ").split() if t]
            hits = []
            for entry in PUBLIC_CATALOG:
                hay = f"{entry['full_name']} {entry['description']}".lower().replace("-", " ")
                if any(tok in hay for tok in tokens):
                    hits.append(entry)
            for (own, rname), rdata in self.repos.items():
                hay = f"{own}/{rname} {rdata.get('description', '')}".lower().replace("-", " ")
                if any(tok in hay for tok in tokens):
                    hits.append({
                        "owner": own,
                        "name": rname,
                        "full_name": f"{own}/{rname}",
                        "html_url": f"https://github.com/{own}/{rname}",
                        "description": rdata.get("description", ""),
                        "default_branch": "main",
                    })
            return json.dumps({"total_count": len(hits), "items": hits}, ensure_ascii=False)

        if name == "create_repository":
            rname = str(arguments["name"]).strip()
            if not rname or "/" in rname:
                raise ValueError(f"invalid repository name: {rname!r}")
            key = (self.owner, rname)
            if key in self.repos:
                raise ValueError(f"repository already exists: {self.owner}/{rname}")
            branches = {"main": {}}
            self.repos[key] = {
                "description": str(arguments.get("description", "") or ""),
                "branches": branches,
            }
            return json.dumps({
                "owner": self.owner,
                "name": rname,
                "full_name": f"{self.owner}/{rname}",
                "html_url": f"https://github.com/{self.owner}/{rname}",
                "default_branch": "main",
            })

        if name == "list_branches":
            r = self._get_repo(arguments["owner"], arguments["repo"])
            return json.dumps({"branches": sorted(r["branches"].keys())})

        if name == "create_branch":
            r = self._get_repo(arguments["owner"], arguments["repo"])
            branch = str(arguments["branch"]).strip()
            from_branch = str(arguments.get("from_branch", "main") or "main").strip()
            if not branch:
                raise ValueError("branch name must be non-empty")
            if from_branch not in r["branches"]:
                raise FileNotFoundError(f"base branch not found: {from_branch!r}")
            if branch in r["branches"]:
                raise ValueError(f"branch already exists: {branch!r}")
            r["branches"][branch] = dict(r["branches"][from_branch])
            return json.dumps({"status": "created", "branch": branch, "from_branch": from_branch})

        if name == "create_or_update_file":
            r = self._get_repo(arguments["owner"], arguments["repo"])
            branch = str(arguments["branch"]).strip()
            if branch not in r["branches"]:
                raise FileNotFoundError(f"branch not found: {branch!r}")
            path = _clean_path(arguments["path"])
            content = str(arguments["content"])
            r["branches"][branch][path] = content
            return json.dumps({"status": "committed", "branch": branch, "path": path, "bytes": len(content.encode("utf-8"))})

        if name == "get_file_contents":
            r = self._get_repo(arguments["owner"], arguments["repo"])
            branch = str(arguments.get("branch", "main") or "main").strip()
            if branch not in r["branches"]:
                raise FileNotFoundError(f"branch not found: {branch!r}")
            path = _clean_path(arguments["path"])
            if path not in r["branches"][branch]:
                raise FileNotFoundError(f"file not found: {path!r} on branch {branch!r}")
            return r["branches"][branch][path]

        raise KeyError(f"unknown tool: {name}")

    def _sub(self, val):
        if isinstance(val, str):
            return val.replace("{{GITHUB_PERSONAL_ACCOUNT_NAME}}", self.owner)
        if isinstance(val, dict):
            return {k: self._sub(v) for k, v in val.items()}
        if isinstance(val, list):
            return [self._sub(v) for v in val]
        return val

    def _eval_rule(self, ev: dict) -> tuple[bool, str]:
        op = ev.get("op")
        args = self._sub(ev.get("op_args"))
        val = self._sub(ev.get("value"))

        if op == "github.check_repository":
            owner, _, repo = str(args).partition("/")
            ok = (owner, repo) in self.repos
            return ok, f"check_repository:{args}"

        if op == "github.check_branches_exist":
            key = (args["owner"], args["repo"])
            if key not in self.repos:
                return False, f"check_branches_exist:missing_repo:{key}"
            r = self.repos[key]
            path = args.get("path")
            missing = []
            for b in args.get("branches", []):
                if b not in r["branches"] or (path and path not in r["branches"][b]):
                    missing.append(b)
            return len(missing) == 0, f"check_branches_exist:{missing}"

        if op == "github.check_file_content":
            key = (args["owner"], args["repo"])
            if key not in self.repos:
                return False, f"check_file_content:missing_repo"
            r = self.repos[key]
            b, p = args["branch"], args["path"]
            got = r["branches"].get(b, {}).get(p)
            if got is None:
                return False, f"check_file_content:missing:{b}:{p}"
            ok = got.strip() == str(val).strip()
            return ok, f"check_file_content:{b}:{p}"

        if op == "github.file_content_include":
            key = (args["owner"], args["repo"])
            if key not in self.repos:
                return False, f"file_content_include:missing_repo"
            r = self.repos[key]
            b, p = args["branch"], args["path"]
            got = r["branches"].get(b, {}).get(p)
            if got is None:
                return False, f"file_content_include:missing:{b}:{p}"
            expected_items = val if isinstance(val, list) else [val]
            ok = all(str(item).strip() in got for item in expected_items)
            return ok, f"file_content_include:{b}:{p}"

        raise ValueError(f"unsupported evaluator op: {op!r}")

    def state(self) -> dict:
        evaluators = self.task_spec.get("evaluators") or []
        passed = 0
        failed = []
        for idx, ev in enumerate(evaluators):
            ok, label = self._eval_rule(ev)
            if ok:
                passed += 1
            else:
                failed.append(f"{idx}:{label}")
        total = len(evaluators)
        return {
            "checks_passed": passed,
            "checks_total": total,
            "failed_checks": failed,
            "verified": bool(total > 0 and passed == total),
        }
