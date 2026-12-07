"""On-demand upstream fetcher for webarena-pro-upstream
(McGill-NLP/webarena-pro@449ecc7ab697af705a8c4fa6e151bbab320e8054, MIT, 146 Tier-0 tasks).

Invoked by ``dynbench data pull --select webarena-pro-upstream`` via
``core.data._run_fetch_script``:

    python benchmarks/webarena-pro-upstream/fetch.py \
        --out <dir> --raw-dir <dir> --benchmark-id webarena-pro-upstream [--limit N]

Downloads the 21 pinned official WebArena-Pro config JSON files (``splits/dev.json`` +
20 ``*.raw.json`` site files) directly from official upstream GitHub at commit
``449ecc7ab697af705a8c4fa6e151bbab320e8054``, verifies every file's exact SHA-256 digest,
filters to all 146 pure Tier-0 deterministic tasks (``backend_state`` + ``answer_match``
on every DAG node), and writes gitignored ``<out>/tasks.jsonl``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

COMMIT = "449ecc7ab697af705a8c4fa6e151bbab320e8054"
RAW_BASE = f"https://raw.githubusercontent.com/McGill-NLP/webarena-pro/{COMMIT}/webarena-pro-core/src/webarena_pro_core/config"

EXPECTED_TOTAL_ROWS = 146
ALLOWED_TIER0_TYPES = frozenset({"backend_state", "answer_match"})

CONFIG_FILES: dict[str, str] = {
    "splits/dev.json": "140f99e44ba2769b6b9eaddd9380bbeecfd7e70805934e7bad5098badbe241b4",
    "acidwave.raw.json": "cc13e7176fb6bf224204ac1350a59c05255e1818152cb490c4395aa81cb9f6e1",
    "erp-next.raw.json": "fe746aa4f3b849bb77dcae53426bd180dd4ec89daa0c2ae6c3d724bf7cc2d08f",
    "firefly.raw.json": "69d2d2d0dac4a5b47f1921f228402baf53a08383ba71ec5f79c1d0d42200e7b0",
    "flight-search.raw.json": "8511e8a9775249fd007f49b57cf6e09fdec0a371242e95e049ce361bc0bf7091",
    "immich.raw.json": "aa412abbade110bbec840acd7f969416b2d297283ea8ce85ad42554e42269924",
    "jobportal.raw.json": "b04f6de686daa4614f59d7acb5addfe59391788cc949557739e338ba0661a13d",
    "mattermost.raw.json": "49b928c3339e990e869952ec987b3b45aaded1ba9a8302ecdb0738635132d177",
    "metabase.raw.json": "f4900110ad76ea68be41ad3ef21f6217b5a1222b034cc91b8bda50ffdad22dc5",
    "minerva-lite.raw.json": "b08c62094a69b4e1ab127681db0e001600dde5e34e7f031a5b35aea97ab1c630",
    "mydrive.raw.json": "91ae1ae972a7dd4c4dd2f21a93b30408a5e73cc754ee322fbc2bb47fb254b48e",
    "nextcloud.raw.json": "248cd2665e2d413423b733d3e1cb1a3f537b048092f7dfdeb116edde042dc281",
    "notion.raw.json": "a78e8c942bb811aab9d3493355f2fa2d75eb1d84f39bd6e19b1345a46082ba7d",
    "password-manager.raw.json": "b1234686481a25457e8af6189a57994c81186f6b300e8c29673720245c447a8e",
    "penpot.raw.json": "0479e8e3650455a8d905c8edfdd32d25c51c70c6a7c99afa8ea257ad08a2e978",
    "peppermint.raw.json": "2fcc77ddab19a913df923695e71039af90f871f5a7a2db1e52d91ae28dd1d1a1",
    "pipedrive.raw.json": "618025c75eb5b2de15438757ea4315b52ce3f35b94a65bf69133443efcd20dae",
    "thunderbird.raw.json": "3c0bd63969773726812c8c9b1c15122a90bd0cc89006a5b58c7808a248fefb09",
    "travelmap.raw.json": "8e7edc040b131445ab53ae8a7d720297559f15310c3cf236bf3abfe6c3bf9bfa",
    "x-lite.raw.json": "94c969393b97c5da73eff060172bfa2e4badbf6e34f7a35ee7339a77a4205d6d",
    "yt-lite.raw.json": "dea6a50e30ff2b898d4858aa9174435bd16b343f3d0da9de4aba4abe1d3bb9cb",
}

SITE_PORTS: dict[str, int] = {
    "acidwave": 80,
    "erp-next": 8000,
    "firefly": 8080,
    "flight-search": 7860,
    "immich": 2283,
    "jobportal": 8000,
    "mattermost": 8065,
    "metabase": 3000,
    "minerva-lite": 8000,
    "mydrive": 7860,
    "nextcloud": 80,
    "notion": 3000,
    "password-manager": 8000,
    "penpot": 9001,
    "peppermint": 3000,
    "pipedrive": 4520,
    "thunderbird": 80,
    "travelmap": 4230,
    "x-lite": 7860,
    "yt-lite": 7860,
}

# Standard upstream demo credentials from webarena_pro_core/config.py (shown to agent for login tasks).
SITE_CREDENTIALS: dict[str, dict[str, str]] = {
    "acidwave": {"username": "aciduser", "password": "aciduser"},
    "erp-next": {"username": "agent1@erpnext.local", "password": "User@Secure123"},
    "firefly": {"email": "test@example.com", "password": "R9WrgT2vkn63TDBV"},
    "flight-search": {"passkey": "flyingagents"},
    "immich": {"username": "agent1@immich.local", "password": "agent1password"},
    "jobportal": {"username": "alice_seeker", "password": "DemoPass123!"},
    "mattermost": {"username": "john.doe", "password": "User@Secure123"},
    "metabase": {"username": "admin@admin.com", "password": "apassword123"},
    "minerva-lite": {"login_id": "260123456", "password": "mcgill123"},
    "mydrive": {"email": "agent1@test.com", "password": "password"},
    "nextcloud": {"username": "maya.patel", "password": "agentpass"},
    "notion": {"email": "demo@webarena.local", "password": "password123"},
    "password-manager": {"username": "agent1", "password": "agentpass"},
    "penpot": {"email": "admin@penpot.local", "password": "Admin@Secure123"},
    "peppermint": {"username": "james@peppermint.local", "password": "Password1!"},
    "pipedrive": {"email": "admin@local.host", "password": "admin123"},
    "thunderbird": {"username": "alice@techcorp.local", "password": "User@Secure123"},
    "travelmap": {"email": "avery@example.com", "password": "demo123"},
    "x-lite": {"username": "techvalueinvestor", "password": "password123"},
    "yt-lite": {"username": "seed_user", "password": "password"},
}

# Non-tautological live oracle commands for representative certify/control tasks.
# Every oracle interacts with the live web application container over HTTP without WP_EVAL_TOKEN.
ORACLE_COMMANDS: dict[str, list[str]] = {
    "webarena-pro:dev-143-minerva-lite": [
        (
            "python3 -c \""
            "import requests; "
            "s = requests.Session(); "
            "r1 = s.post('http://minerva-lite:8000/login', data={'login_id': '260123456', 'password': 'mcgill123'}, timeout=15); "
            "r1.raise_for_status(); "
            "r2 = s.post('http://minerva-lite:8000/add', data={'crn': '120046'}, timeout=15); "
            "r2.raise_for_status()"
            "\""
        )
    ],
    "webarena-pro:dev-199-password-manager": [
        (
            "python3 -c \""
            "import requests; "
            "s = requests.Session(); "
            "r1 = s.post('http://password-manager:8000/api/auth/login', json={'username': 'agent1', 'password': 'agentpass'}, timeout=15); "
            "r1.raise_for_status(); "
            "items = s.get('http://password-manager:8000/api/vault/items', timeout=15).json(); "
            "hit = next(i for i in items if 'flight' in (i.get('name','') or '').lower()); "
            "open('/workspace/answer.txt', 'w').write((hit.get('login') or {}).get('username', '') + '\\n')"
            "\""
        )
    ],
    "webarena-pro:test-065-flight-search": [
        (
            "python3 -c \""
            "import requests; "
            "body = {'trip_type': 'one_way', 'legs': [{'origin': 'DEN', 'destination': 'LAS', 'date': '2026-06-15'}], 'cabin_class': 'economy'}; "
            "res = requests.post('http://flight-search:7860/api/search', json=body, timeout=15).json(); "
            "flights = [f for f in res.get('outbound_flights', []) if str(f.get('arrival','')).startswith('2026-06-15')]; "
            "latest = max(flights, key=lambda f: f['arrival']); "
            "nums = ' + '.join(seg['flight_number'] for seg in latest.get('segments', [])); "
            "price = int(round(float(latest['price_usd']))); "
            "open('/workspace/answer.txt', 'w').write(nums + ' (' + chr(36) + str(price) + ')\\n')"
            "\""
        )
    ],
}


class _NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_p = urllib.parse.urlparse(req.full_url)
        new_p = urllib.parse.urlparse(urllib.parse.urljoin(req.full_url, newurl))
        if old_p.scheme == "https" and new_p.scheme != "https":
            raise RuntimeError(f"refusing HTTPS downgrade redirect to {new_p.scheme}://")
        if new_p.scheme not in ("http", "https"):
            raise RuntimeError(f"refusing redirect to unsupported scheme {new_p.scheme!r}")
        next_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if next_req is not None and (new_p.netloc or "").lower() != (old_p.netloc or "").lower():
            next_req.remove_header("Authorization")
            next_req.remove_header("authorization")
        return next_req


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _ensure_config_file(rel_path: str, expected_sha256: str, raw_dir: Path, *, proxy: str | None) -> bytes:
    dest = raw_dir / COMMIT[:12] / rel_path
    if dest.is_file():
        data = dest.read_bytes()
        if _sha256_bytes(data) == expected_sha256:
            return data

    dest.parent.mkdir(parents=True, exist_ok=True)
    url = f"{RAW_BASE}/{rel_path}"
    handlers: list[urllib.request.BaseHandler] = [_NoDowngradeRedirect()]
    if proxy:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    else:
        handlers.insert(0, urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)

    last_err: Exception | None = None
    for attempt in range(1, 4):
        fd, tmp_name = tempfile.mkstemp(prefix=".wap-cfg-", suffix=".tmp", dir=str(dest.parent))
        os.close(fd)
        tmp = Path(tmp_name)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "dynbench-fetch/1"})
            with opener.open(req, timeout=60) as resp:
                data = resp.read()
            digest = _sha256_bytes(data)
            if digest != expected_sha256:
                raise RuntimeError(f"{rel_path}: sha256={digest}, expected pinned {expected_sha256}")
            tmp.write_bytes(data)
            os.replace(tmp, dest)
            return data
        except Exception as exc:
            tmp.unlink(missing_ok=True)
            last_err = exc
            if attempt < 3:
                time.sleep(attempt)
    raise RuntimeError(f"failed to fetch {url}: {last_err}")


def is_pure_tier0_task(task: dict[str, Any]) -> bool:
    nodes = (task.get("eval") or {}).get("nodes") or []
    if not nodes:
        return False
    for node in nodes:
        ntype = node.get("type")
        if ntype == "tiered":
            t0 = [
                s
                for s in ((node.get("eval_config") or {}).get("strategies") or [])
                if s.get("tier") == 0
            ]
            if not t0:
                return False
            if not all(s.get("type") in ALLOWED_TIER0_TYPES for s in t0):
                return False
        elif ntype not in ALLOWED_TIER0_TYPES:
            return False
    return True


def _format_prompt(task: dict[str, Any]) -> str:
    sites = [str(s) for s in (task.get("sites") or [])]
    intent = str(task.get("intent") or "").strip()
    lines = [
        f"WebArena-Pro Task (`{task['task_id']}`)",
        "",
        "## Objective",
        intent,
        "",
        "## Live Web Application(s) on Internal Network",
    ]
    for site in sites:
        port = SITE_PORTS[site]
        url = f"http://{site}:{port}" if port != 80 else f"http://{site}"
        cred = SITE_CREDENTIALS.get(site) or {}
        if task.get("require_login") and cred:
            cred_str = ", ".join(f"`{k}={v}`" for k, v in cred.items())
            lines.append(f"- **{site}**: `{url}` (demo login: {cred_str})")
        else:
            lines.append(f"- **{site}**: `{url}`")
    lines.extend([
        "",
        "## Completion",
        "- Perform any required actions directly against the live web application(s) above.",
        "- If the task asks a question or requests a text/numeric answer, write ONLY your final answer to `/workspace/answer.txt`.",
        "- When finished, reply `DONE`.",
    ])
    return "\n".join(lines)


def build_rows(raw_dir: Path, *, proxy: str | None = None, limit: int | None = None) -> list[dict[str, Any]]:
    loaded: dict[str, Any] = {}
    for rel_path, expected_sha in sorted(CONFIG_FILES.items()):
        raw_bytes = _ensure_config_file(rel_path, expected_sha, raw_dir, proxy=proxy)
        loaded[rel_path] = json.loads(raw_bytes.decode("utf-8"))

    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def _add(split: str, task: dict[str, Any]) -> None:
        if not is_pure_tier0_task(task):
            return
        sites = [str(s) for s in (task.get("sites") or [])]
        if not sites or any(s not in SITE_PORTS for s in sites):
            return
        primary_site = sites[0]
        tid = f"webarena-pro:{split}-{task['task_id']}-{primary_site}"
        if tid in seen_ids:
            return
        seen_ids.add(tid)
        ref: dict[str, Any] = {
            "eval": task["eval"],
            "split": split,
            "upstream_task_id": str(task["task_id"]),
        }
        if tid in ORACLE_COMMANDS:
            ref["oracle_commands"] = ORACLE_COMMANDS[tid]
        rows.append({
            "task_id": tid,
            "payload": {
                "question": _format_prompt(task),
                "sites": sites,
                "split": split,
                "upstream_task_id": str(task["task_id"]),
                "require_login": bool(task.get("require_login", False)),
            },
            "reference": ref,
        })

    for task in loaded["splits/dev.json"].get("tasks") or []:
        _add("dev", task)

    for rel_path in sorted(k for k in loaded if k.endswith(".raw.json")):
        items = loaded[rel_path]
        if isinstance(items, list):
            for task in items:
                _add("test", task)

    rows.sort(key=lambda r: (0 if r["task_id"] in ORACLE_COMMANDS else 1, r["task_id"]))
    if len(rows) != EXPECTED_TOTAL_ROWS:
        raise RuntimeError(f"expected {EXPECTED_TOTAL_ROWS} pure Tier-0 WebArena-Pro tasks, got {len(rows)}")
    if limit is not None and limit > 0:
        rows = rows[:limit]
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch WebArena-Pro Tier-0 deterministic tasks on demand")
    parser.add_argument("--out", required=True, help="Output directory for tasks.jsonl")
    parser.add_argument("--raw-dir", required=True, help="Cache directory for pinned config JSONs")
    parser.add_argument("--benchmark-id", default="webarena-pro-upstream")
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args()

    env = dict(os.environ)
    proxy = env.get("DYNBENCH_DATA_PROXY") or env.get("HTTPS_PROXY") or env.get("https_proxy")
    rows = build_rows(Path(args.raw_dir), proxy=proxy, limit=args.limit)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "tasks.jsonl"
    body = "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows)
    out_file.write_text(body, encoding="utf-8")
    digest = _sha256_bytes(body.encode("utf-8"))
    print(json.dumps({"benchmark_id": args.benchmark_id, "tasks_count": len(rows), "tasks_sha256": digest}))


if __name__ == "__main__":
    main()
