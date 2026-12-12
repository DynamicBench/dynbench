"""Decoupled model-generation vs grading pipeline, straggler protection, and adaptive AIMD control.

Addresses head-of-line blocking and tail-latency stragglers observed in live multi-benchmark
screening runs (e.g., P95 model latency 589s–973s vs 40s–54s median):

1. ``AdaptiveAIMDController`` / ``AdaptiveAIMDRegistry``:
   Per-lane Additive-Increase / Multiplicative-Decrease (AIMD) concurrency and cooldown control
   on HTTP 429 / 5xx bursts without freezing healthy workers on unrelated endpoints.
2. ``StragglerGuard``:
   Bounded per-request or adaptive (multiplier × p50) tail-latency timeout with optional bounded
   hedged retries. Timeouts release the calling worker immediately and strictly preserve DynBench's
   scientific protocol invariant (``status="timeout"``, ``passed=None`` — never a fake failure).
3. ``DecoupledEvalPipeline``:
   Two-stage non-blocking pipeline separating model generation workers (``model_jobs``) from
   grading/judge workers (``grade_jobs``) with immediate streaming flush and deterministic output
   ordering, so slow model calls never stall grading/flushing of completed tasks and vice versa.
"""
from __future__ import annotations

import contextlib
import math
import threading
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor, wait
from typing import Any, Callable, Iterator, Sequence, TypeVar

T = TypeVar("T")
G = TypeVar("G")

_THROTTLE_STATUSES = frozenset({"rate_limited"})
_SERVER_ERROR_STATUSES = frozenset({"api_error", "transport_error", "timeout"})


class StragglerTimeoutError(TimeoutError):
    """Raised when a model/judge request exceeds its bounded straggler timeout."""

    def __init__(self, timeout_s: float, elapsed_s: float) -> None:
        self.timeout_s = float(timeout_s)
        self.elapsed_s = float(elapsed_s)
        self.status = "timeout"
        super().__init__(f"request exceeded straggler timeout ({self.elapsed_s:.3f}s > {self.timeout_s:.3f}s)")


