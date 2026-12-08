"""Unit and equivalence tests for image/site locality scheduling, async prefetching, and disk LRU."""
from __future__ import annotations

import threading
import time
import types
from collections import Counter

import pytest

from dynbench.execution.locality import (
    AsyncImagePrefetcher,
    ImageDiskLRU,
    canonical_locality_key,
    default_locality_key,
    extract_image_refs,
    group_tasks_by_locality,
    order_tasks_by_locality,
    validate_image_ref,
)


def test_group_tasks_preserves_intra_group_order_and_first_seen_order():
    tasks = [
        {"id": "t1", "image": "img/a@sha256:" + "a" * 64},
        {"id": "t2", "image": "img/b@sha256:" + "b" * 64},
        {"id": "t3", "image": "img/a@sha256:" + "a" * 64},
        {"id": "t4", "image": "img/c@sha256:" + "c" * 64},
        {"id": "t5", "image": "img/b@sha256:" + "b" * 64},
        {"id": "t6", "image": "img/a@sha256:" + "a" * 64},
    ]
    groups = group_tasks_by_locality(tasks, key_fn=lambda t: t["image"])
    assert [len(g) for g in groups] == [3, 2, 1]
    assert [[t["id"] for t in g.items] for g in groups] == [
        ["t1", "t3", "t6"],
        ["t2", "t5"],
        ["t4"],
    ]
    flat = order_tasks_by_locality(tasks, key_fn=lambda t: t["image"])
    assert [t["id"] for t in flat] == ["t1", "t3", "t6", "t2", "t5", "t4"]
    assert Counter(t["id"] for t in flat) == Counter(t["id"] for t in tasks)


def test_group_tasks_lpt_heaviest_first_and_deterministic_tie_break():
    tasks = [
        {"id": "small1", "repo": "org/small", "w": 1},
        {"id": "tieA1", "repo": "org/tieA", "w": 5},
        {"id": "heavy1", "repo": "org/heavy", "w": 4},
        {"id": "tieB1", "repo": "org/tieB", "w": 5},
        {"id": "heavy2", "repo": "org/heavy", "w": 6},
    ]
    # By count: heavy (2), small (1), tieA (1), tieB (1) -> ties preserve first_index!
    by_count = group_tasks_by_locality(tasks, key_fn=lambda t: t["repo"], lpt=True)
    assert [g.key for g in by_count] == ["org/heavy", "org/small", "org/tieA", "org/tieB"]

    # By custom weight: heavy (10), tieA (5, idx 1), tieB (5, idx 3), small (1, idx 0)
    by_weight = group_tasks_by_locality(
        tasks, key_fn=lambda t: t["repo"], lpt=True, weight_fn=lambda t: t["w"]
    )
    assert [g.key for g in by_weight] == ["org/heavy", "org/tieA", "org/tieB", "org/small"]
    assert [g.weight for g in by_weight] == [10.0, 5.0, 5.0, 1.0]

    with pytest.raises(ValueError, match="weight"):
        group_tasks_by_locality(tasks, key_fn=lambda t: t["repo"], lpt=True, weight_fn=lambda t: -1.0)


def test_default_locality_key_handles_sites_repos_images_and_runner_tuples():
    # WebArena site canonicalization regardless of list order.
    t_wa1 = {"task_id": "w1", "sites": ["shopping", "gitlab"]}
    t_wa2 = {"task_id": "w2", "sites": ["gitlab", "shopping"]}
    t_wa3 = {"task_id": "w3", "sites": ["reddit"]}
    assert default_locality_key(t_wa1) == default_locality_key(t_wa2) == "sites:gitlab+shopping"
    assert default_locality_key(t_wa3) == "sites:reddit"

    # Runner tuple shape: (kind, entry, record)
    img_a = "swebench/sweb.eval.x86_64.django@sha256:" + "1" * 64
    kind = types.SimpleNamespace(name="swe")
    entry = {"benchmark_id": "swe-bench-verified"}
    rec = types.SimpleNamespace(
        task=types.SimpleNamespace(
            task_id="django__django-1",
            benchmark_id="swe-bench-verified",
            payload={"image": img_a, "repo": "django/django"},
        )
    )
    work_item = (kind, entry, rec)
    assert default_locality_key(work_item) == f"image:{img_a}"
    assert extract_image_refs(work_item) == (img_a,)
    assert canonical_locality_key(None) == "__default__"


