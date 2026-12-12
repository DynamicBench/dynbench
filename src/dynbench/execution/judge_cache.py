"""Deterministic cross-attempt and cross-model answer-hash judge memoization.

When multiple attempts (``--attempts N``) or multiple evaluated models produce the
exact same extracted answer for the same task, judge prompt, protocol, and
deterministic judge model configuration, invoking the LLM judge repeatedly is
redundant.

``AnswerHashJudgeCache`` memoizes clean scored judge verdicts strictly by:

    (benchmark_id, task_id, task_protocol_hash,
     judge_model_config_fingerprint, judge_prompt_sha256, answer_hash)

Equivalence & zero-leak guarantees:
* **Determinism gate**: bypassed whenever judge ``temperature`` is explicitly
  non-zero; active only for ``temperature == 0`` or default judge configs.
* **Strict isolation**: any change to ``task_protocol_hash``,
  ``judge_model_config_fingerprint``, ``judge_prompt_sha256``, ``answer_hash``,
  ``benchmark_id``, or ``task_id`` produces a distinct SHA-256 key (zero false
  cache hits).
* **Error immunity**: unscored, truncated, unparsed, or errored judge outcomes
  (``passed is None`` or ``judge_status != "judge_response"``) are NEVER cached.
* **Accurate accounting**: cache hits record ``judge_cache_hit: True``,
  ``judge_usage: {}``, and ``judge_latency_s: 0.0``.
* **Single-flight deduplication**: concurrent threads requesting the same cache
  key coalesce onto one in-flight judge call rather than fanning out duplicates.
* **Pointer-only JSONL persistence**: optional disk persistence stores hashes
  and scored verdicts only — raw prompts, extracted answers, and raw
  ``judge_response`` strings are stripped before writing to disk.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

JUDGE_CACHE_SCHEMA = "dynbench-judge-cache/v1"

# Fields that may carry raw prompt/answer/judge text and must NEVER be written to disk.
_DISK_STRIP_FIELDS = frozenset({
    "judge_response",
    "judge_text",
    "answer_raw",
    "answer_extracted",
    "prompt",
    "question",
    "reference_answer",
    "gold_answer",
})

_VALID_NORMALIZE_MODES = frozenset({"exact", "strip"})


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def normalize_answer(answer: str, *, mode: str = "exact") -> str:
    """Normalize an extracted answer before hashing.

    ``mode="exact"`` (default) preserves the extracted answer byte-for-byte for
    100% prompt-level equivalence; ``mode="strip"`` trims surrounding whitespace
    and normalizes CRLF newlines.
    """
    if mode not in _VALID_NORMALIZE_MODES:
        raise ValueError(f"Unsupported answer normalize mode {mode!r}; expected one of {sorted(_VALID_NORMALIZE_MODES)}")
    if mode == "strip":
        return answer.replace("\r\n", "\n").strip()
    return answer


def hash_answer(answer: str, *, mode: str = "exact") -> str:
    """Return the SHA-256 hex digest of an extracted answer."""
    return _sha256_text(normalize_answer(answer, mode=mode))


def is_deterministic_judge(judge_handle: Any, *, temperature: float | None = None) -> bool:
    """Return True iff the judge configuration is deterministic (``temperature == 0`` or unset)."""
    candidates: list[Any] = [temperature]
    if judge_handle is not None:
        candidates.append(getattr(judge_handle, "temperature", None))
        endpoint = getattr(judge_handle, "endpoint", None)
        if endpoint is not None:
            candidates.append(getattr(endpoint, "temperature", None))
    for temp in candidates:
        if temp is None:
            continue
        if isinstance(temp, bool):
            return False
        try:
            if float(temp) != 0.0:
                return False
        except (TypeError, ValueError):
            return False
    return True


def is_cacheable_verdict(result: Any) -> bool:
    """Only clean, non-truncated, scored judge verdicts may enter the cache."""
    if not isinstance(result, Mapping):
        return False
    if type(result.get("passed")) is not bool:
        return False
    if result.get("judge_status") != "judge_response":
        return False
    if result.get("judge_truncated") is True:
        return False
    return True


@dataclass(frozen=True)
class JudgeCacheKey:
    """Strict isolation key for deterministic answer-hash judge memoization."""

    task_protocol_hash: str
    judge_model_config_fingerprint: str
    judge_prompt_sha256: str
    answer_hash: str
    benchmark_id: str = ""
    task_id: str = ""

    def is_valid(self) -> bool:
        return all(
            isinstance(part, str) and bool(part.strip())
            for part in (
                self.task_protocol_hash,
                self.judge_model_config_fingerprint,
                self.judge_prompt_sha256,
                self.answer_hash,
            )
        )

    def digest(self) -> str:
        payload = {
            "schema": JUDGE_CACHE_SCHEMA,
            "benchmark_id": self.benchmark_id,
            "task_id": self.task_id,
            "task_protocol_hash": self.task_protocol_hash,
            "judge_model_config_fingerprint": self.judge_model_config_fingerprint,
            "judge_prompt_sha256": self.judge_prompt_sha256,
            "answer_hash": self.answer_hash,
        }
        blob = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        return _sha256_text(blob)


def _strip_for_disk(verdict: Mapping[str, Any]) -> dict[str, Any]:
    clean = {k: copy.deepcopy(v) for k, v in verdict.items() if k not in _DISK_STRIP_FIELDS}
    clean["judge_cache_hit"] = True
    clean["judge_usage"] = {}
    clean["judge_latency_s"] = 0.0
    return clean


def _materialize_hit(stored: Mapping[str, Any], *, keep_answers: bool = False) -> dict[str, Any]:
    out = copy.deepcopy(dict(stored))
    if not keep_answers:
        out.pop("judge_response", None)
    out["judge_cache_hit"] = True
    out["judge_usage"] = {}
    out["judge_latency_s"] = 0.0
    return out


class AnswerHashJudgeCache:
    """Thread-safe in-memory LRU + optional JSONL disk cache for deterministic LLM judges."""

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        max_memory_entries: int = 50_000,
        normalize_mode: str = "exact",
    ) -> None:
        if type(max_memory_entries) is not int or max_memory_entries < 1:
            raise ValueError("max_memory_entries must be an integer >= 1")
        if normalize_mode not in _VALID_NORMALIZE_MODES:
            raise ValueError(f"Unsupported normalize_mode {normalize_mode!r}")
        self.path: Path | None = Path(path) if path is not None else None
        self.max_memory_entries = max_memory_entries
        self.normalize_mode = normalize_mode
        self._lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._entries: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._inflight: dict[str, threading.Event] = {}
        self._stats: dict[str, int] = {
            "hits": 0,
            "misses": 0,
            "singleflight_hits": 0,
            "stores": 0,
            "bypasses": 0,
            "disk_loaded": 0,
            "evictions": 0,
        }
        if self.path is not None and self.path.is_file():
            self._load_disk()

    def _load_disk(self) -> None:
        assert self.path is not None
        loaded = 0
        try:
            lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return
        with self._lock:
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict) or rec.get("schema") != JUDGE_CACHE_SCHEMA:
                    continue
                key = rec.get("cache_key")
                verdict = rec.get("verdict")
                if not isinstance(key, str) or not key or not is_cacheable_verdict(verdict):
                    continue
                self._put_memory_locked(key, _strip_for_disk(verdict))
                loaded += 1
            self._stats["disk_loaded"] += loaded

    def _put_memory_locked(self, key_digest: str, value: dict[str, Any]) -> None:
        if key_digest in self._entries:
            self._entries.move_to_end(key_digest)
        self._entries[key_digest] = value
        while len(self._entries) > self.max_memory_entries:
            self._entries.popitem(last=False)
            self._stats["evictions"] += 1

    def _append_disk(self, key: JudgeCacheKey, key_digest: str, verdict: Mapping[str, Any]) -> None:
        if self.path is None:
            return
        disk_verdict = _strip_for_disk(verdict)
        record = {
            "schema": JUDGE_CACHE_SCHEMA,
            "cache_key": key_digest,
            "benchmark_id": key.benchmark_id,
            "task_id": key.task_id,
            "task_protocol_hash": key.task_protocol_hash,
            "judge_model_config_fingerprint": key.judge_model_config_fingerprint,
            "judge_prompt_sha256": key.judge_prompt_sha256,
            "answer_hash": key.answer_hash,
            "verdict": disk_verdict,
        }
        line = json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n"
        with self._io_lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(line)
                stream.flush()

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {**self._stats, "entries": len(self._entries)}

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def get(self, key: JudgeCacheKey, *, keep_answers: bool = False) -> dict[str, Any] | None:
        """Look up a previously cached verdict; returns None on miss or invalid key."""
        if not key.is_valid():
            return None
        key_digest = key.digest()
        with self._lock:
            found = self._entries.get(key_digest)
            if found is None:
                return None
            self._entries.move_to_end(key_digest)
            self._stats["hits"] += 1
            return _materialize_hit(found, keep_answers=keep_answers)

    def put(self, key: JudgeCacheKey, verdict: Mapping[str, Any]) -> bool:
        """Store a clean scored verdict; returns False if the verdict is not cacheable."""
        if not key.is_valid() or not is_cacheable_verdict(verdict):
            return False
        key_digest = key.digest()
        stored = copy.deepcopy(dict(verdict))
        stored["judge_cache_hit"] = True
        stored["judge_usage"] = {}
        stored["judge_latency_s"] = 0.0
        with self._lock:
            self._put_memory_locked(key_digest, stored)
            self._stats["stores"] += 1
        self._append_disk(key, key_digest, stored)
        return True

    def get_or_compute(
        self,
        key: JudgeCacheKey,
        compute_fn: Callable[[], dict[str, Any]],
        *,
        deterministic: bool = True,
        keep_answers: bool = False,
    ) -> dict[str, Any]:
        """Return cached verdict or run ``compute_fn`` once with per-key single-flight dedup."""
        if not deterministic or not key.is_valid():
            with self._lock:
                self._stats["bypasses"] += 1
            return compute_fn()

        key_digest = key.digest()
        while True:
            wait_event: threading.Event | None = None
            with self._lock:
                found = self._entries.get(key_digest)
                if found is not None:
                    self._entries.move_to_end(key_digest)
                    self._stats["hits"] += 1
                    return _materialize_hit(found, keep_answers=keep_answers)
                wait_event = self._inflight.get(key_digest)
                if wait_event is None:
                    my_event = threading.Event()
                    self._inflight[key_digest] = my_event
                    self._stats["misses"] += 1
                    break
            # Another worker is computing the exact same key; wait without holding the cache lock.
            wait_event.wait()
            with self._lock:
                found = self._entries.get(key_digest)
                if found is not None:
                    self._entries.move_to_end(key_digest)
                    self._stats["hits"] += 1
                    self._stats["singleflight_hits"] += 1
                    return _materialize_hit(found, keep_answers=keep_answers)
            # Leader failed or produced an unscored/uncacheable result: loop and try computing.

        try:
            result = compute_fn()
            if is_cacheable_verdict(result):
                stored = copy.deepcopy(dict(result))
                stored["judge_cache_hit"] = True
                stored["judge_usage"] = {}
                stored["judge_latency_s"] = 0.0
                with self._lock:
                    self._put_memory_locked(key_digest, stored)
                    self._stats["stores"] += 1
                self._append_disk(key, key_digest, stored)
            return result
        finally:
            with self._lock:
                ev = self._inflight.pop(key_digest, None)
            if ev is not None:
                ev.set()


def resolve_judge_cache(ctx: Any) -> AnswerHashJudgeCache | None:
    """Resolve an ``AnswerHashJudgeCache`` from ``ctx.options['judge_cache']`` or ``DYNBENCH_JUDGE_CACHE``."""
    opts = getattr(ctx, "options", None)
    raw = opts.get("judge_cache") if isinstance(opts, Mapping) else None
    if isinstance(raw, AnswerHashJudgeCache):
        return raw
    if raw is False:
        return None
    if raw is None:
        env_raw = (os.environ.get("DYNBENCH_JUDGE_CACHE") or "").strip()
        if not env_raw or env_raw.lower() in {"0", "false", "no", "off"}:
            return None
        raw = True if env_raw.lower() in {"1", "true", "yes", "on"} else Path(env_raw)
    cached_fn = getattr(ctx, "cached", None)
    if raw is True:
        if callable(cached_fn):
            return cached_fn("_rba_judge_cache:memory", AnswerHashJudgeCache)
        return AnswerHashJudgeCache()
    if isinstance(raw, (Path, str)) and str(raw).strip():
        resolved = Path(raw).expanduser().resolve()
        if callable(cached_fn):
            return cached_fn(f"_rba_judge_cache:{resolved}", lambda: AnswerHashJudgeCache(resolved))
        return AnswerHashJudgeCache(resolved)
    return None


def compute_composed_judge_prompt_sha256(
    kind: str,
    answer: str,
    reference: Mapping[str, Any],
    payload: Mapping[str, Any],
    options: Mapping[str, Any],
    template: str,
    *,
    images: list[bytes] | None = None,
) -> str | None:
    """Compute the exact deterministic judge prompt digest for a composed judge call.

    Returns ``None`` when the judge call would be skipped (e.g. ``skip_if_empty``
    or empty answer in rubric/pairwise modes) so the caller can pass straight through.
    """
    from ..compose import judges as J

    img_hashes = [_sha256_bytes(b) for b in (images or [])] if options.get("include_images") else []

    if kind == "judge":
        skip_path = options.get("skip_if_empty")
        if skip_path:
            raw_skip = J._lookup(skip_path, dict(payload), dict(reference), answer)
            if not str(raw_skip).strip() or raw_skip in ("[]", "{}"):
                return None
        fields = {
            name: J._lookup(path, dict(payload), dict(reference), answer)
            for name, path in options.get(
                "fields", {"question": "payload.question", "target": "reference.answer"}
            ).items()
        }
        prompt = template.format(**fields, predicted_answer=answer)
        # Matches compose/judges.py::call() judge_prompt_sha256 byte-for-byte.
        return _sha256_text(prompt + ("\n" + "\n".join(img_hashes) if img_hashes else ""))

    if kind == "rubric-judge":
        if not answer.strip():
            return None
        text_key = str(options.get("text_key") or "text")
        rubrics = [r if isinstance(r, dict) else {text_key: r} for r in reference.get("rubrics", [])]
        if not rubrics:
            return None
        base = {
            name: J._lookup(path, dict(payload), dict(reference), answer)
            for name, path in options.get("fields", {"question": "payload.question"}).items()
        }

        def _rtext(item: dict) -> str:
            val = item.get(text_key)
            if val is None:
                val = item.get("text")
            return "" if val is None else str(val)

        if options.get("mode", "per-item") == "batch":
            listing = "\n".join(f"{i + 1}. {_rtext(r)}" for i, r in enumerate(rubrics))
            prompts = [template.format(**base, rubric=listing, predicted_answer=answer)]
        else:
            prompts = [
                template.format(**base, rubric=_rtext(r), predicted_answer=answer)
                for r in rubrics
            ]
        return _sha256_text(
            json.dumps(
                {"kind": kind, "mode": options.get("mode", "per-item"), "prompts": prompts, "images": img_hashes},
                sort_keys=True,
                ensure_ascii=False,
            )
        )

    if kind == "pairwise-judge":
        if not answer.strip():
            return None
        baseline = J._lookup(options.get("baseline", "reference.answer"), dict(payload), dict(reference), answer)
        if not baseline.strip():
            return None
        base = {
            name: J._lookup(path, dict(payload), dict(reference), answer)
            for name, path in options.get("fields", {"question": "payload.question"}).items()
        }
        orders = [("candidate", "baseline")] + (
            [("baseline", "candidate")] if options.get("orders", "both") == "both" else []
        )
        texts = {"candidate": answer, "baseline": baseline}
        prompts = [
            template.format(**base, response_a=texts[first], response_b=texts[second])
            for first, second in orders
        ]
        return _sha256_text(
            json.dumps(
                {"kind": kind, "orders": orders, "prompts": prompts, "images": img_hashes},
                sort_keys=True,
                ensure_ascii=False,
            )
        )

    return None


__all__ = [
    "JUDGE_CACHE_SCHEMA",
    "AnswerHashJudgeCache",
    "JudgeCacheKey",
    "compute_composed_judge_prompt_sha256",
    "hash_answer",
    "is_cacheable_verdict",
    "is_deterministic_judge",
    "normalize_answer",
    "resolve_judge_cache",
]
