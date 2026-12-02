"""On-demand upstream fetcher for androidworld-upstream (AndroidWorld, Apache-2.0).

Invoked by ``dynbench data pull --select androidworld-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/androidworld-upstream/fetch.py \
      --out <dir> --raw-dir <dir> --benchmark-id androidworld-upstream [--limit N]

Downloads the pinned ``google-research/android_world`` commit tarball (~2.8 MB), verifies its
SHA-256 and all pinned registry/metadata/evaluator source files against ``manifest.json``,
extracts all 116 official tasks from ``TaskRegistry.ANDROID_WORLD_FAMILY`` (91 Android app tasks
in ``android_world/registry.py`` + 25 Information Retrieval tasks in
``android_world/task_evals/information_retrieval/proto/tasks.textproto``) via stdlib AST +
textproto parsing, and materializes:

1. ``<out>/tasks.jsonl`` — 116 deterministic DynBench task records (SHA-256 pinned in
   ``source.json`` and ``configs/benchmarks/entries/androidworld-upstream.json``).
2. ``<raw-dir>/../tasks/<TaskName>.json`` — 116 individual desktop-adapter task files under
   gitignored ``data/benchmarks/androidworld-upstream/tasks/`` for ``DesktopTask`` (`os="android"`).
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

REPO = "google-research/android_world"
REVISION = "55ddaf5edc6f6c25673aed343907d5b9dca66f84"
DEFAULT_SUITE_SEED = 30
DEVICE_TIME_ISO = "2023-10-15T15:34:00Z"  # android_world.env.device_constants.DT
MANIFEST_PATH = Path(__file__).resolve().with_name("manifest.json")
EXPECTED_TOTAL_TASKS = 116
EXPECTED_ANDROID_TASKS = 91
EXPECTED_IR_TASKS = 25


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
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


def _write_text_atomic(target: Path, text: str) -> None:
    _write_bytes_atomic(target, text.encode("utf-8"))


def load_manifest(path: Path = MANIFEST_PATH) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("repo") != REPO or data.get("revision") != REVISION:
        raise RuntimeError(f"manifest repo/revision mismatch: {data.get('repo')}@{data.get('revision')}")
    return data


def official_instance_seed(task_name: str, suite_seed: int = DEFAULT_SUITE_SEED, combination_idx: int = 0) -> int:
    """Exact deterministic instance seed from ``android_world/suite_utils.py:create_suite``."""
    unique_seed_str = f"{suite_seed}_{task_name}_{combination_idx}"
    return int(hashlib.sha256(unique_seed_str.encode("utf-8")).hexdigest(), 16) % (2**32)


def _download_archive(url: str, expected_sha256: str, dest: Path, proxy: str | None) -> Path:
    if dest.is_file() and _sha256_file(dest) == expected_sha256:
        return dest
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, headers={"User-Agent": "DynBench/1.0"})
    last_err: Exception | None = None
    raw: bytes | None = None
    for attempt in range(1, 4):
        try:
            with opener.open(req, timeout=120) as resp:
                raw = resp.read()
            break
        except (urllib.error.URLError, TimeoutError, OSError) as err:
            last_err = err
            if attempt < 3:
                time.sleep(attempt)
    if raw is None:
        raise RuntimeError(f"failed to download {url} after 3 attempts: {last_err}") from last_err
    actual = _sha256_bytes(raw)
    if actual != expected_sha256:
        raise RuntimeError(
            f"SHA-256 mismatch for {url}: expected {expected_sha256}, got {actual}"
        )
    _write_bytes_atomic(dest, raw)
    return dest


def _safe_extract_tarball(archive: Path, dest_dir: Path) -> Path:
    """Extract only safe regular files/dirs from the pinned commit archive and return the repo root."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest_dir.resolve()
    top_dirs: set[str] = set()
    with tarfile.open(archive, "r:gz") as tf:
        for member in tf.getmembers():
            if member.name.startswith("/") or ".." in Path(member.name).parts:
                raise RuntimeError(f"unsafe tar entry path: {member.name!r}")
            if member.issym() or member.islnk():
                continue
            target = (dest_dir / member.name).resolve()
            if not target.is_relative_to(dest_resolved):
                raise RuntimeError(f"tar entry escapes extraction dir: {member.name!r}")
            parts = Path(member.name).parts
            if parts:
                top_dirs.add(parts[0])
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is not None:
                    _write_bytes_atomic(target, src.read())
    if len(top_dirs) != 1:
        raise RuntimeError(f"expected single top-level directory in archive, got {sorted(top_dirs)}")
    return dest_dir / next(iter(top_dirs))


