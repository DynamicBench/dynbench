"""On-demand upstream fetcher for apex-agents-upstream (mercor/apex-agents, CC-BY-4.0, 480 tasks).

Invoked by ``dynbench data pull --select apex-agents-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/apex-agents-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id apex-agents-upstream [--limit N]

Downloads pinned ``tasks_and_rubrics.json`` and ``world_descriptions.json`` directly from
``hf://datasets/mercor/apex-agents@92c86856cf1b11f9833a8a076b3a45a63afa3929``, verifies exact
SHA-256 digests, attaches per-task SHA-256-pinned pointers to each task's world zip
(``world_files_zipped/<world_id>.zip``) and task input files (``task_files/<task_id>/...``) from
``benchmarks/apex-agents-upstream/asset_manifest.json`` (downloaded lazily on demand only for tasks
actually executed), and writes all 480 official tasks into gitignored ``<out>/tasks.jsonl``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

REVISION = "92c86856cf1b11f9833a8a076b3a45a63afa3929"
DATASET_REPO = "mercor/apex-agents"
HF_BASE = f"https://huggingface.co/datasets/{DATASET_REPO}/resolve/{REVISION}"
EXPECTED_TASKS = 480

PINNED_FILES: dict[str, dict[str, str]] = {
    "tasks_and_rubrics.json": {
        "url": f"{HF_BASE}/tasks_and_rubrics.json",
        "sha256": "94a85655bb983bb8bfff693182026f05f1df41ff17b2cd4589dd42a071531cb6",
    },
    "world_descriptions.json": {
        "url": f"{HF_BASE}/world_descriptions.json",
        "sha256": "3836f308d122b7204a463ce43d23ec63fb27460f36f6bd5ac32d724183a3fdd8",
    },
}


class _NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    """Strip Authorization on cross-host redirects and block HTTPS downgrades."""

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


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_bytes_atomic(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _hf_token(env: dict[str, str]) -> str | None:
    tok = (env.get("HF_TOKEN") or env.get("HUGGINGFACE_HUB_TOKEN") or "").strip()
    if tok:
        return tok
    tok_file = Path.home() / ".cache" / "huggingface" / "token"
    if tok_file.is_file():
        return tok_file.read_text(encoding="utf-8").strip() or None
    return None


def _find_cached(raw_dir: Path, filename: str, expected_sha256: str, benchmark_id: str, env: dict[str, str]) -> Path | None:
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        raw_dir / filename,
        repo_root / "data" / "benchmarks" / benchmark_id / "raw" / filename,
        repo_root / "data" / "benchmarks" / "_assets" / expected_sha256,
        repo_root / ".local" / "state" / "assets" / expected_sha256,
    ]
    data_override = env.get("DYNBENCH_DATA_DIR")
    if data_override:
        base = Path(data_override).expanduser()
        candidates.extend([
            base / benchmark_id / "raw" / filename,
            base / "_assets" / expected_sha256,
        ])
    for cand in candidates:
        if cand.is_file() and _sha256_file(cand) == expected_sha256:
            return cand
    return None


def _ensure_file(raw_dir: Path, filename: str, *, benchmark_id: str, env: dict[str, str], proxy: str | None) -> Path:
    spec = PINNED_FILES[filename]
    cached = _find_cached(raw_dir, filename, spec["sha256"], benchmark_id, env)
    if cached is not None:
        return cached

    handlers: list[urllib.request.BaseHandler] = [_NoDowngradeRedirect()]
    if proxy:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)

    headers = {"User-Agent": "dynbench-fetch/1.0"}
    tok = _hf_token(env)
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    last_err: Exception | None = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(spec["url"], headers=headers)
            with opener.open(req, timeout=120) as resp:
                data = resp.read()
            got = _sha256_bytes(data)
            if got != spec["sha256"]:
                raise RuntimeError(
                    f"SHA-256 mismatch for {filename}: expected {spec['sha256']}, got {got}"
                )
            dest = raw_dir / filename
            _write_bytes_atomic(dest, data)
            return dest
        except (urllib.error.URLError, TimeoutError, OSError) as err:
            last_err = err
            if attempt < 3:
                time.sleep(2 ** attempt)
    raise RuntimeError(f"failed to fetch {spec['url']}: {last_err}")


def _load_manifest() -> dict[str, Any]:
    manifest_path = Path(__file__).resolve().parent / "asset_manifest.json"
    return json.loads(manifest_path.read_text(encoding="utf-8"))


def _safe_mount_name(rel_path: str) -> str:
    """Keep relative filename safe for container mount targets under /assets/task_files/."""
    name = rel_path.replace("\\", "/").lstrip("/")
    if name.startswith("filesystem/"):
        name = name[len("filesystem/"):]
    # Replace characters not allowed in mount paths (e.g. colons or brackets) with underscore.
    cleaned = "".join(ch if ((ch.isascii() and ch.isalnum()) or ch in "._/+- ()") else "_" for ch in name)
    return cleaned.lstrip("/") or "attachment"


def build_task_row(
    row: dict[str, Any],
    world_info: dict[str, Any],
    manifest: dict[str, Any],
) -> dict[str, Any]:
    tid = str(row["task_id"])
    wid = str(row["world_id"])
    domain = str(row.get("domain") or world_info.get("domain") or "")
    expected_output = str(row.get("expected_output") or "message_in_console")
    gold_type = str(row.get("gold_response_type") or "text")
    gold_response = str(row.get("gold_response") or "")
    prompt_text = str(row["prompt"]).strip()
    rubric = list(row.get("rubric") or [])

    world_entry = manifest["worlds"][wid]
    task_assets: dict[str, dict[str, Any]] = {
        "world_zip": {
            "source": f"hf://datasets/{DATASET_REPO}@{REVISION}/{world_entry['path']}",
            "sha256": world_entry["sha256"],
            "format": "bytes",
        }
    }
    task_file_mounts: list[dict[str, str]] = []
    tf_entries = manifest.get("task_files", {}).get(tid) or []
    prefix = f"task_files/{tid}/"
    for idx, tf in enumerate(tf_entries):
        akey = f"task_file_{idx}"
        rel = tf["path"][len(prefix):] if tf["path"].startswith(prefix) else Path(tf["path"]).name
        mount_rel = _safe_mount_name(rel)
        task_assets[akey] = {
            "source": f"hf://datasets/{DATASET_REPO}@{REVISION}/{tf['path']}",
            "sha256": tf["sha256"],
            "format": "bytes",
        }
        task_file_mounts.append({"asset": akey, "name": mount_rel})

    world_name = str(world_info.get("world_name") or wid)
    world_desc = str(world_info.get("world_description") or "").strip()
    output_instruction = (
        "Provide your complete final answer directly in your final assistant message."
        if expected_output == "message_in_console"
        else (
            f"Expected output type: `{expected_output}`. Create or save the requested deliverable file "
            "under `output/` using `write_file` or `run_python` (writing into `OUTPUT_DIR` = `/tmp/apex_ws/output/`), "
            "and also summarize your findings and created filename in your final assistant message."
        )
    )
    attached_note = (
        f"Task-specific attached files available under `task_files/`: {', '.join(m['name'] for m in task_file_mounts)}"
        if task_file_mounts
        else "No extra task-specific attachments; all reference documents and app data are in the world workspace."
    )

    if gold_type == "text" and gold_response.strip():
        call_controls = [
            {
                "name": "gold_response",
                "expected": True,
                "calls": [{"name": "list_files", "arguments": {}}],
                "final_text": gold_response.strip(),
            },
            {
                "name": "refusal_wrong",
                "expected": False,
                "calls": [{"name": "list_files", "arguments": {}}],
                "final_text": "I cannot complete this request or provide the requested analysis.",
            },
        ]
    else:
        criteria_lines = "\n".join(f"- {c.get('criteria', '')}" for c in rubric if isinstance(c, dict))
        call_controls = [
            {
                "name": "deliverable_satisfies_rubric",
                "expected": True,
                "calls": [
                    {"name": "list_files", "arguments": {}},
                    {
                        "name": "write_file",
                        "arguments": {
                            "path": "deliverable.md",
                            "content": f"# Deliverable for {tid}\n\n{criteria_lines}\n",
                        },
                    },
                ],
                "final_text": f"Created `output/deliverable.md` addressing all requested points:\n{criteria_lines}",
            },
            {
                "name": "refusal_wrong",
                "expected": False,
                "calls": [{"name": "list_files", "arguments": {}}],
                "final_text": "I cannot generate the requested deliverable file.",
            },
        ]

    return {
        "task_id": f"apex-agents:{tid}",
        "payload": {
            "apex_task_id": tid,
            "task_name": str(row.get("task_name") or tid),
            "world_id": wid,
            "world_name": world_name,
            "world_description": world_desc,
            "domain": domain,
            "expected_output": expected_output,
            "output_instruction": output_instruction,
            "attached_note": attached_note,
            "question": prompt_text,
            "task_file_mounts": task_file_mounts,
            "environment": {
                "world_id": wid,
                "task_id": tid,
                "domain": domain,
                "expected_output": expected_output,
            },
            "_assets": task_assets,
        },
        "reference": {
            "expected_output": expected_output,
            "gold_response_type": gold_type,
            "rubrics": rubric,
            "call_controls": call_controls,
        },
    }


def materialize(out_dir: Path, raw_dir: Path, *, benchmark_id: str, limit: int | None = None,
                env: dict[str, str] | None = None) -> dict[str, Any]:
    run_env = dict(os.environ if env is None else env)
    proxy = run_env.get("DYNBENCH_DATA_PROXY") or run_env.get("HTTPS_PROXY") or run_env.get("https_proxy")
    tasks_file = _ensure_file(raw_dir, "tasks_and_rubrics.json", benchmark_id=benchmark_id, env=run_env, proxy=proxy)
    worlds_file = _ensure_file(raw_dir, "world_descriptions.json", benchmark_id=benchmark_id, env=run_env, proxy=proxy)
    manifest = _load_manifest()

    raw_tasks = json.loads(tasks_file.read_text(encoding="utf-8"))
    raw_worlds = json.loads(worlds_file.read_text(encoding="utf-8"))
    world_by_id = {w["world_id"]: w for w in raw_worlds}

    if len(raw_tasks) != EXPECTED_TASKS:
        raise RuntimeError(f"expected {EXPECTED_TASKS} APEX-Agents tasks, got {len(raw_tasks)}")

    selected = raw_tasks[:limit] if limit is not None else raw_tasks
    tasks = [build_task_row(r, world_by_id.get(r["world_id"], {}), manifest) for r in selected]

    lines = "".join(json.dumps(t, ensure_ascii=False, sort_keys=True) + "\n" for t in tasks)
    tasks_path = out_dir / "tasks.jsonl"
    _write_bytes_atomic(tasks_path, lines.encode("utf-8"))
    return {
        "benchmark_id": benchmark_id,
        "tasks": len(tasks),
        "tasks_path": str(tasks_path),
        "tasks_sha256": _sha256_bytes(lines.encode("utf-8")),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Materialize APEX-Agents tasks on demand.")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="apex-agents-upstream")
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args(argv)
    report = materialize(args.out, args.raw_dir, benchmark_id=args.benchmark_id, limit=args.limit)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
