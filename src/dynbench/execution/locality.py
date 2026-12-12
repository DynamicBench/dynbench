"""Image and site locality scheduling, bounded async image prefetching, and optional disk LRU.

Groups benchmark work items by container image, repository, or WebArena site tuple while preserving
deterministic intra-group ordering and optional LPT (heaviest-group-first) scheduling across groups.
Maximizes Docker layer cache and container-pool reuse without altering task semantics, isolation,
or result ordering.
"""
from __future__ import annotations

import os
import queue
import re
import subprocess
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Any, Callable, Generic, Iterable, Mapping, Sequence, TypeVar

T = TypeVar("T")

_SAFE_IMAGE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,255}$")
_VALID_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
RunnerFn = Callable[..., subprocess.CompletedProcess]


def resolve_prepare_jobs(ctx: Any, total_items: int, *, default_cap: int = 4) -> int:
    """Resolve bounded concurrency for parallel ``prepare()`` (image pulls / media extraction).

    Checks ``ctx.options["prepare_jobs"]`` then ``DYNBENCH_PREPARE_JOBS``; defaults to
    ``min(default_cap, total_items)`` when running on real hosts (and ``1`` when ``total_items <= 1``).
    """
    if total_items <= 1:
        return 1
    opts = getattr(ctx, "options", None)
    raw = opts.get("prepare_jobs") if isinstance(opts, Mapping) else None
    if raw is None:
        env_raw = os.environ.get("DYNBENCH_PREPARE_JOBS")
        if env_raw is not None and env_raw.strip():
            raw = int(env_raw.strip())
    if raw is None:
        return max(1, min(default_cap, total_items))
    if isinstance(raw, bool):
        raise ValueError("prepare_jobs must be an integer between 1 and 16")
    val = int(raw)
    if not 1 <= val <= 16:
        raise ValueError("prepare_jobs must be an integer between 1 and 16")
    return min(val, total_items)