def test_async_image_prefetcher_bounded_concurrency_dedup_and_lookahead():
    img1 = "repo/img1@sha256:" + "1" * 64
    img2 = "repo/img2@sha256:" + "2" * 64
    img3 = "repo/img3@sha256:" + "3" * 64
    img_present = "repo/present@sha256:" + "4" * 64

    active = 0
    max_active = 0
    pulled_calls: list[str] = []
    lock = threading.Lock()

    def fake_present(ref: str) -> bool:
        return ref == img_present

    def fake_pull(ref: str, stop_event: threading.Event) -> tuple[bool, str | None]:
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
            pulled_calls.append(ref)
        try:
            time.sleep(0.05)
            return True, None
        finally:
            with lock:
                active -= 1

    groups = group_tasks_by_locality(
        [
            {"id": "1", "image": img_present},
            {"id": "2", "image": img1},
            {"id": "3", "image": img2},
            {"id": "4", "image": img3},
        ],
        key_fn=lambda x: x["image"],
    )

    with AsyncImagePrefetcher(max_inflight=2, image_present_fn=fake_present, pull_fn=fake_pull) as prefetcher:
        assert prefetcher.schedule([img_present, img_present]) == [img_present]
        assert prefetcher.prefetch_next_groups(groups, 0, lookahead=2) == [img1, img2]
        # Duplicate schedule is a no-op.
        assert prefetcher.schedule([img1, img2, img3]) == [img3]
        for ref in (img_present, img1, img2, img3):
            st = prefetcher.wait_for(ref, timeout=5.0)
            assert st is not None
        assert prefetcher.status(img_present).state == "present"
        assert prefetcher.status(img1).state == "pulled"
        assert prefetcher.status(img2).state == "pulled"
        assert prefetcher.status(img3).state == "pulled"
        summary = prefetcher.close(wait=True)

    assert max_active <= 2
    assert sorted(pulled_calls) == sorted([img1, img2, img3])
    assert summary["present"] == 1
    assert summary["pulled"] == 3
    assert all(not t.is_alive() for t in prefetcher._workers)


def test_async_image_prefetcher_abort_cancels_queued_and_interrupts_inflight():
    img1 = "repo/slow1@sha256:" + "a" * 64
    img2 = "repo/slow2@sha256:" + "b" * 64
    img3 = "repo/slow3@sha256:" + "c" * 64
    started_img1 = threading.Event()

    def slow_pull(ref: str, stop_event: threading.Event) -> tuple[bool, str | None]:
        if ref == img1:
            started_img1.set()
        if stop_event.wait(timeout=5.0):
            return False, "aborted"
        return True, None

    prefetcher = AsyncImagePrefetcher(max_inflight=1, image_present_fn=lambda _: False, pull_fn=slow_pull)
    prefetcher.schedule([img1, img2, img3])
    assert started_img1.wait(timeout=2.0)
    t0 = time.monotonic()
    summary = prefetcher.abort(join_timeout=3.0)
    elapsed = time.monotonic() - t0

    assert elapsed < 1.5
    assert summary["aborted"] == 3
    assert all(not t.is_alive() for t in prefetcher._workers)
    # Scheduling after abort is ignored.
    assert prefetcher.schedule(["repo/after@sha256:" + "d" * 64]) == []


def test_validate_image_ref_rejects_option_injection():
    for bad in ("", "   ", "-f", "--all", "img name with spaces", "img;rm -rf /"):
        with pytest.raises(ValueError):
            validate_image_ref(bad)
    good = "ghcr.io/dynamicbench/base@sha256:" + "0" * 64
    assert validate_image_ref(good) == good