def _percentile(values: Sequence[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return float(ordered[lo])
    frac = rank - lo
    return float(ordered[lo] + frac * (ordered[hi] - ordered[lo]))


class AdaptiveAIMDController:
    """Thread-safe AIMD concurrency limiter and bounded backoff controller for one endpoint lane."""

    def __init__(
        self,
        max_concurrency: int,
        *,
        min_concurrency: int = 1,
        initial_concurrency: int | None = None,
        decrease_factor: float = 0.5,
        increase_window: int = 2,
        backoff_base_s: float = 0.25,
        backoff_max_s: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if type(max_concurrency) is not int or max_concurrency < 1:
            raise ValueError("max_concurrency must be an integer >= 1")
        if type(min_concurrency) is not int or not 1 <= min_concurrency <= max_concurrency:
            raise ValueError("min_concurrency must be an integer between 1 and max_concurrency")
        if not 0.0 < float(decrease_factor) < 1.0:
            raise ValueError("decrease_factor must be in (0, 1)")
        if type(increase_window) is not int or increase_window < 1:
            raise ValueError("increase_window must be an integer >= 1")
        if float(backoff_base_s) < 0.0 or float(backoff_max_s) < 0.0:
            raise ValueError("backoff delays must be >= 0")

        start_limit = max_concurrency if initial_concurrency is None else int(initial_concurrency)
        if not min_concurrency <= start_limit <= max_concurrency:
            raise ValueError("initial_concurrency must be between min_concurrency and max_concurrency")

        self.max_concurrency = max_concurrency
        self.min_concurrency = min_concurrency
        self.decrease_factor = float(decrease_factor)
        self.increase_window = increase_window
        self.backoff_base_s = float(backoff_base_s)
        self.backoff_max_s = float(backoff_max_s)
        self._clock = clock
        self._sleep = sleep_fn

        self._cond = threading.Condition()
        self._effective_limit = start_limit
        self._in_flight = 0
        self._peak_in_flight = 0
        self._success_streak = 0
        self._consecutive_throttles = 0
        self._cooldown_until = 0.0
        self._stats: dict[str, int] = {
            "successes": 0,
            "throttles": 0,
            "server_errors": 0,
            "cooldown_waits": 0,
        }

    @property
    def effective_limit(self) -> int:
        with self._cond:
            return self._effective_limit

    def stats(self) -> dict[str, Any]:
        with self._cond:
            return {
                **self._stats,
                "effective_limit": self._effective_limit,
                "max_concurrency": self.max_concurrency,
                "min_concurrency": self.min_concurrency,
                "in_flight": self._in_flight,
                "peak_in_flight": self._peak_in_flight,
            }

    @contextlib.contextmanager
    def acquire(self, *, timeout: float | None = None) -> Iterator[int]:
        """Acquire a concurrency permit respecting the live AIMD limit and any active cooldown."""
        deadline = None if timeout is None else (self._clock() + timeout)
        while True:
            sleep_for = 0.0
            with self._cond:
                now = self._clock()
                if now < self._cooldown_until:
                    sleep_for = self._cooldown_until - now
                    if deadline is not None:
                        remaining = deadline - now
                        if remaining <= 0:
                            raise TimeoutError("Timed out waiting for AIMD cooldown")
                        sleep_for = min(sleep_for, remaining)
                    self._stats["cooldown_waits"] += 1
                elif self._in_flight < self._effective_limit:
                    self._in_flight += 1
                    if self._in_flight > self._peak_in_flight:
                        self._peak_in_flight = self._in_flight
                    current_limit = self._effective_limit
                    break
                else:
                    if deadline is not None:
                        remaining = deadline - now
                        if remaining <= 0:
                            raise TimeoutError("Timed out waiting for AIMD concurrency slot")
                        self._cond.wait(timeout=remaining)
                    else:
                        self._cond.wait(timeout=0.05)
                    continue
            if sleep_for > 0:
                self._sleep(sleep_for)
        try:
            yield current_limit
        finally:
            with self._cond:
                self._in_flight -= 1
                self._cond.notify_all()

    def record_success(self, latency_s: float | None = None) -> None:
        del latency_s
        with self._cond:
            self._stats["successes"] += 1
            self._consecutive_throttles = 0
            self._success_streak += 1
            if self._effective_limit < self.max_concurrency and self._success_streak >= self.increase_window:
                self._effective_limit = min(self.max_concurrency, self._effective_limit + 1)
                self._success_streak = 0
                self._cond.notify_all()

    def record_throttle(self, status: str = "rate_limited", *, retry_after_s: float | None = None) -> float:
        """Multiplicatively shrink concurrency and set a bounded cooldown on this lane only."""
        del status
        with self._cond:
            self._stats["throttles"] += 1
            self._success_streak = 0
            self._consecutive_throttles += 1
            shrunk = int(math.floor(self._effective_limit * self.decrease_factor))
            self._effective_limit = max(self.min_concurrency, shrunk)
            if retry_after_s is not None and retry_after_s >= 0:
                delay = min(float(retry_after_s), self.backoff_max_s)
            elif self.backoff_base_s > 0:
                delay = min(self.backoff_base_s * (2 ** (self._consecutive_throttles - 1)), self.backoff_max_s)
            else:
                delay = 0.0
            if delay > 0:
                target = self._clock() + delay
                if target > self._cooldown_until:
                    self._cooldown_until = target
            self._cond.notify_all()
            return delay

    def record_server_error(self, status: str = "api_error") -> None:
        """Gently step down concurrency on transient 5xx / transport errors without hard-freezing."""
        del status
        with self._cond:
            self._stats["server_errors"] += 1
            self._success_streak = 0
            if self._effective_limit > self.min_concurrency:
                self._effective_limit = max(self.min_concurrency, self._effective_limit - 1)
            self._cond.notify_all()


class AdaptiveAIMDRegistry:
    """Manages isolated per-lane ``AdaptiveAIMDController`` instances.

    Throttling on one model/endpoint lane never freezes healthy sibling lanes.
    """

    def __init__(self, default_max_concurrency: int = 4, **controller_kwargs: Any) -> None:
        self._default_max_concurrency = default_max_concurrency
        self._kwargs = dict(controller_kwargs)
        self._lock = threading.Lock()
        self._lanes: dict[str, AdaptiveAIMDController] = {}

    def for_lane(self, lane_id: str, *, max_concurrency: int | None = None) -> AdaptiveAIMDController:
        key = str(lane_id or "default")
        with self._lock:
            ctrl = self._lanes.get(key)
            if ctrl is None:
                ctrl = AdaptiveAIMDController(
                    max_concurrency if max_concurrency is not None else self._default_max_concurrency,
                    **self._kwargs,
                )
                self._lanes[key] = ctrl
            return ctrl

    def stats(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {lane: ctrl.stats() for lane, ctrl in sorted(self._lanes.items())}


class StragglerGuard:
    """Bounded per-request & adaptive tail-latency timeout with optional hedged retry.

    Timeouts free the calling worker immediately (using daemon execution threads so a
    hung network call cannot pin the worker pool) and raise ``StragglerTimeoutError``.
    Callers convert ``StragglerTimeoutError`` to ``status="timeout", passed=None``
    (unscored, retryable on ``--resume`` — NEVER a fake model failure).
    """

    def __init__(
        self,
        *,
        request_timeout_s: float | None = None,
        adaptive_multiplier: float | None = None,
        min_samples: int = 5,
        min_timeout_s: float = 1.0,
        max_timeout_s: float | None = None,
        hedge_after_s: float | None = None,
        max_hedge_rate: float = 0.15,
        window_size: int = 200,
    ) -> None:
        if request_timeout_s is not None and float(request_timeout_s) <= 0:
            raise ValueError("request_timeout_s must be > 0")
        if adaptive_multiplier is not None and float(adaptive_multiplier) <= 0:
            raise ValueError("adaptive_multiplier must be > 0")
        if type(min_samples) is not int or min_samples < 1:
            raise ValueError("min_samples must be an integer >= 1")
        if float(min_timeout_s) <= 0:
            raise ValueError("min_timeout_s must be > 0")
        if max_timeout_s is not None and float(max_timeout_s) < float(min_timeout_s):
            raise ValueError("max_timeout_s must be >= min_timeout_s")
        if hedge_after_s is not None and float(hedge_after_s) <= 0:
            raise ValueError("hedge_after_s must be > 0")
        if not 0.0 <= float(max_hedge_rate) <= 1.0:
            raise ValueError("max_hedge_rate must be in [0, 1]")

        self.request_timeout_s = float(request_timeout_s) if request_timeout_s is not None else None
        self.adaptive_multiplier = float(adaptive_multiplier) if adaptive_multiplier is not None else None
        self.min_samples = min_samples
        self.min_timeout_s = float(min_timeout_s)
        self.max_timeout_s = float(max_timeout_s) if max_timeout_s is not None else None
        self.hedge_after_s = float(hedge_after_s) if hedge_after_s is not None else None
        self.max_hedge_rate = float(max_hedge_rate)

        self._lock = threading.Lock()
        self._latencies: deque[float] = deque(maxlen=window_size)
        self._stats: dict[str, int] = {
            "started": 0,
            "completed": 0,
            "timeouts": 0,
            "errors": 0,
            "hedges_launched": 0,
            "hedge_wins": 0,
        }

    def record_latency(self, latency_s: float) -> None:
        if latency_s >= 0:
            with self._lock:
                self._latencies.append(float(latency_s))

    def effective_timeout_s(self) -> float | None:
        with self._lock:
            samples = list(self._latencies)
        adaptive: float | None = None
        if self.adaptive_multiplier is not None and len(samples) >= self.min_samples:
            p50 = _percentile(samples, 50.0)
            if p50 is not None:
                adaptive = max(self.min_timeout_s, p50 * self.adaptive_multiplier)
                if self.max_timeout_s is not None:
                    adaptive = min(adaptive, self.max_timeout_s)
        if self.request_timeout_s is not None and adaptive is not None:
            return min(self.request_timeout_s, adaptive)
        return self.request_timeout_s if self.request_timeout_s is not None else adaptive

    def _can_launch_hedge(self) -> bool:
        with self._lock:
            if self.max_hedge_rate <= 0.0:
                return False
            started = max(1, self._stats["started"])
            allowed = max(1, int(math.floor(started * self.max_hedge_rate))) if self.max_hedge_rate > 0 else 0
            if self._stats["hedges_launched"] >= allowed:
                return False
            self._stats["hedges_launched"] += 1
            return True

    def stats(self) -> dict[str, Any]:
        with self._lock:
            samples = list(self._latencies)
            base = dict(self._stats)
        return {
            **base,
            "samples": len(samples),
            "p50_s": round(p50, 4) if (p50 := _percentile(samples, 50.0)) is not None else None,
            "p95_s": round(p95, 4) if (p95 := _percentile(samples, 95.0)) is not None else None,
            "effective_timeout_s": round(et, 4) if (et := self.effective_timeout_s()) is not None else None,
        }

    def run(
        self,
        fn: Callable[[], T],
        *,
        timeout_s: float | None = None,
        hedgeable: bool = False,
    ) -> T:
        """Execute ``fn`` under straggler timeout and optional hedged retry protection."""
        with self._lock:
            self._stats["started"] += 1

        eff_timeout = float(timeout_s) if timeout_s is not None else self.effective_timeout_s()
        hedge_after = self.hedge_after_s if (hedgeable and self.hedge_after_s is not None) else None
        if eff_timeout is None and hedge_after is None:
            started = time.monotonic()
            try:
                out = fn()
            except BaseException:
                with self._lock:
                    self._stats["errors"] += 1
                raise
            elapsed = time.monotonic() - started
            with self._lock:
                self._stats["completed"] += 1
                self._latencies.append(elapsed)
            return out

        started = time.monotonic()
        done_event = threading.Event()
        box_lock = threading.Lock()
        state: dict[str, Any] = {"settled": False, "ok": False, "value": None, "error": None, "winner": None, "pending": 0}

        def _launch(label: str) -> None:
            with box_lock:
                state["pending"] += 1

            def _worker() -> None:
                try:
                    val = fn()
                except BaseException as exc:
                    with box_lock:
                        state["pending"] -= 1
                        if not state["settled"]:
                            if state["error"] is None:
                                state["error"] = exc
                            # Settle error immediately if no sibling attempt is still running.
                            if state["pending"] == 0:
                                state["settled"] = True
                                state["ok"] = False
                                done_event.set()
                    return
                with box_lock:
                    state["pending"] -= 1
                    if not state["settled"]:
                        state["settled"] = True
                        state["ok"] = True
                        state["value"] = val
                        state["winner"] = label
                        done_event.set()

            thread = threading.Thread(target=_worker, name=f"dynbench-straggler-{label}", daemon=True)
            thread.start()

        _launch("primary")

        if hedge_after is not None and (eff_timeout is None or hedge_after < eff_timeout):
            if not done_event.wait(timeout=hedge_after):
                if self._can_launch_hedge():
                    _launch("hedge")

        if not done_event.is_set():
            if eff_timeout is None:
                done_event.wait()
            else:
                remaining = eff_timeout - (time.monotonic() - started)
                if remaining > 0:
                    done_event.wait(timeout=remaining)

        elapsed = time.monotonic() - started
        with box_lock:
            settled = state["settled"]
            ok = state["ok"]
            val = state["value"]
            err = state["error"]
            winner = state["winner"]

        if not settled:
            with self._lock:
                self._stats["timeouts"] += 1
            assert eff_timeout is not None
            raise StragglerTimeoutError(eff_timeout, elapsed)

        if not ok:
            with self._lock:
                self._stats["errors"] += 1
            assert err is not None
            raise err

        with self._lock:
            self._stats["completed"] += 1
            self._latencies.append(elapsed)
            if winner == "hedge":
                self._stats["hedge_wins"] += 1
        return val


def _default_timeout_row(item: Any, err: StragglerTimeoutError) -> dict[str, Any]:
    return {
        "status": "timeout",
        "passed": None,
        "timed_out": True,
        "timeout_s": round(err.timeout_s, 3),
        "latency_s": round(err.elapsed_s, 3),
    }


def _default_error_row(item: Any, exc: BaseException) -> dict[str, Any]:
    del item
    status = getattr(exc, "status", None)
    if not isinstance(status, str) or not status:
        status = "model_error"
    return {
        "status": status,
        "passed": None,
        "error": f"{type(exc).__name__}: {exc}"[:300],
    }


class DecoupledEvalPipeline:
    """Two-stage non-blocking Model-Generation -> Grading/Judging pipeline.

    Model generation runs in ``ThreadPoolExecutor(max_workers=model_jobs)`` while
    grading/judging runs in an independent ``ThreadPoolExecutor(max_workers=grade_jobs)``.
    Completed rows flush immediately via ``on_result`` as each item finishes, preventing
    slow model stragglers from stalling grading/flushing of fast completed tasks and
    preventing slow judges/containers from starving model generation workers.
    """

    def __init__(
        self,
        *,
        model_jobs: int = 4,
        grade_jobs: int | None = None,
        aimd: AdaptiveAIMDController | None = None,
        straggler_guard: StragglerGuard | None = None,
        max_pending_grades: int | None = None,
    ) -> None:
        if type(model_jobs) is not int or not 1 <= model_jobs <= 64:
            raise ValueError("model_jobs must be an integer between 1 and 64")
        eff_grade_jobs = model_jobs if grade_jobs is None else grade_jobs
        if type(eff_grade_jobs) is not int or not 1 <= eff_grade_jobs <= 64:
            raise ValueError("grade_jobs must be an integer between 1 and 64")
        if max_pending_grades is not None and (type(max_pending_grades) is not int or max_pending_grades < 1):
            raise ValueError("max_pending_grades must be an integer >= 1")
        self.model_jobs = model_jobs
        self.grade_jobs = eff_grade_jobs
        self.aimd = aimd
        self.straggler_guard = straggler_guard
        self.max_pending_grades = max_pending_grades or max(eff_grade_jobs * 4, model_jobs * 2)
        self.last_stats: dict[str, Any] = {}

    def execute(
        self,
        items: Sequence[T],
        *,
        generate_fn: Callable[[T], G],
        grade_fn: Callable[[T, G], dict[str, Any]],
        on_result: Callable[[int, dict[str, Any]], None] | None = None,
        on_timeout: Callable[[T, StragglerTimeoutError], dict[str, Any]] | None = None,
        on_error: Callable[[T, BaseException], dict[str, Any]] | None = None,
        hedgeable: bool = False,
    ) -> list[dict[str, Any]]:
        """Run all ``items`` through decoupled generation -> grading -> streaming flush.

        Returns final rows in exact original ``items`` order ``[0..N-1]``.
        """
        n = len(items)
        if n == 0:
            self.last_stats = {
                "total_items": 0,
                "model_jobs": self.model_jobs,
                "grade_jobs": self.grade_jobs,
                "wall_s": 0.0,
                "completed": 0,
                "timeouts": 0,
                "errors": 0,
            }
            return []

        t0 = time.monotonic()
        results: dict[int, dict[str, Any]] = {}
        write_lock = threading.Lock()
        stats_lock = threading.Lock()
        pending_grades_sem = threading.BoundedSemaphore(self.max_pending_grades)
        grade_futures: list[Future] = []
        grade_futures_lock = threading.Lock()

        counters: dict[str, Any] = {
            "model_inflight": 0,
            "peak_model_inflight": 0,
            "grade_inflight": 0,
            "peak_grade_inflight": 0,
            "completed": 0,
            "timeouts": 0,
            "errors": 0,
            "flush_times": [],
        }

        timeout_builder = on_timeout or _default_timeout_row
        error_builder = on_error or _default_error_row

        def _emit(idx: int, row: dict[str, Any]) -> None:
            now_s = time.monotonic() - t0
            with write_lock:
                results[idx] = row
                counters["flush_times"].append(now_s)
                if on_result is not None:
                    on_result(idx, row)

        def _grade_worker(idx: int, item: T, gen_output: G) -> None:
            with stats_lock:
                counters["grade_inflight"] += 1
                if counters["grade_inflight"] > counters["peak_grade_inflight"]:
                    counters["peak_grade_inflight"] = counters["grade_inflight"]
            try:
                row = grade_fn(item, gen_output)
                with stats_lock:
                    counters["completed"] += 1
            except Exception as exc:
                row = {
                    "status": "grader_error",
                    "grader_status": "grader_error",
                    "passed": None,
                    "grader_error": f"{type(exc).__name__}: {exc}"[:300],
                }
                with stats_lock:
                    counters["errors"] += 1
            finally:
                with stats_lock:
                    counters["grade_inflight"] -= 1
                pending_grades_sem.release()
            _emit(idx, row)

        def _gen_worker(idx: int, item: T, grade_pool: ThreadPoolExecutor) -> None:
            guard = self.aimd.acquire() if self.aimd is not None else contextlib.nullcontext()
            gen_started = time.monotonic()
            try:
                with guard:
                    with stats_lock:
                        counters["model_inflight"] += 1
                        if counters["model_inflight"] > counters["peak_model_inflight"]:
                            counters["peak_model_inflight"] = counters["model_inflight"]
                    try:
                        if self.straggler_guard is not None:
                            gen_output = self.straggler_guard.run(
                                lambda: generate_fn(item),
                                hedgeable=hedgeable,
                            )
                        else:
                            gen_output = generate_fn(item)
                    finally:
                        with stats_lock:
                            counters["model_inflight"] -= 1
                if self.aimd is not None:
                    self.aimd.record_success(time.monotonic() - gen_started)
            except StragglerTimeoutError as err:
                if self.aimd is not None:
                    self.aimd.record_server_error("timeout")
                with stats_lock:
                    counters["timeouts"] += 1
                row = timeout_builder(item, err)
                # Enforce hard scientific invariant: straggler timeouts are ALWAYS unscored.
                if row.get("passed") is not None:
                    row = {**row, "passed": None, "status": "timeout"}
                _emit(idx, row)
                return
            except Exception as exc:
                status = getattr(exc, "status", None)
                if self.aimd is not None:
                    if status in _THROTTLE_STATUSES:
                        self.aimd.record_throttle(status)
                    elif status in _SERVER_ERROR_STATUSES:
                        self.aimd.record_server_error(status)
                with stats_lock:
                    counters["errors"] += 1
                row = error_builder(item, exc)
                if row.get("passed") is not None:
                    row = {**row, "passed": None}
                _emit(idx, row)
                return

            # Hand off immediately to the decoupled grading pool; model worker is freed right away.
            pending_grades_sem.acquire()
            try:
                fut = grade_pool.submit(_grade_worker, idx, item, gen_output)
            except BaseException:
                pending_grades_sem.release()
                raise
            with grade_futures_lock:
                grade_futures.append(fut)

        with ThreadPoolExecutor(max_workers=self.model_jobs, thread_name_prefix="dynbench-model") as model_pool, \
                ThreadPoolExecutor(max_workers=self.grade_jobs, thread_name_prefix="dynbench-grade") as grade_pool:
            model_futures = [model_pool.submit(_gen_worker, idx, item, grade_pool) for idx, item in enumerate(items)]
            wait(model_futures)
            for mf in model_futures:
                mf.result()
            with grade_futures_lock:
                pending_g = list(grade_futures)
            if pending_g:
                wait(pending_g)
                for gf in pending_g:
                    gf.result()

        wall_s = time.monotonic() - t0
        flush_times = counters["flush_times"]
        self.last_stats = {
            "total_items": n,
            "model_jobs": self.model_jobs,
            "grade_jobs": self.grade_jobs,
            "wall_s": round(wall_s, 4),
            "completed": counters["completed"],
            "timeouts": counters["timeouts"],
            "errors": counters["errors"],
            "peak_model_inflight": counters["peak_model_inflight"],
            "peak_grade_inflight": counters["peak_grade_inflight"],
            "first_flush_s": round(min(flush_times), 4) if flush_times else None,
            "median_flush_s": round(p50, 4) if (p50 := _percentile(flush_times, 50.0)) is not None else None,
        }
        return [results[i] for i in range(n)]


__all__ = [
    "AdaptiveAIMDController",
    "AdaptiveAIMDRegistry",
    "DecoupledEvalPipeline",
    "StragglerGuard",
    "StragglerTimeoutError",
]