def _verify_pinned_files(repo_root: Path, manifest: dict[str, Any]) -> None:
    pinned: dict[str, str] = manifest.get("pinned_files") or {}
    for rel, expected in sorted(pinned.items()):
        fpath = repo_root / rel
        if not fpath.is_file():
            raise RuntimeError(f"missing expected upstream file: {rel}")
        actual = _sha256_file(fpath)
        if actual != expected:
            raise RuntimeError(f"SHA-256 mismatch for {rel}: expected {expected}, got {actual}")


def _eval_ast_expr(expr: ast.AST, consts: dict[str, Any]) -> Any:
    if isinstance(expr, ast.Constant):
        return expr.value
    if isinstance(expr, ast.Name) and expr.id in consts:
        return consts[expr.id]
    if isinstance(expr, (ast.Tuple, ast.List)):
        return tuple(_eval_ast_expr(e, consts) for e in expr.elts)
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "tuple"
        and len(expr.args) == 1
        and isinstance(expr.args[0], ast.Call)
        and isinstance(expr.args[0].func, ast.Attribute)
        and expr.args[0].func.attr == "keys"
        and isinstance(expr.args[0].func.value, ast.Name)
        and expr.args[0].func.value.id in consts
    ):
        mapping = consts[expr.args[0].func.value.id]
        if isinstance(mapping, dict):
            return tuple(mapping.keys())
    return ast.literal_eval(expr)