def test_image_disk_lru_evicts_oldest_unpinned_and_respects_protected():
    img_base = "repo/base@sha256:" + "0" * 64
    img_a = "repo/a@sha256:" + "a" * 64
    img_b = "repo/b@sha256:" + "b" * 64
    img_c = "repo/c@sha256:" + "c" * 64
    removed: list[str] = []

    lru = ImageDiskLRU(max_bytes=100, protected=[img_base], remove_fn=lambda r: (removed.append(r) or True))
    lru.touch(img_base, 40)
    lru.touch(img_a, 40)
    lru.touch(img_b, 40)
    lru.pin(img_a)  # currently in use
    lru.touch(img_c, 40)
    # Total = 160 > 100; img_base is protected, img_a is pinned -> img_b is evicted first, then img_c
    assert lru.evict_if_needed(dry_run=True) == [img_b, img_c]
    assert removed == []

    # Unpin img_a, touch img_c so img_b (oldest) then img_a (pinned earlier) are evicted.
    lru.unpin(img_a)
    lru.touch(img_c, 40)
    evicted = lru.evict_if_needed()
    assert evicted == [img_b, img_a]
    assert removed == [img_b, img_a]
    assert lru.total_bytes == 80
    assert lru.tracked_images() == [img_base, img_c]


def test_runner_schedules_by_locality_while_preserving_catalog_order(tmp_path, monkeypatch):
    from dynbench.benchmarks import runner
    from dynbench.benchmarks.base import RunContext
    from dynbench.core.config import ModelEndpoint

    img_a = "repo/a@sha256:" + "a" * 64
    img_b = "repo/b@sha256:" + "b" * 64
    img_c = "repo/c@sha256:" + "c" * 64
    records = tuple(
        types.SimpleNamespace(
            task=types.SimpleNamespace(
                task_id=tid,
                benchmark_id="locality-demo",
                source_revision="rev1",
                payload={"image": img},
            ),
            reference={"answer": "ok"},
        )
        for tid, img in (
            ("t1", img_a),
            ("t2", img_b),
            ("t3", img_a),
            ("t4", img_c),
            ("t5", img_b),
            ("t6", img_a),
        )
    )

    executed: list[tuple[str, int]] = []

    class FakeKind:
        name = "fake-locality"
        grader_id = "fake/v1"
        environment = "docker-task"
        interactive = False
        roles: dict = {}

        def load(self, root, entry, limit, *, state_dir=None, auto_pull=False):
            return records[:limit]

        def run_task(self, ctx, entry, record, handle):
            call_idx = len(executed)
            executed.append((record.task.task_id, call_idx))
            return {
                "benchmark_id": entry["benchmark_id"],
                "provenance": entry["provenance"],
                "task_kind": self.name,
                "task_id": record.task.task_id,
                "source_revision": record.task.source_revision,
                "model_config_id": handle.endpoint.config_id,
                "requested_model": handle.endpoint.model_name,
                "model_config_fingerprint": handle.fingerprint,
                "grader": self.grader_id,
                "status": "ok",
                "passed": True,
            }

    from dynbench.benchmarks.base import KINDS

    fake_kind = FakeKind()
    monkeypatch.setitem(KINDS, "fake-locality", fake_kind)

    catalog = {"catalog_id": "test-cat", "benchmarks": []}
    entry = {
        "benchmark_id": "locality-demo",
        "task_kind": "fake-locality",
        "provenance": "ported",
        "default_limit": 6,
    }
    endpoint = ModelEndpoint("m1", "test-model", "openai_compatible", "https://example.invalid/v1", auth="none")

    # 1. Standard batch (jobs=1): execution order groups by image; output preserves catalog order.
    ctx = RunContext(root=tmp_path, state_dir=tmp_path / "state", options={"jobs": 1})
    journal_path = tmp_path / "run.jsonl"
    report = runner.run(ctx, catalog, [entry], [endpoint], limit=6, journal=journal_path, log=lambda _: None)

    assert [tid for tid, _ in executed] == ["t1", "t3", "t6", "t2", "t5", "t4"]
    assert [r["task_id"] for r in report["models"][0]["results"]] == ["t1", "t2", "t3", "t4", "t5", "t6"]

    # 2. Fail-fast multi-attempt batch (stop_on_pass=True, attempts=2): same locality execution & catalog output order.
    executed.clear()
    ctx_ff = RunContext(
        root=tmp_path,
        state_dir=tmp_path / "state2",
        options={"jobs": 1, "attempts": 2, "stop_on_pass": True},
    )
    report_ff = runner.run(ctx_ff, catalog, [entry], [endpoint], limit=6, log=lambda _: None)
    assert [tid for tid, _ in executed] == ["t1", "t3", "t6", "t2", "t5", "t4"]
    assert [r["task_id"] for r in report_ff["models"][0]["results"]] == ["t1", "t2", "t3", "t4", "t5", "t6"]