def parallel_prepare_records(
    records: Sequence[Any],
    worker_fn: Callable[[Any], Any],
    *,
    max_workers: int = 1,
    format_error: Callable[[Exception], str] | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Run ``worker_fn(record)`` across ``records`` with bounded concurrency and deterministic key order."""
    if not records:
        return {}, {}
    fmt_err = format_error or (lambda err: f"{type(err).__name__}: {str(err)[-600:]}")
    workers = max(1, min(int(max_workers), 16, len(records)))
    if workers == 1:
        images: dict[str, Any] = {}
        failed: dict[str, str] = {}
        for r in records:
            try:
                images[r.task.task_id] = worker_fn(r)
            except Exception as error:
                failed[r.task.task_id] = fmt_err(error)
        return images, failed

    outcomes: dict[int, tuple[bool, Any]] = {}

    def _run(idx: int, rec: Any) -> tuple[bool, Any]:
        try:
            return True, worker_fn(rec)
        except Exception as error:
            return False, fmt_err(error)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(_run, idx, r): idx for idx, r in enumerate(records)}
        for fut in as_completed(futs):
            outcomes[futs[fut]] = fut.result()

    images = {}
    failed = {}
    for idx, r in enumerate(records):
        ok, val = outcomes[idx]
        if ok:
            images[r.task.task_id] = val
        else:
            failed[r.task.task_id] = val
    return images, failed


def _resolve_pinned_image(image: str, digest: Any = None) -> str:
    """Combine a tag and optional ``sha256:...`` digest into a canonical digest-pinned OCI ref."""
    ref = image.strip()
    if "@sha256:" in ref or not isinstance(digest, str):
        return ref
    d = digest.strip()
    if not _VALID_DIGEST_RE.fullmatch(d):
        return ref
    repo = ref.rsplit(":", 1)[0] if ":" in ref.rsplit("/", 1)[-1] else ref
    return f"{repo}@{d}"


@dataclass(frozen=True)
class LocalityGroup(Generic[T]):
    """A contiguous batch of items sharing the same image/repo/site locality key."""

    key: str
    items: tuple[T, ...]
    weight: float
    first_index: int

    def __len__(self) -> int:
        return len(self.items)


def canonical_locality_key(raw: Any) -> str:
    """Normalise an arbitrary locality key (image ref, repo, site list/set, tuple) into a stable string."""
    if raw is None:
        return "__default__"
    if isinstance(raw, str):
        text = raw.strip()
        return text if text else "__default__"
    if isinstance(raw, (list, tuple, set, frozenset)):
        parts = sorted({str(x).strip() for x in raw if x is not None and str(x).strip()})
        return "sites:" + "+".join(parts) if parts else "__default__"
    if isinstance(raw, Mapping):
        items = sorted((str(k), canonical_locality_key(v)) for k, v in raw.items())
        return ",".join(f"{k}={v}" for k, v in items) if items else "__default__"
    text = str(raw).strip()
    return text if text else "__default__"


def _payload_from_object(obj: Any) -> Mapping[str, Any] | None:
    if isinstance(obj, Mapping):
        return obj
    task = getattr(obj, "task", None)
    if task is not None:
        payload = getattr(task, "payload", None)
        if isinstance(payload, Mapping):
            return payload
    payload = getattr(obj, "payload", None)
    if isinstance(payload, Mapping):
        return payload
    return None


def _reference_from_object(obj: Any) -> Mapping[str, Any] | None:
    ref = getattr(obj, "reference", None)
    return ref if isinstance(ref, Mapping) else None


def _extract_pinned_refs_from_reference(ref: Mapping[str, Any]) -> list[str]:
    """Extract digest-pinned container image refs from task reference metadata (never answers/tests)."""
    refs: list[str] = []
    raw_ref = ref.get("image_ref")
    if isinstance(raw_ref, str) and raw_ref.strip() and _SAFE_IMAGE_REF.fullmatch(raw_ref.strip()):
        refs.append(raw_ref.strip())
    pins = ref.get("image_pins")
    if isinstance(pins, Mapping):
        for tag, pin in sorted(pins.items()):
            if not isinstance(tag, str) or not tag.strip():
                continue
            digest = pin.get("digest") if isinstance(pin, Mapping) else pin
            resolved = _resolve_pinned_image(tag, digest)
            if resolved and _SAFE_IMAGE_REF.fullmatch(resolved) and resolved not in refs:
                refs.append(resolved)
    return refs


def _extract_from_mapping(data: Mapping[str, Any]) -> str | None:
    img_digest = data.get("image_digest")
    for field in ("image", "docker_image", "container_image", "eval_image", "runtime_image"):
        val = data.get(field)
        if isinstance(val, str) and val.strip():
            return f"image:{_resolve_pinned_image(val, img_digest)}"
        if isinstance(val, Mapping) and isinstance(val.get("image"), str) and val["image"].strip():
            return f"image:{_resolve_pinned_image(val['image'], val.get('image_digest') or img_digest)}"
    for field in ("sites", "site_names", "webarena_sites"):
        val = data.get(field)
        if isinstance(val, (list, tuple, set, frozenset)) and val:
            return canonical_locality_key(val)
        if isinstance(val, str) and val.strip():
            return f"sites:{val.strip()}"
    for field in ("video_asset",):
        val = data.get(field)
        if isinstance(val, str) and val.strip():
            return f"video:{val.strip()}"
    assets = data.get("_assets")
    if isinstance(assets, Mapping):
        shard = assets.get("shard")
        if isinstance(shard, Mapping) and isinstance(shard.get("sha256"), str) and shard["sha256"].strip():
            return f"shard:{shard['sha256'].strip()[:16]}"
    for field in ("repo", "repository", "base_repo"):
        val = data.get(field)
        if isinstance(val, str) and val.strip():
            return f"repo:{val.strip()}"
    return None


def default_locality_key(item: Any) -> str:
    """Infer a locality key from a task record, runner work tuple, or dict.

    Priority:
    1. Explicit container ``image`` / ``docker_image`` / ``container_image`` / ``eval_image``
    2. WebArena ``sites`` (canonical sorted set)
    3. Repository ``repo`` / ``repository``
    4. Benchmark/entry level image or ``benchmark_id``
    """
    candidates: list[Any] = [item]
    if isinstance(item, tuple):
        # Support runner tuples like (kind, entry, record) or (key, kind, entry, record, handle, attempt).
        candidates = list(reversed(item))

    benchmark_fallback: str | None = None
    for cand in candidates:
        for attr in ("image", "docker_image", "sites", "repo"):
            val = getattr(cand, attr, None)
            if val:
                if attr == "sites":
                    return canonical_locality_key(val)
                if isinstance(val, str) and val.strip():
                    prefix = "image" if "image" in attr else attr
                    return f"{prefix}:{val.strip()}"
        mapping = _payload_from_object(cand)
        if mapping is not None:
            found = _extract_from_mapping(mapping)
            if found is not None:
                return found
            comp = mapping.get("composition")
            if isinstance(comp, Mapping):
                for section in ("interaction", "grader"):
                    sec = comp.get(section)
                    if isinstance(sec, Mapping):
                        found = _extract_from_mapping(sec)
                        if found is not None:
                            return found
            if benchmark_fallback is None and isinstance(mapping.get("benchmark_id"), str):
                benchmark_fallback = f"bench:{mapping['benchmark_id'].strip()}"
        ref_map = _reference_from_object(cand)
        if ref_map is not None:
            ref_imgs = _extract_pinned_refs_from_reference(ref_map)
            if ref_imgs:
                return f"image:{ref_imgs[0]}"
        if benchmark_fallback is None:
            task = getattr(cand, "task", None)
            bid = getattr(task, "benchmark_id", None) if task is not None else getattr(cand, "benchmark_id", None)
            if isinstance(bid, str) and bid.strip():
                benchmark_fallback = f"bench:{bid.strip()}"
    return benchmark_fallback or "__default__"


def extract_image_refs(item: Any) -> tuple[str, ...]:
    """Extract zero or more Docker image references associated with a task, group, or entry."""
    if isinstance(item, LocalityGroup):
        seen: list[str] = []
        seen_set: set[str] = set()
        for sub in item.items:
            for ref in extract_image_refs(sub):
                if ref not in seen_set:
                    seen_set.add(ref)
                    seen.append(ref)
        return tuple(seen)

    refs: list[str] = []

    def _add(val: Any) -> None:
        if isinstance(val, str):
            ref = val.strip()
            if ref and ref not in refs and _SAFE_IMAGE_REF.fullmatch(ref):
                refs.append(ref)
        elif isinstance(val, Mapping) and isinstance(val.get("image"), str):
            _add(val["image"])
        elif isinstance(val, (list, tuple)):
            for x in val:
                _add(x)

    candidates = list(item) if isinstance(item, tuple) else [item]
    for cand in candidates:
        for attr in ("image", "docker_image", "container_image", "images"):
            val = getattr(cand, attr, None)
            if val:
                _add(val)
        mapping = _payload_from_object(cand)
        if mapping is not None:
            img_digest = mapping.get("image_digest")
            for field in ("image", "docker_image", "container_image", "eval_image", "runtime_image", "site_images"):
                if field in mapping:
                    val = mapping[field]
                    if isinstance(val, Mapping) and field == "site_images":
                        for img in val.values():
                            _add(img)
                    elif isinstance(val, str) and field in ("image", "docker_image", "container_image", "eval_image", "runtime_image"):
                        _add(_resolve_pinned_image(val, img_digest))
                    else:
                        _add(val)
            comp = mapping.get("composition")
            if isinstance(comp, Mapping):
                for section in ("interaction", "grader"):
                    sec = comp.get(section)
                    if isinstance(sec, Mapping):
                        if "image" in sec:
                            _add(sec["image"])
                        for svc_key in ("services", "mcp_servers"):
                            for svc in sec.get(svc_key) or ():
                                if isinstance(svc, Mapping) and "image" in svc:
                                    _add(svc["image"])
        ref_map = _reference_from_object(cand)
        if ref_map is not None:
            for pinned_ref in _extract_pinned_refs_from_reference(ref_map):
                _add(pinned_ref)
    return tuple(refs)


def group_tasks_by_locality(
    tasks: Sequence[T],
    key_fn: Callable[[T], Any] | None = None,
    *,
    lpt: bool = False,
    weight_fn: Callable[[T], float] | None = None,
) -> list[LocalityGroup[T]]:
    """Deterministically group ``tasks`` by ``key_fn`` while preserving intra-group order.

    * Intra-group order is strictly preserved (stable).
    * When ``lpt=False`` (default), groups are ordered by their first appearance in ``tasks``.
    * When ``lpt=True`` (Longest Processing Time / heaviest-group-first), groups are ordered by
      descending total weight (sum of ``weight_fn(t)`` or group length when ``weight_fn`` is None),
      breaking ties deterministically by ``first_index``.
    """
    resolve_key = key_fn or default_locality_key
    buckets: dict[str, list[T]] = {}
    first_seen: dict[str, int] = {}
    weights: dict[str, float] = {}

    for idx, item in enumerate(tasks):
        key = canonical_locality_key(resolve_key(item))
        if key not in buckets:
            buckets[key] = []
            first_seen[key] = idx
            weights[key] = 0.0
        buckets[key].append(item)
        w = float(weight_fn(item)) if weight_fn is not None else 1.0
        if w < 0:
            raise ValueError(f"task locality weight must be >= 0, got {w}")
        weights[key] += w

    groups = [
        LocalityGroup(key=k, items=tuple(items), weight=weights[k], first_index=first_seen[k])
        for k, items in buckets.items()
    ]
    if lpt:
        groups.sort(key=lambda g: (-g.weight, g.first_index))
    else:
        groups.sort(key=lambda g: g.first_index)
    return groups


def order_tasks_by_locality(
    tasks: Sequence[T],
    key_fn: Callable[[T], Any] | None = None,
    *,
    lpt: bool = False,
    weight_fn: Callable[[T], float] | None = None,
) -> list[T]:
    """Return a deterministic locality-ordered permutation of ``tasks``."""
    groups = group_tasks_by_locality(tasks, key_fn, lpt=lpt, weight_fn=weight_fn)
    return [item for group in groups for item in group.items]


@dataclass(frozen=True)
class PrefetchStatus:
    """Outcome record for a prefetched Docker image."""

    image: str
    state: str  # queued | in_flight | present | pulled | failed | aborted
    elapsed_s: float = 0.0
    error: str | None = None


def validate_image_ref(image: str) -> str:
    """Reject empty or option-like Docker image references."""
    if not isinstance(image, str):
        raise ValueError("image reference must be a string")
    ref = image.strip()
    if not ref or ref.startswith("-") or not _SAFE_IMAGE_REF.fullmatch(ref):
        raise ValueError(f"unsafe Docker image reference {image!r}")
    return ref


class AsyncImagePrefetcher:
    """Bounded background image prefetcher that pulls upcoming image groups while current work runs.

    * Bounded concurrency: ``max_inflight`` in ``1..4`` (default ``1``) prevents network/disk thrashing.
    * Deduplication: images already queued, in-flight, or locally present are never double-pulled.
    * Clean abort: ``abort()`` / ``close()`` cancels unstarted pulls, terminates active pull
      subprocesses promptly, and joins all worker threads with no lingering background tasks.
    """

    def __init__(
        self,
        *,
        max_inflight: int = 1,
        docker: str = "docker",
        docker_context: str | None = None,
        pull_timeout: int = 1800,
        image_present_fn: Callable[[str], bool] | None = None,
        pull_fn: Callable[[str, threading.Event], tuple[bool, str | None]] | None = None,
        run_fn: RunnerFn | None = None,
    ) -> None:
        if type(max_inflight) is not int or not (1 <= max_inflight <= 4):
            raise ValueError("max_inflight must be an integer between 1 and 4")
        self.max_inflight = max_inflight
        self.docker = docker
        self.docker_context = docker_context
        self.pull_timeout = max(1, int(pull_timeout))
        self._run = run_fn or subprocess.run
        self._image_present_fn = image_present_fn or self._default_image_present
        self._pull_fn = pull_fn or self._default_pull

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._stop_event = threading.Event()
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._statuses: dict[str, PrefetchStatus] = {}
        self._active_procs: set[subprocess.Popen] = set()
        self._closed = False
        self._workers: list[threading.Thread] = []
        for idx in range(max_inflight):
            t = threading.Thread(
                target=self._worker_loop,
                name=f"dynbench-image-prefetch-{idx}",
                daemon=True,
            )
            t.start()
            self._workers.append(t)

    def _prefix(self) -> list[str]:
        return [self.docker, "--context", self.docker_context] if self.docker_context else [self.docker]

    def _default_image_present(self, image: str) -> bool:
        try:
            done = self._run(
                self._prefix() + ["image", "inspect", "--format={{.Id}}", image],
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            return done.returncode == 0 and bool((done.stdout or "").strip())
        except (OSError, subprocess.SubprocessError):
            return False

    def _default_pull(self, image: str, stop_event: threading.Event) -> tuple[bool, str | None]:
        cmd = self._prefix() + ["pull", image]
        if self._run is not subprocess.run:
            if stop_event.is_set():
                return False, "aborted"
            try:
                done = self._run(cmd, check=False, capture_output=True, text=True, timeout=self.pull_timeout)
            except (OSError, subprocess.SubprocessError) as exc:
                return False, str(exc)[:300]
            if done.returncode == 0:
                return True, None
            return False, (done.stderr or done.stdout or f"exit {done.returncode}").strip()[-300:]

        # Use Popen directly so abort() can terminate an active pull without waiting for pull_timeout.
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        with self._lock:
            self._active_procs.add(proc)
        deadline = time.monotonic() + self.pull_timeout
        try:
            while True:
                if stop_event.is_set():
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=3)
                    return False, "aborted"
                rem = deadline - time.monotonic()
                if rem <= 0:
                    proc.kill()
                    proc.wait(timeout=3)
                    return False, "pull timeout"
                try:
                    out, err = proc.communicate(timeout=min(0.25, rem))
                    if proc.returncode == 0:
                        return True, None
                    return False, (err or out or f"exit {proc.returncode}").strip()[-300:]
                except subprocess.TimeoutExpired:
                    continue
        finally:
            with self._lock:
                self._active_procs.discard(proc)
            for stream in (proc.stdout, proc.stderr):
                if stream and not stream.closed:
                    try:
                        stream.close()
                    except OSError:
                        pass

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                if self._stop_event.is_set():
                    with self._cond:
                        self._statuses[item] = PrefetchStatus(item, "aborted", 0.0, "aborted")
                        self._cond.notify_all()
                    continue
                t0 = time.monotonic()
                with self._cond:
                    self._statuses[item] = PrefetchStatus(item, "in_flight", 0.0, None)
                    self._cond.notify_all()
                try:
                    if self._image_present_fn(item):
                        status = PrefetchStatus(item, "present", round(time.monotonic() - t0, 3), None)
                    else:
                        ok, err = self._pull_fn(item, self._stop_event)
                        elapsed = round(time.monotonic() - t0, 3)
                        if ok:
                            status = PrefetchStatus(item, "pulled", elapsed, None)
                        elif self._stop_event.is_set() or err == "aborted":
                            status = PrefetchStatus(item, "aborted", elapsed, "aborted")
                        else:
                            status = PrefetchStatus(item, "failed", elapsed, err or "pull failed")
                except Exception as exc:  # pragma: no cover - defensive guard
                    status = PrefetchStatus(item, "failed", round(time.monotonic() - t0, 3), str(exc)[:300])
                with self._cond:
                    self._statuses[item] = status
                    self._cond.notify_all()
            finally:
                self._queue.task_done()

    def schedule(self, images: Iterable[str]) -> list[str]:
        """Enqueue one or more images for background prefetching (deduplicated, non-blocking)."""
        queued: list[str] = []
        with self._cond:
            if self._closed or self._stop_event.is_set():
                return queued
            for raw in images:
                ref = validate_image_ref(raw)
                if ref in self._statuses:
                    continue
                self._statuses[ref] = PrefetchStatus(ref, "queued", 0.0, None)
                self._queue.put(ref)
                queued.append(ref)
        return queued

    def prefetch_next_groups(
        self,
        groups: Sequence[LocalityGroup[Any]],
        current_group_index: int,
        *,
        lookahead: int = 1,
        image_fn: Callable[[LocalityGroup[Any]], Iterable[str]] = extract_image_refs,
    ) -> list[str]:
        """Schedule images for the next ``lookahead`` groups after ``current_group_index``."""
        if lookahead < 1:
            return []
        start = max(0, current_group_index + 1)
        end = min(len(groups), start + lookahead)
        refs: list[str] = []
        for grp in groups[start:end]:
            refs.extend(image_fn(grp))
        return self.schedule(refs)

    def status(self, image: str) -> PrefetchStatus | None:
        with self._lock:
            return self._statuses.get(image)

    def snapshot(self) -> dict[str, PrefetchStatus]:
        with self._lock:
            return dict(self._statuses)

    def wait_for(self, image: str, timeout: float | None = None) -> PrefetchStatus | None:
        """Block until ``image`` reaches a terminal state (``present``, ``pulled``, ``failed``, ``aborted``)."""
        terminal = {"present", "pulled", "failed", "aborted"}
        deadline = None if timeout is None else (time.monotonic() + timeout)
        with self._cond:
            while True:
                st = self._statuses.get(image)
                if st is None or st.state in terminal:
                    return st
                if deadline is not None:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        return st
                    self._cond.wait(timeout=rem)
                else:
                    self._cond.wait(timeout=0.5)

    def abort(self, *, join_timeout: float = 5.0) -> dict[str, int]:
        """Cancel all queued/in-flight pulls and stop worker threads immediately."""
        return self.close(wait=False, join_timeout=join_timeout)

    def close(self, *, wait: bool = True, join_timeout: float = 10.0) -> dict[str, int]:
        """Shut down background prefetch workers cleanly.

        When ``wait=True``, queued work drains before exit; when ``wait=False``, unstarted pulls are
        cancelled and active subprocesses are terminated promptly.
        """
        with self._cond:
            already_closed = self._closed
            self._closed = True
            if not wait:
                self._stop_event.set()
                # Drain any unstarted queued items immediately so workers exit fast.
                while True:
                    try:
                        pending = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    if pending is not None:
                        self._statuses[pending] = PrefetchStatus(pending, "aborted", 0.0, "aborted")
                    self._queue.task_done()
                for proc in list(self._active_procs):
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                self._cond.notify_all()
            if not already_closed:
                for _ in self._workers:
                    self._queue.put(None)

        deadline = time.monotonic() + max(0.5, join_timeout)
        for worker in self._workers:
            rem = max(0.05, deadline - time.monotonic())
            worker.join(timeout=rem)

        counts: dict[str, int] = {"present": 0, "pulled": 0, "failed": 0, "aborted": 0, "other": 0}
        with self._lock:
            for st in self._statuses.values():
                if st.state in counts:
                    counts[st.state] += 1
                else:
                    counts["other"] += 1
        return counts

    def __enter__(self) -> "AsyncImagePrefetcher":
        return self

    def __exit__(self, *exc) -> bool:
        self.close(wait=False)
        return False


class ImageDiskLRU:
    """Optional bounded-disk LRU tracker for evicting unused container images between locality groups.

    Protected or currently pinned images (e.g. active group, prefetched next group, shared grader
    base images) are never evicted.
    """

    def __init__(
        self,
        max_bytes: int,
        *,
        protected: Iterable[str] = (),
        remove_fn: Callable[[str], bool] | None = None,
        docker: str = "docker",
        docker_context: str | None = None,
        run_fn: RunnerFn | None = None,
    ) -> None:
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        self.max_bytes = int(max_bytes)
        self.docker = docker
        self.docker_context = docker_context
        self._run = run_fn or subprocess.run
        self._remove_fn = remove_fn or self._default_remove
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, int] = OrderedDict()
        self._protected: set[str] = {validate_image_ref(x) for x in protected}
        self._pins: dict[str, int] = {}

    def _default_remove(self, image: str) -> bool:
        prefix = [self.docker, "--context", self.docker_context] if self.docker_context else [self.docker]
        try:
            done = self._run(prefix + ["image", "rm", image], check=False, capture_output=True, text=True, timeout=60)
            return done.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def touch(self, image: str, size_bytes: int) -> None:
        """Record or refresh ``image`` as most-recently-used."""
        ref = validate_image_ref(image)
        if size_bytes < 0:
            raise ValueError("size_bytes must be >= 0")
        with self._lock:
            self._entries[ref] = int(size_bytes)
            self._entries.move_to_end(ref)

    def pin(self, image: str) -> None:
        ref = validate_image_ref(image)
        with self._lock:
            self._pins[ref] = self._pins.get(ref, 0) + 1
            if ref in self._entries:
                self._entries.move_to_end(ref)

    def unpin(self, image: str) -> None:
        ref = validate_image_ref(image)
        with self._lock:
            count = self._pins.get(ref, 0)
            if count <= 1:
                self._pins.pop(ref, None)
            else:
                self._pins[ref] = count - 1

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return sum(self._entries.values())

    def tracked_images(self) -> list[str]:
        with self._lock:
            return list(self._entries.keys())

    def evict_if_needed(self, *, dry_run: bool = False) -> list[str]:
        """Evict least-recently-used unpinned/unprotected images until within ``max_bytes``."""
        with self._lock:
            total = sum(self._entries.values())
            if total <= self.max_bytes:
                return []
            candidates: list[tuple[str, int]] = []
            projected = total
            for ref, sz in self._entries.items():
                if projected <= self.max_bytes:
                    break
                if ref in self._protected or self._pins.get(ref, 0) > 0:
                    continue
                candidates.append((ref, sz))
                projected -= sz

        if dry_run:
            return [ref for ref, _ in candidates]

        evicted: list[str] = []
        for ref, _ in candidates:
            if self._remove_fn(ref):
                with self._lock:
                    self._entries.pop(ref, None)
                evicted.append(ref)
        return evicted
