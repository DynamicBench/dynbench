"""Local task, media, journal, SOTA-state, errata, and trace loaders for ``dynbench console``."""
from __future__ import annotations

import mimetypes
import sys
from pathlib import Path
from urllib.parse import quote

from ..benchmarks import board, feeds, ledgers
from ._console_common import (
    ALLOWED_MEDIA_EXTS,
    AUDIO_EXTS,
    BROWSER_BUCKETS,
    IMAGE_EXTS,
    MAX_MEDIA_BYTES,
    SAFE_NAME,
    VIDEO_EXTS,
    _clip,
    _extract_question_text,
    _extract_subtask,
    _index_journal_by_benchmark,
    _load_jsonl_rows,
    _read_json,
    _redact_obj,
)

_MODALITIES = ("text", "image", "audio", "video")
_MEDIA_MODALITIES = ("image", "audio", "video")
_GRADING_KEYS = (
    "grader_status", "grader_detail", "detail", "reason", "score",
    "judge_status", "judge_latency_s", "rubric_satisfied", "rubric_verdicts",
    "speedup", "correctness",
)
_MEDIA_DICT_KEYS = frozenset({
    "path", "file", "filename", "image", "images", "audio", "video", "screenshot", "local_path",
})
_MEDIA_TOP_KEYS = ("image", "images", "screenshot", "screenshots", "audio", "audios", "video", "videos", "media", "_assets")


def _verdict_meta(jr: dict) -> tuple[str, bool | None, str, float | None]:
    model = feeds._public_model_label(jr.get("model_config_id") or jr.get("requested_model") or jr.get("model")) or "?"
    passed = jr.get("passed")
    st = str(jr.get("status") or ("passed" if passed is True else ("failed" if passed is False else "unscored")))
    lat = jr.get("latency_s")
    return model, (passed if isinstance(passed, bool) else None), st, (round(float(lat), 3) if isinstance(lat, (int, float)) else None)