def test_runner_prefetch_images_runs_ahead_of_group_transition_and_closes_on_error(tmp_path, monkeypatch):
    from dynbench.benchmarks import runner
    from dynbench.benchmarks.base import KINDS, RunContext
    from dynbench.cli.main import parser as cli_parser
    from dynbench.core.config import ModelEndpoint

    # CLI flag parses cleanly.
    parsed = cli_parser().parse_args(["bench", "run", "--models", "m1", "--prefetch-images"])
    assert parsed.prefetch_images is True
    parsed_default = cli_parser().parse_args(["bench", "run", "--models", "m1"])
    assert parsed_default.prefetch_images is False

    img_a = "repo/a@sha256:" + "a" * 64
    img_b = "repo/b@sha256:" + "b" * 64
    img_c = "repo/c@sha256:" + "c" * 64
    records = tuple(
        types.SimpleNamespace(
            task=types.SimpleNamespace(
                task_id=tid,
                benchmark_id="prefetch-demo",
                source_revision="rev1",
                payload={"image": img},
            ),
            reference={"answer": "ok"},
        )
        for tid, img in (
            ("t1", img_a),
            ("t2", img_b),
            ("t3", img_a),
            ("t4", img_c),
            ("t5", img_b),
            ("t6", img_a),
        )
    )

    events: list[str] = []
    ev_lock = threading.Lock()
    img_b_started = threading.Event()
    img_c_started = threading.Event()
    fail_on_task: dict[str, bool] = {"boom": False}
    slow_pull_gate = threading.Event()

    class PrefetchFakeKind:
        name = "fake-prefetch"
        grader_id = "fake/v1"
        environment = "docker-task"
        interactive = False
        roles: dict = {}

        def load(self, root, entry, limit, *, state_dir=None, auto_pull=False):
            return records[:limit]

        def run_task(self, ctx, entry, record, handle):
            tid = record.task.task_id
            with ev_lock:
                events.append(f"run:{tid}")
            if tid == "t1":
                # While group 0 (img_a) runs, group 1 (img_b) must begin prefetching in background.
                assert img_b_started.wait(timeout=3.0), "img_b did not prefetch while group 0 ran"
                # Lookahead=1: img_c must NOT be scheduled yet during group 0.
                assert not img_c_started.is_set(), "img_c prefetched too early (lookahead > 1)"
                if fail_on_task["boom"]:
                    raise ValueError("simulated reference leak during group 0")
            elif tid == "t2":
                # While group 1 (img_b) runs, group 2 (img_c) must prefetch in background.
                assert img_c_started.wait(timeout=3.0), "img_c did not prefetch while group 1 ran"
            return {
                "benchmark_id": entry["benchmark_id"],
                "provenance": entry["provenance"],
                "task_kind": self.name,
                "task_id": tid,
                "source_revision": record.task.source_revision,
                "model_config_id": handle.endpoint.config_id,
                "requested_model": handle.endpoint.model_name,
                "model_config_fingerprint": handle.fingerprint,
                "grader": self.grader_id,
                "status": "ok",
                "passed": True,
            }

    monkeypatch.setitem(KINDS, "fake-prefetch", PrefetchFakeKind())
    catalog = {"catalog_id": "test-cat", "benchmarks": []}
    entry = {
        "benchmark_id": "prefetch-demo",
        "task_kind": "fake-prefetch",
        "provenance": "ported",
        "default_limit": 6,
    }
    endpoint = ModelEndpoint("m1", "test-model", "openai_compatible", "https://example.invalid/v1", auth="none")

    created: list[AsyncImagePrefetcher] = []

    def make_prefetcher(*, max_inflight: int = 1) -> AsyncImagePrefetcher:
        assert max_inflight == 1

        def fake_pull(ref: str, stop_event: threading.Event) -> tuple[bool, str | None]:
            with ev_lock:
                events.append(f"pull_start:{ref}")
            if ref == img_b:
                img_b_started.set()
                if fail_on_task["boom"]:
                    if stop_event.wait(timeout=5.0):
                        return False, "aborted"
            elif ref == img_c:
                img_c_started.set()
            if slow_pull_gate.is_set():
                stop_event.wait(timeout=0.05)
            with ev_lock:
                events.append(f"pull_done:{ref}")
            return True, None

        pf = AsyncImagePrefetcher(
            max_inflight=max_inflight,
            image_present_fn=lambda _: False,
            pull_fn=fake_pull,
        )
        created.append(pf)
        return pf

    # 1. Normal run with DYNBENCH_PREFETCH_IMAGES=1 env var: prefetches ahead of group transitions and closes cleanly.
    monkeypatch.setenv("DYNBENCH_PREFETCH_IMAGES", "1")
    ctx = RunContext(
        root=tmp_path,
        state_dir=tmp_path / "state_pf",
        options={"jobs": 1, "image_prefetcher_factory": make_prefetcher},
    )
    report = runner.run(ctx, catalog, [entry], [endpoint], limit=6, log=lambda _: None)
    assert report.get("prefetch_images") is True
    assert [r["task_id"] for r in report["models"][0]["results"]] == ["t1", "t2", "t3", "t4", "t5", "t6"]
    assert len(created) == 1
    assert created[0].status(img_b).state == "pulled"
    assert created[0].status(img_c).state == "pulled"
    assert events.index(f"pull_start:{img_b}") < events.index("run:t2")
    assert events.index(f"pull_start:{img_c}") < events.index("run:t4")
    assert all(not w.is_alive() for w in created[0]._workers)

    # 2. Fail-fast path (stop_on_pass=True, attempts=2) also prefetches ahead and closes cleanly.
    events.clear()
    img_b_started.clear()
    img_c_started.clear()
    created.clear()
    monkeypatch.delenv("DYNBENCH_PREFETCH_IMAGES", raising=False)
    ctx_ff = RunContext(
        root=tmp_path,
        state_dir=tmp_path / "state_pf_ff",
        options={
            "jobs": 2,
            "attempts": 2,
            "stop_on_pass": True,
            "prefetch_images": True,
            "image_prefetcher_factory": make_prefetcher,
        },
    )
    report_ff = runner.run(ctx_ff, catalog, [entry], [endpoint], limit=6, log=lambda _: None)
    assert [r["task_id"] for r in report_ff["models"][0]["results"]] == ["t1", "t2", "t3", "t4", "t5", "t6"]
    assert len(created) == 1
    assert all(not w.is_alive() for w in created[0]._workers)

    # 3. Error path: prefetcher is guaranteed to abort/close cleanly in finally with zero lingering threads.
    events.clear()
    img_b_started.clear()
    img_c_started.clear()
    created.clear()
    fail_on_task["boom"] = True
    ctx_err = RunContext(
        root=tmp_path,
        state_dir=tmp_path / "state_pf_err",
        options={"jobs": 1, "prefetch_images": True, "image_prefetcher_factory": make_prefetcher},
    )
    with pytest.raises(ValueError, match="simulated reference leak"):
        runner.run(ctx_err, catalog, [entry], [endpoint], limit=6, log=lambda _: None)
    assert len(created) == 1
    assert created[0].status(img_b).state == "aborted"
    assert all(not w.is_alive() for w in created[0]._workers)

    # 4. Single-image batch does not spawn a prefetcher at all.
    created.clear()
    fail_on_task["boom"] = False
    ctx_single = RunContext(
        root=tmp_path,
        state_dir=tmp_path / "state_pf_single",
        options={"jobs": 1, "prefetch_images": True, "image_prefetcher_factory": make_prefetcher},
    )
    runner.run(ctx_single, catalog, [entry], [endpoint], limit=1, log=lambda _: None)
    assert created == []