def _index_task_eval_classes(repo_root: Path) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[str, dict[str, tuple[str, str | None]]]]:
    aw = repo_root / "android_world"
    classes: dict[tuple[str, str], dict[str, Any]] = {}
    mod_imports: dict[str, dict[str, tuple[str, str | None]]] = {}

    for py in sorted((aw / "task_evals").rglob("*.py")):
        rel_mod = "android_world." + ".".join(py.relative_to(aw).with_suffix("").parts)
        raw_bytes = py.read_bytes()
        try:
            tree = ast.parse(raw_bytes.decode("utf-8"))
        except SyntaxError:
            continue
        imp: dict[str, tuple[str, str | None]] = {}
        consts: dict[str, Any] = {}
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.module:
                for alias in node.names:
                    imp[alias.asname or alias.name] = (node.module, alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    imp[alias.asname or alias.name] = (alias.name, None)
            elif isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        try:
                            consts[tgt.id] = ast.literal_eval(node.value)
                        except Exception:
                            if (
                                isinstance(node.value, ast.Call)
                                and node.value.args
                                and isinstance(node.value.args[0], ast.Dict)
                            ):
                                try:
                                    consts[tgt.id] = ast.literal_eval(node.value.args[0])
                                except Exception:
                                    pass
        mod_imports[rel_mod] = imp
        file_rel = str(py.relative_to(repo_root).as_posix())
        file_sha = _sha256_bytes(raw_bytes)
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            attrs: dict[str, Any] = {}
            methods: set[str] = set()
            for item in node.body:
                if isinstance(item, ast.Assign):
                    for tgt in item.targets:
                        if isinstance(tgt, ast.Name) and tgt.id in ("app_names", "complexity", "template", "start_on_home_screen"):
                            try:
                                attrs[tgt.id] = _eval_ast_expr(item.value, consts)
                            except Exception:
                                attrs[tgt.id] = ast.unparse(item.value)
                elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                    if item.target.id in ("app_names", "complexity", "template", "start_on_home_screen") and item.value is not None:
                        try:
                            attrs[item.target.id] = _eval_ast_expr(item.value, consts)
                        except Exception:
                            attrs[item.target.id] = ast.unparse(item.value)
                elif isinstance(item, ast.FunctionDef):
                    methods.add(item.name)
            classes[(rel_mod, node.name)] = {
                "module": rel_mod,
                "name": node.name,
                "file": file_rel,
                "file_sha256": file_sha,
                "bases_ast": node.bases,
                "attrs": attrs,
                "methods": methods,
            }
    return classes, mod_imports


def _parse_registry_android_tasks(repo_root: Path) -> list[tuple[str, str]]:
    reg_path = repo_root / "android_world" / "registry.py"
    tree = ast.parse(reg_path.read_text(encoding="utf-8"))
    imports: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                imports[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    tasks: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == "_TASKS":
                    for elt in node.value.elts:
                        if not (isinstance(elt, ast.Attribute) and isinstance(elt.value, ast.Name)):
                            raise RuntimeError(f"unexpected _TASKS entry in registry.py: {ast.unparse(elt)}")
                        tasks.append((imports[elt.value.id], elt.attr))
    if len(tasks) != EXPECTED_ANDROID_TASKS:
        raise RuntimeError(f"expected {EXPECTED_ANDROID_TASKS} tasks in TaskRegistry._TASKS, got {len(tasks)}")
    return tasks


def _parse_ir_tasks(repo_root: Path) -> list[dict[str, Any]]:
    tp_path = repo_root / "android_world" / "task_evals" / "information_retrieval" / "proto" / "tasks.textproto"
    tp_bytes = tp_path.read_bytes()
    tp_sha = _sha256_bytes(tp_bytes)
    tp_text = tp_bytes.decode("utf-8")
    blocks = re.split(r"(?m)^tasks\s*\{", tp_text)[1:]
    ir_tasks: list[dict[str, Any]] = []
    for block in blocks:
        m_name = re.search(r'^\s*name:\s*"([^"]+)"', block, re.M)
        m_prompt = re.search(r'^\s*prompt:\s*"((?:[^"\\]|\\.)*)"', block, re.M)
        m_cx = re.search(r"^\s*complexity:\s*([0-9]+(?:\.[0-9]+)?)", block, re.M)
        if not (m_name and m_prompt and m_cx):
            raise RuntimeError("malformed InformationRetrieval task block in tasks.textproto")
        apps: list[str] = []
        if re.search(r"\bcalendar\s*\{", block):
            m_app = re.search(r'app_name:\s*"([^"]+)"', block)
            apps.append(m_app.group(1) if m_app else "simple calendar pro")
        if re.search(r"\btasks_app\s*\{", block):
            apps.append("tasks")
        if re.search(r"\bsports_activity_app\s*\{", block):
            apps.append("open tracks sports tracker")
        if re.search(r"\bnotes_app\s*\{", block):
            apps.append("joplin")
        if not apps:
            raise RuntimeError(f"could not determine app_names for IR task {m_name.group(1)!r}")
        ir_tasks.append(
            {
                "task_name": m_name.group(1),
                "prompt": bytes(m_prompt.group(1), "utf-8").decode("unicode_escape"),
                "complexity": float(m_cx.group(1)),
                "apps": apps,
                "upstream_file": "android_world/task_evals/information_retrieval/proto/tasks.textproto",
                "upstream_file_sha256": tp_sha,
            }
        )
    if len(ir_tasks) != EXPECTED_IR_TASKS:
        raise RuntimeError(f"expected {EXPECTED_IR_TASKS} InformationRetrieval tasks, got {len(ir_tasks)}")
    return ir_tasks


def build_tasks(repo_root: Path, manifest: dict[str, Any], *, limit: int | None = None) -> list[dict[str, Any]]:
    """Build all 116 official AndroidWorld task records in canonical sorted order."""
    _verify_pinned_files(repo_root, manifest)
    aw = repo_root / "android_world"
    meta_rows = json.loads((aw / "task_metadata.json").read_text(encoding="utf-8"))
    meta_by_name = {m["task_name"]: m for m in meta_rows}
    if len(meta_by_name) != EXPECTED_TOTAL_TASKS:
        raise RuntimeError(f"expected {EXPECTED_TOTAL_TASKS} entries in task_metadata.json, got {len(meta_by_name)}")

    classes, mod_imports = _index_task_eval_classes(repo_root)

    def resolve_base(mod: str, base_node: ast.AST) -> tuple[str, str] | None:
        imp = mod_imports.get(mod, {})
        if isinstance(base_node, ast.Name):
            if (mod, base_node.id) in classes:
                return (mod, base_node.id)
            if base_node.id in imp:
                tmod, tattr = imp[base_node.id]
                if tattr and (tmod, tattr) in classes:
                    return (tmod, tattr)
        elif isinstance(base_node, ast.Attribute) and isinstance(base_node.value, ast.Name):
            alias = base_node.value.id
            if alias in imp:
                tmod, tattr = imp[alias]
                full_mod = f"{tmod}.{tattr}" if tattr else tmod
                if (full_mod, base_node.attr) in classes:
                    return (full_mod, base_node.attr)
        return None

    def get_mro(key: tuple[str, str], seen: set[tuple[str, str]] | None = None) -> list[dict[str, Any]]:
        seen = set() if seen is None else seen
        if key in seen or key not in classes:
            return []
        seen.add(key)
        chain = [classes[key]]
        for b in classes[key]["bases_ast"]:
            bk = resolve_base(key[0], b)
            if bk:
                chain.extend(get_mro(bk, seen))
        return chain

    def resolve_attr(key: tuple[str, str], attr: str, default: Any = None) -> Any:
        for cls_info in get_mro(key):
            if attr in cls_info["attrs"]:
                return cls_info["attrs"][attr]
        return default

    def resolve_method(key: tuple[str, str], name: str) -> str | None:
        for cls_info in get_mro(key):
            if name in cls_info["methods"]:
                return f"{cls_info['module']}.{cls_info['name']}.{name}"
        return None

    suite_seed = int(manifest.get("default_suite_seed", DEFAULT_SUITE_SEED))
    records: list[dict[str, Any]] = []

    for mod, cls_name in _parse_registry_android_tasks(repo_root):
        key = (mod, cls_name)
        if key not in classes:
            raise RuntimeError(f"registered class not found in AST: {mod}.{cls_name}")
        cls_info = classes[key]
        m = meta_by_name.get(cls_name)
        if not m:
            raise RuntimeError(f"registered task {cls_name!r} missing from task_metadata.json")
        raw_apps = resolve_attr(key, "app_names", ())
        if not isinstance(raw_apps, (list, tuple)) or not all(isinstance(a, str) for a in raw_apps):
            raise RuntimeError(f"failed to resolve app_names for {cls_name}: {raw_apps!r}")
        apps = [a for a in raw_apps if a]
        complexity = resolve_attr(key, "complexity")
        if not isinstance(complexity, (int, float)):
            raise RuntimeError(f"failed to resolve complexity for {cls_name}: {complexity!r}")
        start_on_home = bool(resolve_attr(key, "start_on_home_screen", True))
        is_successful_ref = resolve_method(key, "is_successful") or "android_world.task_evals.task_eval.TaskEval.is_successful"
        init_ref = resolve_method(key, "initialize_task") or "android_world.task_evals.task_eval.TaskEval.initialize_task"
        teardown_ref = resolve_method(key, "tear_down") or "android_world.task_evals.task_eval.TaskEval.tear_down"
        tags = [t for t in (m.get("tags") or []) if isinstance(t, str) and t.strip()]
        goal_template = str(m.get("task_template") or "").strip()
        if not goal_template:
            raise RuntimeError(f"empty task_template for {cls_name}")
        records.append(
            {
                "task_id": f"androidworld:{cls_name}",
                "payload": {
                    "task_name": cls_name,
                    "family": "android",
                    "instruction": goal_template,
                    "apps": apps,
                    "complexity": float(complexity),
                    "difficulty": str(m.get("difficulty") or ""),
                    "optimal_steps": int(m["optimal_steps"]) if str(m.get("optimal_steps", "")).isdigit() else None,
                    "tags": tags,
                    "suite_seed": suite_seed,
                    "seed": official_instance_seed(cls_name, suite_seed=suite_seed, combination_idx=0),
                    "device_time": DEVICE_TIME_ISO,
                    "start_on_home_screen": start_on_home,
                },
                "reference": {
                    "evaluator_class": f"{mod}.{cls_name}",
                    "is_successful": is_successful_ref,
                    "initialize_task": init_ref,
                    "tear_down": teardown_ref,
                    "is_information_retrieval": False,
                    "upstream_file": cls_info["file"],
                    "upstream_file_sha256": cls_info["file_sha256"],
                    "upstream_commit": REVISION,
                },
            }
        )

    for ir in _parse_ir_tasks(repo_root):
        name = ir["task_name"]
        m = meta_by_name.get(name)
        if not m:
            raise RuntimeError(f"IR task {name!r} missing from task_metadata.json")
        tags = [t for t in (m.get("tags") or []) if isinstance(t, str) and t.strip()]
        goal_template = str(m.get("task_template") or ir["prompt"]).strip()
        records.append(
            {
                "task_id": f"androidworld:{name}",
                "payload": {
                    "task_name": name,
                    "family": "information_retrieval",
                    "instruction": goal_template,
                    "apps": ir["apps"],
                    "complexity": float(ir["complexity"]),
                    "difficulty": str(m.get("difficulty") or ""),
                    "optimal_steps": int(m["optimal_steps"]) if str(m.get("optimal_steps", "")).isdigit() else None,
                    "tags": tags,
                    "suite_seed": suite_seed,
                    "seed": official_instance_seed(name, suite_seed=suite_seed, combination_idx=0),
                    "device_time": DEVICE_TIME_ISO,
                    "start_on_home_screen": True,
                },
                "reference": {
                    "evaluator_class": f"android_world.task_evals.information_retrieval.information_retrieval_registry.{name}",
                    "is_successful": "android_world.task_evals.information_retrieval.information_retrieval.InformationRetrieval.is_successful",
                    "initialize_task": "android_world.task_evals.information_retrieval.information_retrieval.InformationRetrieval.initialize_task",
                    "tear_down": "android_world.task_evals.information_retrieval.information_retrieval.InformationRetrieval.tear_down",
                    "is_information_retrieval": True,
                    "upstream_file": ir["upstream_file"],
                    "upstream_file_sha256": ir["upstream_file_sha256"],
                    "upstream_commit": REVISION,
                },
            }
        )

    records.sort(key=lambda r: r["payload"]["task_name"])
    actual_names = [r["payload"]["task_name"] for r in records]
    expected_names = list(manifest.get("task_names") or [])
    if actual_names != expected_names:
        raise RuntimeError(
            f"task list mismatch vs manifest.json: got {len(actual_names)} tasks "
            f"(missing={sorted(set(expected_names) - set(actual_names))[:5]}, "
            f"extra={sorted(set(actual_names) - set(expected_names))[:5]})"
        )
    if limit is not None and limit > 0:
        return records[:limit]
    return records


def _desktop_task_json(record: dict[str, Any]) -> dict[str, Any]:
    """Build one desktop-adapter task JSON (compatible with ``DesktopTask`` / ``eval_bridge.py``)."""
    payload = record["payload"]
    ref = record["reference"]
    task_name = payload["task_name"]
    return {
        "id": record["task_id"],
        "instruction": payload["instruction"],
        "source": f"google-research/android_world@{REVISION} ({payload['family']}::{task_name})",
        "android_world": {
            "task_name": task_name,
            "family": payload["family"],
            "apps": payload["apps"],
            "complexity": payload["complexity"],
            "difficulty": payload["difficulty"],
            "optimal_steps": payload["optimal_steps"],
            "tags": payload["tags"],
            "suite_seed": payload["suite_seed"],
            "seed": payload["seed"],
            "device_time": payload["device_time"],
            "start_on_home_screen": payload["start_on_home_screen"],
            "evaluator": ref,
        },
        # Verifier hooks for live KVM AVD runs (executed strictly on the verifier channel, never exposed to models).
        "setup": [
            "am start -a android.intent.action.MAIN -c android.intent.category.HOME >/dev/null 2>&1 || true",
        ],
        "check": {
            "command": f"echo androidworld-official-eval-bridge-required:{task_name}",
            "expect_stdout": f"androidworld-passed:{task_name}",
            "official_bridge": "benchmarks/androidworld-upstream/eval_bridge.py",
            "evaluator_class": ref["evaluator_class"],
            "is_successful": ref["is_successful"],
        },
    }


def render_jsonl(rows: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in rows)


def materialize(
    raw_dir: Path,
    out_dir: Path,
    *,
    proxy: str | None = None,
    limit: int | None = None,
    manifest_path: Path = MANIFEST_PATH,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    manifest = load_manifest(manifest_path)
    if repo_root is None:
        raw_dir.mkdir(parents=True, exist_ok=True)
        archive_path = raw_dir / f"android_world-{REVISION[:12]}.tar.gz"
        _download_archive(manifest["archive_url"], manifest["archive_sha256"], archive_path, proxy)
        with tempfile.TemporaryDirectory(prefix="aw-extract-") as tmp_dir:
            extracted_repo = _safe_extract_tarball(archive_path, Path(tmp_dir))
            rows = build_tasks(extracted_repo, manifest, limit=limit)
    else:
        rows = build_tasks(repo_root, manifest, limit=limit)
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_text_atomic(target, text)

    # Also materialize individual desktop-adapter task JSONs next to raw_dir (data/benchmarks/<id>/tasks/)
    # so DesktopTask.load() finds all 116 tasks under task_root without committing raw payloads to git.
    desktop_tasks_dir = raw_dir.parent / "tasks"
    desktop_tasks_dir.mkdir(parents=True, exist_ok=True)
    for row in rows:
        tname = row["payload"]["task_name"]
        _write_text_atomic(
            desktop_tasks_dir / f"{tname}.json",
            json.dumps(_desktop_task_json(row), indent=2, ensure_ascii=False) + "\n",
        )

    return {
        "rows": len(rows),
        "android_tasks": sum(1 for r in rows if r["payload"]["family"] == "android"),
        "information_retrieval_tasks": sum(1 for r in rows if r["payload"]["family"] == "information_retrieval"),
        "tasks_path": str(target),
        "desktop_tasks_dir": str(desktop_tasks_dir),
        "tasks_sha256": _sha256_bytes(text.encode("utf-8")),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize all 116 official AndroidWorld tasks.")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="androidworld-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    env = {**os.environ}
    proxy = args.proxy or env.get("DYNBENCH_DATA_PROXY") or env.get("HTTPS_PROXY") or env.get("https_proxy")
    summary = materialize(args.raw_dir, args.out, proxy=proxy, limit=args.limit)
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