class _ConsoleDataMixin:
    """Read-only localhost Q&A browser, media confinement, and local trace/journal/state loaders."""

    def _resolve_benchmark_scope(self, bid: str) -> tuple[str, list[str], dict[str, dict], dict | None]:
        """Resolve a family id or catalog entry id to ``(bid, entry_ids, raw_by_id, detail_or_none)``."""
        if not SAFE_NAME.match(bid):
            raise LookupError("bad benchmark id")
        bench = self.benchmarks("zh")
        raw_entries = bench.get("entries") or []
        raw_by_id = {str(e["benchmark_id"]): e for e in raw_entries if isinstance(e, dict) and e.get("benchmark_id")}
        detail = self._benchmark_details().get(bid)
        if detail is not None:
            eids = [str(cid) for cid in (detail.get("entry_ids") or []) if cid]
            return bid, eids, raw_by_id, detail
        if bid in raw_by_id:
            return bid, [bid], raw_by_id, None
        raise LookupError(f"no benchmark {bid}")

    def _local_tasks_file(self, bid: str, cid: str, raw_entry: dict | None) -> Path | None:
        candidates: list[Path] = [
            self.root / "data" / "benchmarks" / cid / "tasks.jsonl",
            self.root / "data" / "benchmarks" / bid / "tasks.jsonl",
        ]
        if isinstance(raw_entry, dict):
            resolved = board._resolve_tasks_file(self.root, raw_entry)
            if resolved is not None:
                candidates.append(resolved)
        candidates.append(self.root / "benchmarks" / cid / "tasks.jsonl")
        return next((path for path in candidates if path.is_file()), None)

    def _local_journal_files(self) -> list[tuple[str, Path]]:
        out: list[tuple[str, Path]] = []
        service = self.state / "service-runs"
        if service.is_dir():
            for folder in sorted(p for p in service.iterdir() if p.is_dir()):
                jpath = folder / "journal.jsonl"
                if jpath.is_file():
                    out.append((folder.name, jpath))
        journals = self.state / "journals"
        if journals.is_dir():
            out.extend((path.stem, path) for path in sorted(journals.glob("*.jsonl")))
        if self.state.is_dir():
            out.extend((path.stem, path) for path in sorted(self.state.glob("*.jsonl")) if path.name != "events.jsonl")
        return out

    def _local_sota_states(self, entry_ids: list[str]) -> dict[tuple[str, str], dict]:
        """Merge local ``<state>/sota-state/tasks/*.jsonl`` and public ``results/sota/tasks/*.jsonl``."""
        states: dict[tuple[str, str], dict] = {}
        pub = self.public_sota()
        for cid in entry_ids:
            for row in (pub.get("tasks") or {}).get(cid) or []:
                tid = str(row.get("task_id") or "")
                if tid:
                    states[(cid, tid)] = dict(row)
        local_dir = self.state / "sota-state" / "tasks"
        if local_dir.is_dir():
            for cid in entry_ids:
                shard = local_dir / f"{cid}.jsonl"
                if not shard.is_file():
                    continue
                for row in self._by_file(shard, _load_jsonl_rows):
                    tid = str(row.get("task_id") or "")
                    if tid:
                        states[(cid, tid)] = dict(row)
        return states

    def _errata_by_task(self, entry_ids: list[str]) -> dict[str, list[dict]]:
        id_set = set(entry_ids)
        by_tid: dict[str, list[dict]] = {}
        for rec in self.ledgers().get("errata") or []:
            if not (id_set & set(rec.get("benchmark_ids") or [])):
                continue
            cat = str(rec.get("defect_category") or "")
            kind = ledgers.errata_kind(cat)
            for ref in rec.get("task_refs") or []:
                tid = str(ref.get("task_id") or "")
                if tid:
                    by_tid.setdefault(tid, []).append({
                        "id": str(rec.get("id") or ""),
                        "category": cat,
                        "defect_category": cat,
                        "kind": kind,
                        "disposition": str(ref.get("disposition") or "excluded"),
                        "root_cause": str(rec.get("root_cause") or ""),
                        "resolution": str(rec.get("resolution") or ""),
                    })
        return by_tid

    def _collect_journal_rows_for(self, entry_ids: list[str]) -> dict[tuple[str, str], list[dict]]:
        id_set = set(entry_ids)
        grouped: dict[tuple[str, str], list[dict]] = {}
        for run_id, jpath in self._local_journal_files():
            by_bench = self._by_file(jpath, _index_journal_by_benchmark)
            for cid in id_set:
                for row in by_bench.get(cid) or []:
                    tid = str(row.get("task_id") or "")
                    if tid:
                        grouped.setdefault((cid, tid), []).append({"_run_id": run_id, **row})
        return grouped

    def _media_root_for(self, cid: str) -> Path:
        return (self.root / "data" / "benchmarks" / cid).resolve()

    def _media_roots_for(self, cids: list[str]) -> list[tuple[Path, Path]]:
        """Ordered ``(candidate_dir, confinement_root)`` pairs for read-only local media lookup."""
        data_root = (self.root / "data" / "benchmarks").resolve()
        bench_root = (self.root / "benchmarks").resolve()
        assets_root = (self.state / "cache" / "assets").resolve()
        roots: list[tuple[Path, Path]] = []
        seen: set[Path] = set()
        for cid in cids:
            if not SAFE_NAME.match(cid):
                continue
            for bdir, confine in (
                ((self.root / "data" / "benchmarks" / cid).resolve(), data_root),
                ((self.root / "benchmarks" / cid).resolve(), bench_root),
                ((self.state / "cache" / "assets" / cid).resolve(), assets_root),
            ):
                if bdir.is_relative_to(confine) and bdir not in seen:
                    seen.add(bdir)
                    roots.append((bdir, confine))
        if assets_root not in seen:
            roots.append((assets_root, assets_root))
        return roots

    def _extract_media_items(self, bid: str, cid: str, payload: dict, *, multi_entry: bool = False) -> list[dict]:
        """Find local media paths referenced in a task payload, confined to benchmark/asset roots."""
        found_raw: list[tuple[str, str]] = []
        seen_paths: set[str] = set()
        prefixes = (f"data/benchmarks/{cid}/", f"data/benchmarks/{bid}/", f"benchmarks/{cid}/", f"benchmarks/{bid}/")

        def _consider(val: object, hint_kind: str = "") -> None:
            if isinstance(val, str):
                text = val.strip()
                if not text or "://" in text or text.startswith("data:"):
                    return
                if "\x00" in text or "\\" in text or text.startswith("/") or Path(text).is_absolute() or ".." in Path(text).parts:
                    return
                ext = Path(text).suffix.lower()
                if ext not in ALLOWED_MEDIA_EXTS:
                    return
                rel = text
                while rel.startswith("./"):
                    rel = rel[2:]
                for prefix in prefixes:
                    if rel.startswith(prefix):
                        rel = rel[len(prefix):]
                        break
                while rel.startswith("./"):
                    rel = rel[2:]
                if not rel or rel in seen_paths or rel.startswith("/") or "\\" in rel or ".." in Path(rel).parts:
                    return
                seen_paths.add(rel)
                kind = ("image" if ext in IMAGE_EXTS else "audio" if ext in AUDIO_EXTS
                        else "video" if ext in VIDEO_EXTS else (hint_kind or "file"))
                found_raw.append((kind, rel))
            elif isinstance(val, list):
                for item in val[:32]:
                    _consider(item, hint_kind)
            elif isinstance(val, dict):
                for dk, dv in val.items():
                    if str(dk) in _MEDIA_DICT_KEYS:
                        _consider(dv, hint_kind or str(dk))
                    elif isinstance(dv, (dict, list)):
                        _consider(dv, hint_kind)

        for key in _MEDIA_TOP_KEYS:
            if key in payload:
                _consider(payload.get(key), key.rstrip("s"))

        items: list[dict] = []
        base_dirs = self._media_roots_for([cid] if bid == cid else [cid, bid])
        emit_cid = cid != bid or multi_entry
        for kind, rel in found_raw[:24]:
            exists = False
            for base_dir, confine in base_dirs:
                try:
                    cand = (base_dir / rel).resolve()
                    if cand.is_relative_to(base_dir) and cand.is_relative_to(confine) and cand.is_file():
                        exists = True
                        break
                except OSError:
                    continue
            url = f"/api/benchmarks/{quote(bid, safe='')}/media?path={quote(rel, safe='')}"
            if emit_cid:
                url += f"&catalog_id={quote(cid, safe='')}"
            entry_item: dict[str, object] = {"kind": kind, "path": rel, "url": url, "exists": exists}
            if emit_cid:
                entry_item["catalog_id"] = cid
            items.append(entry_item)
        return items

    def _classify_browser_task(
        self,
        *,
        sota_rec: dict | None,
        errata_refs: list[dict],
        journal_rows: list[dict],
        bench_blocked: bool,
    ) -> tuple[str, str]:
        sota_status = str((sota_rec or {}).get("status") or "")
        if sota_status == "disputed":
            return "defect", "disputed"
        non_env_errata = [e for e in errata_refs if e.get("kind") != "environment"]
        if non_env_errata:
            return "defect", str(non_env_errata[0].get("disposition") or "excluded")
        if sota_status in ("active", "candidate"):
            return "capability", sota_status
        if sota_status == "graduated":
            return "solved", "graduated"
        if any(r.get("passed") is True for r in journal_rows):
            return "solved", "passed"
        if any(e.get("kind") == "environment" for e in errata_refs):
            return "blocked", "environment_blocked"
        if journal_rows and all(r.get("passed") is None for r in journal_rows):
            return "blocked", "unscored"
        if any(r.get("passed") is False for r in journal_rows):
            return "failed", "failed"
        if bench_blocked:
            return "blocked", "benchmark_blocked"
        return "untested", "untested"

    def _build_browser_records(self, bid: str) -> tuple[list[str], bool, list[dict]]:
        """Assemble merged task records from local tasks.jsonl, journals, sota-state, and errata (cached)."""
        def build() -> tuple[list[str], bool, list[dict]]:
            resolved_bid, entry_ids, raw_by_id, detail = self._resolve_benchmark_scope(bid)
            bench_blocked = bool(detail and detail.get("rung") == "blocked")
            sota_states = self._local_sota_states(entry_ids)
            errata_by_tid = self._errata_by_task(entry_ids)
            journal_by_key = self._collect_journal_rows_for(entry_ids)
            multi_entry = len(entry_ids) > 1

            records: list[dict] = []
            seen_keys: set[tuple[str, str]] = set()
            any_materialized = False

            def _append_record(cid: str, tid: str, raw_ent: dict | None, raw_row: dict | None) -> None:
                req_mods = [m for m in ((raw_ent or {}).get("requires") or {}).get("model") or [] if m in _MODALITIES]
                media: list[dict] = []
                if raw_row is not None:
                    payload = raw_row.get("payload") if isinstance(raw_row.get("payload"), dict) else raw_row
                    media = self._extract_media_items(resolved_bid, cid, payload, multi_entry=multi_entry)
                    mods = list(req_mods)
                    for m in media:
                        if m["kind"] in _MEDIA_MODALITIES and m["kind"] not in mods:
                            mods.append(m["kind"])
                    mods = mods or ["text"]
                    q_text = _extract_question_text(raw_row)
                    subtask = _extract_subtask(raw_row)
                    has_ref = raw_row.get("reference") is not None or any(
                        k in raw_row for k in ("reference_answer", "expected", "rubric", "test", "tests")
                    )
                else:
                    mods = req_mods or ["text"]
                    q_text, subtask, has_ref = "", None, False

                key = (cid, tid)
                jrows = journal_by_key.get(key) or []
                sota_rec = sota_states.get(key)
                erefs = errata_by_tid.get(tid) or []
                bucket, status = self._classify_browser_task(
                    sota_rec=sota_rec, errata_refs=erefs, journal_rows=jrows, bench_blocked=bench_blocked,
                )
                records.append({
                    "catalog_id": cid,
                    "task_id": tid,
                    "bucket": bucket,
                    "status": status,
                    "is_sota_candidate": str((sota_rec or {}).get("status") or "") in ("active", "candidate"),
                    "subtask": subtask,
                    "question": q_text,
                    "question_preview": _clip(" ".join(q_text.split()), 240) if q_text else "",
                    "modalities": mods,
                    "has_reference": has_ref,
                    "has_media": bool(media) or any(m in _MEDIA_MODALITIES for m in mods),
                    "media": media,
                    "raw_row": raw_row,
                    "sota_rec": sota_rec,
                    "errata_refs": erefs,
                    "journal_rows": jrows,
                    "materialized": raw_row is not None,
                })

            for cid in entry_ids:
                raw_ent = raw_by_id.get(cid)
                tpath = self._local_tasks_file(resolved_bid, cid, raw_ent)
                if tpath is None:
                    continue
                any_materialized = True
                for raw_row in self._by_file(tpath, _load_jsonl_rows):
                    raw_tid = raw_row.get("task_id") if raw_row.get("task_id") is not None else raw_row.get("id")
                    if raw_tid is None:
                        continue
                    tid = str(raw_tid)
                    key = (cid, tid)
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    _append_record(cid, tid, raw_ent, raw_row)

            # Include tasks known from local journals or sota-state even when tasks.jsonl is not materialized locally
            for cid, tid in sorted((set(journal_by_key) | set(sota_states)) - seen_keys):
                _append_record(cid, tid, raw_by_id.get(cid), None)

            return entry_ids, any_materialized, records

        return self._cached(f"browser_records:{bid}", build)

    def _read_trace_fallback(self, trace_file: object) -> tuple[str | None, str | None]:
        """Confined read-only fallback for assistant/judge text from a local trace envelope."""
        if not isinstance(trace_file, str) or not trace_file.strip() or "\x00" in trace_file:
            return None, None
        raw_p = Path(trace_file.strip())
        candidates = [raw_p] if raw_p.is_absolute() else [self.root / raw_p, self.state / raw_p]
        env = None
        for cand in candidates:
            try:
                resolved = cand.resolve()
            except OSError:
                continue
            if not (resolved.is_relative_to(self.state) or resolved.is_relative_to(self.root)):
                continue
            if resolved.is_file():
                env = _read_json(resolved)
                if isinstance(env, dict):
                    break
                env = None
        if not isinstance(env, dict):
            return None, None
        ans_raw = (
            env.get("answer_raw") or env.get("response_text") or env.get("raw_response")
            or env.get("assistant_response") or env.get("final_text") or None
        )
        if not ans_raw and isinstance(env.get("steps"), list):
            for step in reversed(env["steps"]):
                if isinstance(step, dict) and str(step.get("role") or "assistant") == "assistant":
                    txt = step.get("content") or step.get("text")
                    if isinstance(txt, str) and txt.strip():
                        ans_raw = txt
                        break
        fstate = env.get("final_state") if isinstance(env.get("final_state"), dict) else {}
        judge_resp = (
            env.get("judge_response") or env.get("judge_text")
            or fstate.get("judge_response") or fstate.get("judge_text") or None
        )
        return (str(ans_raw) if ans_raw else None), (str(judge_resp) if judge_resp else None)

    def benchmark_tasks_browser(
        self,
        bid: str,
        *,
        bucket: str = "all",
        q: str = "",
        page: int = 1,
        page_size: int = 25,
    ) -> dict:
        """Paginated local task browser for ``GET /api/benchmarks/<id>/tasks-browser``."""
        bucket = bucket if bucket in (*BROWSER_BUCKETS, "failed") else "all"
        page = max(1, int(page))
        page_size = max(1, min(int(page_size), 200))
        entry_ids, materialized, records = self._build_browser_records(bid)

        bucket_counts = {b: 0 for b in BROWSER_BUCKETS}
        bucket_counts["all"] = len(records)
        failed_count = 0
        for rec in records:
            b = rec["bucket"]
            if b in bucket_counts:
                bucket_counts[b] += 1
            elif b == "failed":
                failed_count += 1
        if failed_count > 0:
            bucket_counts["failed"] = failed_count

        needle = q.strip().lower()
        filtered = [
            rec for rec in records
            if (bucket == "all" or rec["bucket"] == bucket)
            and (not needle or needle in f"{rec['task_id']} {rec.get('subtask') or ''} {rec.get('question_preview') or ''}".lower())
        ]

        total = len(filtered)
        total_pages = max(1, (total + page_size - 1) // page_size) if total else 0
        if total_pages > 0:
            page = min(page, total_pages)
        start = (page - 1) * page_size

        rows_out = []
        for rec in filtered[start : start + page_size]:
            latest_by_model: dict[str, dict] = {}
            for jr in rec["journal_rows"]:
                model, passed, st, lat = _verdict_meta(jr)
                latest_by_model[model] = {"model": model, "passed": passed, "status": st, "latency_s": lat}
            rows_out.append({
                "task_id": rec["task_id"],
                "catalog_id": rec["catalog_id"],
                "bucket": rec["bucket"],
                "status": rec["status"],
                "is_sota_candidate": rec["is_sota_candidate"],
                "subtask": rec["subtask"],
                "question_preview": self._red(rec["question_preview"]),
                "modalities": rec["modalities"],
                "model_verdicts": [latest_by_model[m] for m in sorted(latest_by_model)],
                "has_reference": rec["has_reference"],
                "has_media": rec["has_media"],
            })

        return {
            "schema": "dynbench-console-tasks-browser/v1",
            "id": bid,
            "entry_ids": entry_ids,
            "materialized": materialized,
            "pull_cmd": f"dynbench data pull --select {' '.join(entry_ids)}" if entry_ids else None,
            "bucket": bucket,
            "q": q,
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
            "bucket_counts": bucket_counts,
            "rows": rows_out,
        }

    def benchmark_task_detail(self, bid: str, task_id: str, *, catalog_id: str | None = None) -> dict:
        """Full local Q&A detail for ``GET /api/benchmarks/<id>/task/<task_id>`` (localhost only)."""
        if not task_id or "\x00" in task_id:
            raise LookupError("bad task id")
        if catalog_id is not None and not SAFE_NAME.match(catalog_id):
            raise LookupError("bad catalog id")
        entry_ids, _, records = self._build_browser_records(bid)
        target = next(
            (r for r in records if r["task_id"] == task_id and (not catalog_id or r["catalog_id"] == catalog_id)),
            None,
        )
        if target is None:
            raise LookupError(f"no task {task_id} in {bid}")

        raw_row = target["raw_row"] if isinstance(target["raw_row"], dict) else {}
        payload = raw_row.get("payload") if isinstance(raw_row.get("payload"), dict) else {}
        reference = raw_row.get("reference")
        ref_dict = reference if isinstance(reference, dict) else {}
        rubric = payload.get("rubric") or ref_dict.get("rubric")
        unit_tests = payload.get("test") or payload.get("tests") or ref_dict.get("test") or ref_dict.get("tests") or ref_dict.get("unit_tests")

        responses: list[dict] = []
        for jr in target["journal_rows"]:
            model, passed, st, lat = _verdict_meta(jr)
            ans_raw = jr.get("answer_raw") or jr.get("response_text") or jr.get("raw_response") or jr.get("answer_text")
            ans_ext = jr.get("answer_extracted")
            judge_resp = jr.get("judge_response") or jr.get("judge_text")
            if (ans_raw is None or judge_resp is None) and jr.get("trace_file"):
                fb_ans, fb_judge = self._read_trace_fallback(jr.get("trace_file"))
                ans_raw = fb_ans if ans_raw is None else ans_raw
                judge_resp = fb_judge if judge_resp is None else judge_resp
            grading = jr.get("grading")
            if grading is None:
                grading = {k: jr[k] for k in _GRADING_KEYS if k in jr and jr[k] is not None} or None
            raw_attempt = jr.get("attempt")
            attempt_num = (int(raw_attempt) + 1) if isinstance(raw_attempt, int) and not isinstance(raw_attempt, bool) else 1
            responses.append({
                "run_id": jr.get("_run_id"),
                "model": model,
                "attempt": attempt_num,
                "passed": passed,
                "status": st,
                "latency_s": lat,
                "answer_raw": self._red(str(ans_raw)) if ans_raw is not None else None,
                "answer_extracted": self._red(str(ans_ext)) if ans_ext is not None else None,
                "grading": _redact_obj(grading, self._red) if grading is not None else None,
                "judge_response": self._red(str(judge_resp)) if judge_resp is not None else None,
                "output_truncated": bool(jr.get("output_truncated") or jr.get("truncated")),
                "error": self._red(str(jr.get("error"))) if jr.get("error") else None,
                "timestamp": jr.get("timestamp") or jr.get("finished_at"),
            })

        sota_rec = target["sota_rec"]
        sota_info = (
            {
                "status": sota_rec.get("status"),
                "review_ref": sota_rec.get("review_ref"),
                "revision_hash": sota_rec.get("revision_hash"),
                "activated_at": sota_rec.get("activated_at") or sota_rec.get("entered_at"),
                "graduated_at": sota_rec.get("graduated_at"),
                "first_solver": feeds._public_model_label(sota_rec.get("first_solver")) or None,
            }
            if isinstance(sota_rec, dict)
            else None
        )

        return {
            "schema": "dynbench-console-task-detail/v1",
            "id": bid,
            "catalog_id": target["catalog_id"],
            "task_id": target["task_id"],
            "bucket": target["bucket"],
            "status": target["status"],
            "is_sota_candidate": target["is_sota_candidate"],
            "subtask": target["subtask"],
            "modalities": target["modalities"],
            "materialized": target["materialized"],
            "pull_cmd": f"dynbench data pull --select {' '.join(entry_ids)}" if entry_ids else None,
            "question": self._red(target["question"]) if target["question"] else None,
            "prompt_payload": _redact_obj(payload, self._red) if payload else None,
            "reference": _redact_obj(reference, self._red) if reference is not None else None,
            "rubric": _redact_obj(rubric, self._red) if rubric is not None else None,
            "unit_tests": _redact_obj(unit_tests, self._red) if unit_tests is not None else None,
            "media": target["media"],
            "sota_state": sota_info,
            "errata": target["errata_refs"],
            "model_responses": responses,
        }

    def benchmark_media(self, bid: str, rel_path: str, *, catalog_id: str | None = None) -> tuple[bytes, str]:
        """Serve a local media file strictly inside confined benchmark/asset roots with path-traversal protection."""
        bid, entry_ids, _, _ = self._resolve_benchmark_scope(bid)
        if not isinstance(rel_path, str) or not rel_path.strip():
            raise LookupError("missing media path")
        if "\x00" in rel_path or "\\" in rel_path:
            raise PermissionError("invalid media path")
        raw = rel_path.strip()
        if raw.startswith("/") or Path(raw).is_absolute() or ".." in Path(raw).parts or ".." in raw:
            raise PermissionError("path traversal rejected")
        while raw.startswith("./"):
            raw = raw[2:]
        if not raw or raw.startswith("/") or ".." in Path(raw).parts:
            raise PermissionError("path traversal rejected")
        ext = Path(raw).suffix.lower()
        if ext not in ALLOWED_MEDIA_EXTS:
            raise PermissionError(f"unsupported media file type: {ext or 'none'}")

        if catalog_id is not None:
            if not SAFE_NAME.match(catalog_id):
                raise PermissionError("invalid catalog id")
            if catalog_id != bid and catalog_id not in entry_ids:
                raise LookupError(f"catalog_id {catalog_id} not in {bid}")
            lookup_cids = [catalog_id]
        else:
            lookup_cids = [bid, *entry_ids]

        max_bytes = getattr(sys.modules.get("dynbench.service.console"), "MAX_MEDIA_BYTES", MAX_MEDIA_BYTES)
        for bdir, confine_root in self._media_roots_for(lookup_cids):
            resolved = (bdir / raw).resolve()
            if not resolved.is_relative_to(bdir) or not resolved.is_relative_to(confine_root):
                raise PermissionError("path traversal rejected")
            if resolved.is_file():
                if resolved.stat().st_size > max_bytes:
                    raise ValueError(f"media file exceeds {max_bytes // (1024 * 1024)} MB limit")
                mime = mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
                return resolved.read_bytes(), mime
        raise LookupError(f"no media file {raw} for {bid}")
