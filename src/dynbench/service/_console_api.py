"""JSON API aggregation, dispatch/runs/plan/overview builders, and routing for ``dynbench console``."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from urllib.parse import unquote

from ..benchmarks import board, feeds, ledgers
from ._console_common import (
    MARKDOWN_LIMIT,
    RUNNING_WINDOW,
    SAFE_NAME,
    STALE_WORKER,
    SUMMARY_LIMIT,
    WORKER_STATES,
    _clip,
    _fmt_rule,
    _iso,
    _mtime,
    _parse_time,
    _pid_alive,
    _read_json,
    describe_event,
    journal_stats,
    scan_log,
    tail_lines,
)

_API_ENDPOINTS = [
    "/api/manifest", "/api/overview", "/api/site/overview?lang=zh|en",
    "/api/benchmarks?lang=zh|en", "/api/benchmarks/index?lang=zh|en", "/api/benchmarks/<id>",
    "/api/benchmarks/<id>/protocol", "/api/benchmarks/<id>/engineering",
    "/api/benchmarks/<id>/tasks",
    "/api/benchmarks/<id>/tasks-browser?bucket=all&q=&page=1&page_size=25",
    "/api/benchmarks/<id>/task/<task_id>",
    "/api/benchmarks/<id>/media?path=...",
    "/api/sota-fail/index",
    "/api/pipeline", "/api/matrix", "/api/leaderboard?lang=zh|en",
    "/api/dispatch", "/api/dispatch/<wave>/<worker>/log?tail=200",
    "/api/dispatch/<wave>/<name>/report", "/api/dispatch/<wave>/<worker>/notes",
    "/api/runs", "/api/plan",
]
_WORKER_SORT_ORDER = {s: i for i, s in enumerate(("running", "certifying", "queued", "blocked", "failed", "done"))}


def _int_param(query: dict, key: str, default: int) -> int:
    try:
        return int((query.get(key) or [str(default)])[0])
    except ValueError:
        return default


def _release_row(r: dict, *, include_frozen: bool = False, scope: str | None = None) -> dict:
    row: dict[str, object] = {"id": r.get("id"), "track": r.get("track")}
    if scope is not None:
        row["scope"] = scope
    row["rule"] = _fmt_rule(r)
    if include_frozen:
        row["frozen"] = r.get("frozen") is True
    row["page"] = r["page"]["slug"] if isinstance(r.get("page"), dict) else r.get("page")
    return row


class _ConsoleApiMixin:
    """Repository, benchmark feeds, dispatch, runs, plan, overview, and JSON route handlers."""

    # ---- repository
    def _loader(self, lang: str):
        plain = board.json_loader(self.root)
        if lang == "zh":
            return plain
        table = (_read_json(self.root / "configs" / "i18n" / f"{lang}.json") or {}).get("strings", {})
        translated = ("configs/inventory.json", "configs/benchmarks/tracker.json")
        return lambda path: board.translate(plain(path), table) if path in translated else plain(path)

    def _git(self, *args: str) -> str:
        try:
            out = subprocess.run(["git", "-C", str(self.root), *args], capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return ""
        return out.stdout if out.returncode == 0 else ""

    def repo(self) -> dict:
        def build():
            log = self._git("log", "-20", "--format=%H%x1f%cI%x1f%an%x1f%s")
            commits = [
                {"sha": p[0][:10], "date": p[1], "author": self._red(p[2]), "subject": self._red(p[3])}
                for line in log.splitlines() if len(p := line.split("\x1f")) == 4
            ]
            return {"branch": self._git("rev-parse", "--abbrev-ref", "HEAD").strip() or None,
                    "head": self._git("rev-parse", "--short=10", "HEAD").strip() or None,
                    "dirty": bool(self._git("status", "--porcelain", "--untracked-files=no").strip()),
                    "commits": commits}
        return self._cached("repo", build)

    # ---- benchmarks
    def benchmarks(self, lang: str = "zh") -> dict:
        lang = lang if lang in ("zh", "en") else "zh"
        return self._cached(f"benchmarks:{lang}", lambda: self._benchmarks(lang))

    def _benchmarks(self, lang: str) -> dict:
        load = self._loader(lang)
        try:
            entries = board.catalog_entries(self.root, load)
            desktop = load("configs/platforms/desktop.json")
            catalog = board.catalog_rows(self.root, load, entries, desktop)
            status = board.benchmark_status(self.root, load, entries, catalog)
            lifecycle = board.lifecycle(load, status)
        except SystemExit as error:  # an invalid tracker: say so instead of failing the whole console
            return {"error": str(error), "status": [], "lifecycle": None, "groups": [], "funnel": [], "matrix": None}
        except (OSError, KeyError, ValueError) as error:
            return {"error": f"{type(error).__name__}: {error}", "status": [], "lifecycle": None, "groups": [],
                    "funnel": [], "matrix": None}
        inventory = load("configs/inventory.json")
        keep = ("id", "name", "status", "catalog", "upstream", "note", "year", "tasks", "tier", "priority")
        groups = [{"id": g.get("id"), "title": g.get("title"), "summary": g.get("summary"),
                   "items": [{k: item.get(k) for k in keep} for item in g.get("items", [])]}
                  for g in inventory.get("benchmarks", [])]
        workers: dict[str, list[dict]] = {}
        for wave in self.dispatch()["waves"]:
            for worker in wave["workers"]:
                for key in {worker.get("benchmark"), worker.get("final_id")} - {None}:
                    workers.setdefault(key, []).append({"wave": wave["wave"], "id": worker["id"], "state": worker["state"],
                                                        "certify": (worker.get("certify") or {}).get("result")})
        return {"status": status, "catalog": catalog, "entries": entries, "lifecycle": lifecycle, "groups": groups,
                "funnel": board.funnel(lifecycle, status), "matrix": self.matrix(), "workers": workers,
                "catalog_entries": len(entries)}

    def benchmarks_index(self, lang: str = "zh") -> dict:
        lang = lang if lang in ("zh", "en") else "zh"

        def build():
            bench = self.benchmarks(lang)
            if bench.get("error"):
                return {
                    "schema": feeds.INDEX_SCHEMA, "lang": lang, "generated_at": _iso(self.clock()),
                    "error": bench["error"], "stages": {}, "access": {}, "new_kinds": {}, "funnel": [],
                    "counts": {"total": 0, "onboarded": 0, "catalog_entries": 0, "certified": 0, "tasks_total": 0,
                               "stages": {}, "levels": [0, 0, 0, 0, 0], "coverage": [0, 0, 0], "dispatch": {}},
                    "items": [],
                }
            caps = _read_json(self.root / "configs" / "capabilities.json") or {}
            led = self.ledgers()
            return feeds.build_benchmarks_index(
                bench["status"], bench["lifecycle"], bench["groups"], bench["funnel"], lang,
                generated_at=_iso(self.clock()) or "", workers=bench.get("workers"), entries=bench.get("entries"),
                capabilities=caps, accel=led["acceleration"], errata=led["errata"], sota=self.public_sota(),
            )

        return self._cached(f"benchmarks_index:{lang}", build)

    # ---- lifecycle data: errata/acceleration ledgers and the maintainer-committed public SOTA snapshot
    def ledgers(self) -> dict:
        """``{acceleration, errata, error}`` from ``configs/benchmarks/*.json``; empty lists when absent or invalid."""
        def build():
            try:
                return {"acceleration": ledgers.load_acceleration(self.root, missing_ok=True),
                        "errata": ledgers.load_errata(self.root, missing_ok=True), "error": None}
            except (OSError, ValueError) as error:  # say so instead of failing the whole console
                return {"acceleration": [], "errata": [], "error": f"{type(error).__name__}: {error}"}

        return self._cached("ledgers", build)

    def public_sota(self) -> dict:
        def build():
            try:
                return feeds.load_public_sota(self.root)
            except (OSError, ValueError) as error:
                empty = feeds.load_public_sota(self.root / "__missing__")
                return {**empty, "error": f"{type(error).__name__}: {error}"}

        return self._cached("public_sota", build)

    def pipeline(self) -> dict:
        """Live twin of ``pipeline.json``."""
        def build():
            bench = self.benchmarks("zh")
            led = self.ledgers()
            cov = _read_json(self.root / "results" / "coverage" / "summary.json")
            return feeds.build_pipeline(
                bench.get("status") or [], self.benchmarks_index("zh").get("items") or [],
                led["acceleration"], led["errata"], self.public_sota(),
                cov if isinstance(cov, dict) else None,
                generated_at=_iso(self.clock()) or "", entries=bench.get("entries"),
            )

        return self._cached("pipeline", build)

    def _benchmark_detail_bundles(self) -> tuple[dict[str, dict], dict[str, dict], dict[str, dict]]:
        def build():
            zh, en = self.benchmarks("zh"), self.benchmarks("en")
            if zh.get("error") or not zh.get("lifecycle"):
                return {}, {}, {}
            caps = _read_json(self.root / "configs" / "capabilities.json") or {}
            led = self.ledgers()
            return feeds.build_benchmark_detail_bundles(
                zh["status"], zh.get("catalog") or [], zh["lifecycle"], en.get("lifecycle") or zh["lifecycle"],
                zh["groups"], en.get("groups") or zh["groups"],
                workers=zh.get("workers"), entries=zh.get("entries"), capabilities=caps,
                accel=led["acceleration"], errata=led["errata"], sota=self.public_sota(),
                generated_at=_iso(self.clock()) or "", repo_head=self.repo().get("head"),
                repo_url=str((_read_json(self.root / "configs" / "inventory.json") or {}).get("repo") or ""),
                root=self.root,
            )

        return self._cached("benchmark_detail_bundles", build)

    def _benchmark_details(self) -> dict[str, dict]:
        return self._benchmark_detail_bundles()[0]

    def _lookup_bundle(self, bid: str, idx: int, missing_label: str) -> dict:
        if not SAFE_NAME.match(bid):
            raise LookupError("bad benchmark id")
        doc = self._benchmark_detail_bundles()[idx].get(bid)
        if doc is None:
            raise LookupError(f"no {missing_label} {bid}")
        return doc

    def benchmark_detail(self, bid: str) -> dict:
        return self._lookup_bundle(bid, 0, "benchmark")

    def benchmark_protocol(self, bid: str) -> dict:
        return self._lookup_bundle(bid, 1, "protocol feed for")

    def benchmark_engineering(self, bid: str) -> dict:
        return self._lookup_bundle(bid, 2, "engineering feed for")

    def sota_fail_index(self) -> dict:
        def build():
            zh, en = self.benchmarks("zh"), self.benchmarks("en")
            return feeds.build_sota_showcase(
                self.public_sota(), zh.get("status") or [], zh.get("catalog") or [],
                zh.get("groups") or [], en.get("groups") or zh.get("groups") or [],
                entries=zh.get("entries"), errata=self.ledgers()["errata"],
                generated_at=_iso(self.clock()) or "",
            )

        return self._cached("sota_fail_index", build)

    def benchmark_tasks(self, bid: str, shard: int = 0) -> dict:
        detail = self.benchmark_detail(bid)
        eng = self._benchmark_detail_bundles()[2].get(bid) or {}
        has_tasks = bool((eng.get("evolution") or {}).get("tasks_file") or (detail.get("evolution") or {}).get("tasks_file"))
        if detail.get("stage") != "onboarded" or not has_tasks:
            raise LookupError(f"no public SOTA tasks for {bid}")
        shards = feeds.build_benchmark_task_index(
            bid, detail.get("entry_ids") or [], self.public_sota(), generated_at=_iso(self.clock()) or "",
        )
        if not shards or shard < 0 or shard >= len(shards):
            raise LookupError(f"no public SOTA tasks for {bid} (shard {shard})")
        return shards[shard]

    def matrix_feed(self) -> dict:
        def build():
            bench = self.benchmarks("zh")
            return feeds.build_matrix(bench.get("status") or [], self.matrix(), generated_at=_iso(self.clock()) or "")

        return self._cached("matrix_feed", build)

    def _static_feed(self, name: str) -> dict | None:
        for base in (self.root / "site" / "dist" / "data", self.root / "site" / "public" / "data"):
            data = _read_json(base / name)
            if isinstance(data, dict):
                return data
        return None

    def leaderboard(self, lang: str = "zh") -> dict:
        lang = lang if lang in ("zh", "en") else "zh"

        def build():
            base = self._static_feed(f"leaderboard.{lang}.json") or {}
            stage_e = next((s for s in self.plan()["stages"] if s.get("id") == "E"), None)
            history = _read_json(self.root / "results" / "history" / "summary.json") or {}
            official = history.get("official_sota_fail") or {}
            published = official.get("status") not in (None, "not_published") if official else bool(base.get("published"))
            inv = _read_json(self.root / "configs" / "inventory.json") or {}
            try:
                inv = self._loader(lang)("configs/inventory.json")
            except (OSError, ValueError):
                pass
            raw_releases = base.get("releases") or [
                _release_row(r) for r in (inv.get("pipeline") or {}).get("releases") or []
                if r.get("scope") != "internal" and r.get("id") != "control"
            ]
            releases = [r for r in raw_releases if r.get("id") != "control" and r.get("scope") != "internal"]
            return {
                **base,
                "schema": feeds.LEADERBOARD_SCHEMA,
                "lang": lang,
                "generated_at": _iso(self.clock()),
                "published": published,
                "entries": base.get("entries") or [],
                "panel": (official.get("panel") or []) if official else (base.get("panel") or []),
                "target": (official.get("target_size") if official and official.get("target_size") is not None else (base.get("target") or 0)),
                "candidates": (history.get("common_failure_count") if history and history.get("common_failure_count") is not None else (base.get("candidates") or 0)),
                "releases": releases,
                "stage_e": [{"id": i["id"], "title": i["title"], "status": i["status"]}
                            for i in (stage_e.get("items") if stage_e else [])],
            }

        return self._cached(f"leaderboard:{lang}", build)

    def site_overview(self, lang: str = "zh") -> dict:
        lang = lang if lang in ("zh", "en") else "zh"

        def build():
            base = dict(self._static_feed(f"overview.{lang}.json") or {})
            bench, plan, ov = self.benchmarks(lang), self.plan(), self.overview()
            status = bench.get("status") or []
            lifecycle = bench.get("lifecycle") or {"stages": {}, "items": [], "counts": {}}
            groups, funnel = bench.get("groups") or [], bench.get("funnel") or []
            board_sum = feeds.build_board_summary(status, lifecycle, groups, funnel, plan["stages"])
            repo = ov.get("repo") or {}
            try:
                inv = self._loader(lang)("configs/inventory.json")
            except (OSError, ValueError):
                inv = {}
            counts = dict(base.get("counts") or {})
            counts.update({
                "catalog_entries": len(status),
                "certified": board_sum["certified"],
                "integrated": board_sum["families"],
                "tracked": board_sum["tracked"],
                "tasks_total": sum(int(r.get("tasks") or 0) for r in status),
            })
            compact_benchmarks = [
                {
                    "id": g.get("id"), "title": g.get("title"),
                    "items": [
                        {
                            "id": b.get("id"), "name": b.get("name"), "status": b.get("status"),
                            "tier": b.get("tier"), "priority": b.get("priority"),
                            "tasks": sum(int(r.get("tasks") or 0) for r in status if r["benchmark_id"] in (b.get("catalog") or [])) or b.get("tasks") or 0,
                        }
                        for b in g.get("items") or []
                    ],
                }
                for g in groups
            ]
            history = _read_json(self.root / "results" / "history" / "summary.json") or {}
            official = history.get("official_sota_fail") or {}
            raw_releases = base.get("releases") or [_release_row(r, include_frozen=True) for r in (inv.get("pipeline") or {}).get("releases") or []]
            public_releases = [r for r in raw_releases if r.get("id") != "control" and r.get("scope") != "internal"]
            internal_suites = base.get("internalSuites") or [
                _release_row(r, include_frozen=True, scope="internal") for r in (inv.get("pipeline") or {}).get("internal_suites") or []
            ]
            repo_url = base.get("repo") or inv.get("repo") or ""
            base.update({
                "schema": feeds.OVERVIEW_SCHEMA, "lang": lang, "generated_at": _iso(self.clock()),
                "repo": repo_url,
                "repo_info": {"url": repo_url, "branch": repo.get("branch"), "head": repo.get("head"), "dirty": repo.get("dirty", False)},
                "counts": counts,
                "sections": base.get("sections") or inv.get("sections") or {"tracks": {"title": "", "summary": ""}, "goals": {"title": "", "summary": ""}},
                "releases": public_releases, "internalSuites": internal_suites,
                "controls": base.get("controls") or {"ok": 0, "total": 0}, "goals": base.get("goals") or [],
                "board": board_sum, "stages": lifecycle.get("stages") or base.get("stages") or {},
                "benchmarks": compact_benchmarks or base.get("benchmarks") or [],
                "hooks": feeds.build_hooks_catalog(
                    bench.get("entries"), _read_json(self.root / "configs" / "capabilities.json") or {}, lang, inv_groups=groups,
                ),
                "activity": ov.get("activity") or base.get("activity") or [],
            })
            if official:
                base["sotaFail"] = {
                    "target": official.get("target_size", 0), "actual": official.get("actual_size", 0),
                    "published": official.get("status") not in (None, "not_published"),
                }
            if "common_failure_count" in history:
                base["candidates"] = history["common_failure_count"]
            if "evolution_events" in history:
                ev = history["evolution_events"]
                base["evolvingEvents"] = len(ev) if isinstance(ev, list) else ev
            return base

        return self._cached(f"site_overview:{lang}", build)

    def manifest(self) -> dict:
        def build():
            idx, repo = self.benchmarks_index("zh"), self.repo()
            inv = _read_json(self.root / "configs" / "inventory.json") or {}
            counts = idx.get("counts") or {}
            sota = self.public_sota()
            details = self._benchmark_details() if sota.get("published") else {}
            engineerings = self._benchmark_detail_bundles()[2] if sota.get("published") else {}
            tasks_index = [
                bid for bid, d in details.items()
                if d.get("stage") == "onboarded"
                and (((engineerings.get(bid) or {}).get("evolution") or {}).get("tasks_file") or (d.get("evolution") or {}).get("tasks_file"))
            ]
            return feeds.build_manifest(
                generated_at=_iso(self.clock()) or "", mode="live",
                repo_info={"url": inv.get("repo") or "", "branch": repo.get("branch"), "head": repo.get("head"), "dirty": repo.get("dirty", False)},
                counts={
                    "benchmarks": counts.get("total", 0), "onboarded": counts.get("onboarded", 0),
                    "catalog_entries": counts.get("catalog_entries", 0), "certified": counts.get("certified", 0),
                    "tasks_total": counts.get("tasks_total", 0),
                    "stages": {f["stage"]: f["count"] for f in idx.get("funnel") or []},
                    "lifecycle": feeds.pipeline_lifecycle_counts(self.pipeline()),
                    "sota_published": bool(sota.get("published")),
                },
                files={
                    "overview.zh": {"path": "/api/site/overview?lang=zh"}, "overview.en": {"path": "/api/site/overview?lang=en"},
                    "benchmarks-index.zh": {"path": "/api/benchmarks/index?lang=zh"}, "benchmarks-index.en": {"path": "/api/benchmarks/index?lang=en"},
                    "matrix": {"path": "/api/matrix"}, "leaderboard.zh": {"path": "/api/leaderboard?lang=zh"},
                    "leaderboard.en": {"path": "/api/leaderboard?lang=en"}, "plan": {"path": "/api/plan"},
                    "pipeline": {"path": "/api/pipeline"}, "sota-fail": {"path": "/api/sota-fail/index"},
                },
                benchmarks_version="live", tasks_index=tasks_index,
            )

        return self._cached("manifest", build)

    def matrix(self) -> dict:
        """benchmark × model pass counts over every run journal (scored rows only count toward the rate)."""
        cells: dict[tuple, dict] = {}
        for run in self.runs()["runs"]:
            for cell in run["cells"]:
                key = (cell["benchmark"], cell["model"])
                into = cells.setdefault(key, {"benchmark": cell["benchmark"], "model": cell["model"], "passed": 0,
                                              "failed": 0, "unscored": 0, "runs": 0})
                for k in ("passed", "failed", "unscored"):
                    into[k] += cell[k]
                into["runs"] += 1
        return {"models": sorted({k[1] for k in cells}), "benchmarks": sorted({k[0] for k in cells}),
                "cells": sorted(cells.values(), key=lambda c: (c["benchmark"], c["model"]))}

    # ---- dispatch
    def dispatch(self) -> dict:
        return self._cached("dispatch", self._dispatch)

    def _dispatch(self) -> dict:
        folder = self.state / "dispatch"
        waves, rounds = [], []
        for path in sorted(p for p in folder.iterdir() if p.is_dir()) if folder.is_dir() else []:
            if not SAFE_NAME.match(path.name):
                continue
            meta = _read_json(path / "wave.json")
            if isinstance(meta, dict):
                waves.append(self._wave(path, meta))
            elif any(path.glob("*.md")):  # an older round; folders without Markdown (briefs/) are not rounds
                rounds.append(self._round(path))
        waves.sort(key=lambda w: (w.get("created_at") or "", w["wave"]), reverse=True)
        rounds.sort(key=lambda r: [int(n) if n.isdigit() else n for n in re.split(r"(\d+)", r["id"])], reverse=True)
        counts = {s: 0 for s in WORKER_STATES}
        for wave in waves:
            for worker in wave["workers"]:
                counts[worker["state"]] = counts.get(worker["state"], 0) + 1
        return {"waves": waves, "rounds": rounds, "counts": counts, "states": list(WORKER_STATES)}

    def _wave(self, path: Path, meta: dict) -> dict:
        now = self.clock()
        listed = [w for key in ("workers", "kind_workers", "research_workers") for w in (meta.get(key) or []) if isinstance(w, str)]
        found = [p.name for p in sorted(path.iterdir()) if p.is_dir() and SAFE_NAME.match(p.name)]
        workers = [self._worker(path / wid, wid, meta, now) for wid in dict.fromkeys(listed + found)]
        workers.sort(key=lambda w: (_WORKER_SORT_ORDER.get(w["state"], 9), w["id"]))
        keep = ("schema", "created_at", "agent", "agent_version", "model", "concurrency", "base")
        started = [w for w in workers if w["started_at"]]
        totals = {
            "workers": len(workers), "started": len(started),
            "sessions": sum((w["continues"] or 0) + 1 for w in started),
            "continues": sum(w["continues"] or 0 for w in workers),
            "turns": sum(w["turns"] or 0 for w in workers), "tool_calls": sum(w["tool_calls"] or 0 for w in workers),
            "elapsed_s": sum(w["elapsed_s"] or 0 for w in workers),
            "commits": sum(len(w["commits"]) for w in workers),
        }
        return {"wave": meta.get("wave") or path.name, "dir": path.name, **{k: meta.get(k) for k in keep},
                "workers": workers, "totals": totals, "harvest": self._harvest(path),
                "counts": {s: sum(1 for w in workers if w["state"] == s) for s in {w["state"] for w in workers}}}

    def _worker(self, path: Path, wid: str, meta: dict, now: float) -> dict:
        raw = _read_json(path / "status.json")
        status = raw if isinstance(raw, dict) else {}
        state = status.get("state") if isinstance(status.get("state"), str) else ("queued" if not raw else "unknown")
        started, finished = _parse_time(status.get("started_at")), _parse_time(status.get("finished_at"))
        updated = _parse_time(status.get("updated_at")) or _mtime(path / "status.json")
        log_name = status.get("log") if isinstance(status.get("log"), str) and SAFE_NAME.match(status["log"]) else "codex.jsonl"
        log = path / log_name
        turns, tool_calls, summary = status.get("turns"), status.get("tool_calls"), status.get("summary")
        if log.is_file() and (turns is None or tool_calls is None or not summary):
            scanned = self._by_file(log, scan_log)
            turns = scanned["turns"] if turns is None else turns
            tool_calls = scanned["tool_calls"] if tool_calls is None else tool_calls
            summary = summary or scanned["last_message"]
        if not summary and (path / "last_message.md").is_file():
            summary = (path / "last_message.md").read_text(encoding="utf-8", errors="replace")
        live = state in ("running", "certifying")
        report_name = status.get("report") if isinstance(status.get("report"), str) and SAFE_NAME.match(status["report"]) else "report.md"
        certify = status.get("certify") if isinstance(status.get("certify"), dict) else {}
        gate = status.get("gate") if isinstance(status.get("gate"), dict) else {}
        commits = [{"sha": str(c.get("sha", ""))[:10], "subject": self._red(str(c.get("subject", "")))}
                   for c in status.get("commits") or [] if isinstance(c, dict)]
        kind_workers = meta.get("kind_workers") or []
        return {
            "id": wid, "kind": status.get("kind") or ("shared-kind" if wid in kind_workers else "benchmark"),
            "benchmark": status.get("benchmark") or (wid if wid not in kind_workers else None),
            "final_id": status.get("final_id"), "branch": status.get("branch"),
            "agent": status.get("agent") or meta.get("agent"), "model": status.get("model") or meta.get("model"),
            "state": state, "started_at": status.get("started_at"), "updated_at": _iso(updated) if updated else None,
            "finished_at": status.get("finished_at"), "exit_code": status.get("exit_code"),
            "elapsed_s": round(((finished or (now if live else updated) or now) - started)) if started else None,
            "stale": bool(live and updated and now - updated > STALE_WORKER),
            "turns": turns, "tool_calls": tool_calls, "commits": commits,
            "certify": {"result": certify.get("result"), "at": certify.get("at")},
            "gate": {"result": gate.get("result")},
            "requests": status.get("requests") if isinstance(status.get("requests"), dict) else {},
            "summary": self._red(_clip(summary or "", SUMMARY_LIMIT)),
            "blocked_on": self._red(status.get("blocked_on") or "") or None,
            "has_log": log.is_file(), "log_bytes": log.stat().st_size if log.is_file() else 0,
            "has_report": (path / report_name).is_file() or (path / "last_message.md").is_file(),
            "continues": status.get("continues") if isinstance(status.get("continues"), int) else None,
            "errors": [self._red(_clip(str(e), 300)) for e in status.get("errors") or []][-3:]
            if isinstance(status.get("errors"), list) else [],
            "alive": _pid_alive(status["pid"]) if live and status.get("pid") else None,
            "has_notes": (path / "worker-notes.md").is_file(),
            "harvested": self._harvested(status.get("harvested")),
        }

    def _harvested(self, value) -> dict | None:
        """``harvested: {at, action, log}`` written by the dispatcher's harvest step, redacted."""
        if not isinstance(value, dict):
            return None
        return {"at": value.get("at"), "action": self._red(str(value.get("action") or "")),
                "log": [self._red(str(x)) for x in value.get("log") or [] if isinstance(x, (str, int, float))]}

    def _harvest(self, path: Path) -> dict | None:
        """``harvest.json`` of a wave ({at, applied, rows: [{id, state, action, log, help_needed}]}), redacted."""
        data = _read_json(path / "harvest.json")
        if not isinstance(data, dict):
            return {"at": None, "applied": None, "rows": [], "markdown_only": True} if (path / "harvest.md").is_file() else None
        rows = []
        for row in data.get("rows") or []:
            if not isinstance(row, dict):
                continue
            rows.append({
                "id": str(row.get("id", "")), "state": row.get("state"),
                "action": self._red(str(row.get("action") or "")),
                "log": [self._red(str(x)) for x in row.get("log") or [] if isinstance(x, (str, int, float))],
                "help_needed": [self._red(str(x)) for x in row.get("help_needed") or [] if isinstance(x, (str, int, float))],
            })
        return {"at": data.get("at"), "applied": data.get("applied"), "rows": rows, "has_markdown": (path / "harvest.md").is_file()}

    def _round(self, path: Path) -> dict:
        files = sorted(p.stem for p in path.glob("*.md") if p.stem not in ("summary", "README") and SAFE_NAME.match(p.stem))
        summary, readme = path / "summary.md", path / "README.md"
        text = summary.read_text(encoding="utf-8", errors="replace") if summary.is_file() else ""
        title = next((l.lstrip("# ").strip() for l in text.splitlines() if l.startswith("#")), path.name)
        return {"id": path.name, "title": self._red(title), "summary": self._red(_clip(text, MARKDOWN_LIMIT)),
                "readme": self._red(_clip(readme.read_text(encoding="utf-8", errors="replace"), 4000)) if readme.is_file() else "",
                "files": files, "updated_at": _iso(max(filter(None, [_mtime(p) for p in path.glob("*.md")]), default=None))}

    def worker_log(self, wave: str, worker: str, tail: int = 200) -> dict:
        if not (SAFE_NAME.match(wave) and SAFE_NAME.match(worker)):
            raise LookupError("bad name")
        dispatch_root = (self.state / "dispatch").resolve()
        folder = (self.state / "dispatch" / wave / worker).resolve()
        if not folder.is_relative_to(dispatch_root) or not folder.is_dir():
            raise LookupError(f"no worker {wave}/{worker}")
        status = _read_json(folder / "status.json") or {}
        name = status.get("log") if isinstance(status.get("log"), str) and SAFE_NAME.match(status.get("log", "")) else "codex.jsonl"
        log = (folder / name).resolve()
        if not log.is_relative_to(dispatch_root):
            raise LookupError("bad log path")
        events = []
        for line in tail_lines(log, max(1, min(int(tail), 2000))):
            if not line.strip():
                continue
            try:
                event = json.loads(line)
                described = describe_event(event) if isinstance(event, dict) else {"type": "raw", "kind": None, "text": line}
            except ValueError:
                described = {"type": "raw", "kind": None, "text": _clip(line, 4000)}
            described["text"] = self._red(described["text"])
            events.append(described)
        return {"wave": wave, "worker": worker, "log": name, "exists": log.is_file(),
                "bytes": log.stat().st_size if log.is_file() else 0, "updated_at": _iso(_mtime(log)), "events": events}

    def notes(self, wave: str, worker: str) -> dict:
        """The worker's ``worker-notes.md`` (the dispatcher copies it from the worktree), redacted."""
        if not (SAFE_NAME.match(wave) and SAFE_NAME.match(worker)):
            raise LookupError("bad name")
        dispatch_root = (self.state / "dispatch").resolve()
        path = (self.state / "dispatch" / wave / worker / "worker-notes.md").resolve()
        if not path.is_relative_to(dispatch_root) or not path.is_file():
            raise LookupError(f"no notes for {wave}/{worker}")
        text = path.read_text(encoding="utf-8", errors="replace")
        return {"wave": wave, "worker": worker, "updated_at": _iso(_mtime(path)), "markdown": self._red(_clip(text, MARKDOWN_LIMIT))}

    def report(self, wave: str, name: str) -> dict:
        if not (SAFE_NAME.match(wave) and SAFE_NAME.match(name)):
            raise LookupError("bad name")
        dispatch_root = (self.state / "dispatch").resolve()
        folder = (self.state / "dispatch" / wave).resolve()
        if not folder.is_relative_to(dispatch_root):
            raise LookupError("bad wave path")
        candidates = [folder / name / "report.md", folder / name / "last_message.md", folder / f"{name}.md"]
        if name == "harvest":
            candidates.insert(0, folder / "harvest.md")
        status = _read_json(folder / name / "status.json") or {}
        if isinstance(status.get("report"), str) and SAFE_NAME.match(status["report"]):
            candidates.insert(0, folder / name / status["report"])
        for path in candidates:
            resolved = path.resolve()
            if resolved.is_relative_to(dispatch_root) and resolved.is_file():
                text = resolved.read_text(encoding="utf-8", errors="replace")
                return {"wave": wave, "name": name, "file": path.name, "markdown": self._red(_clip(text, MARKDOWN_LIMIT))}
        raise LookupError(f"no report for {wave}/{name}")

    # ---- runs
    def runs(self) -> dict:
        return self._cached("runs", self._runs)

    def _runs(self) -> dict:
        now = self.clock()
        runs = []
        service = self.state / "service-runs"
        for folder in sorted(p for p in service.iterdir() if p.is_dir()) if service.is_dir() else []:
            runs.append(self._run(folder.name, "service", folder / "journal.jsonl", folder, now))
        journals = self.state / "journals"
        for path in sorted(journals.glob("*.jsonl")) if journals.is_dir() else []:
            runs.append(self._run(path.stem, "journal", path, None, now))
        runs.sort(key=lambda r: (not r["running"], -(r["_updated"] or 0)))
        for run in runs:
            run.pop("_updated")
        return {"runs": runs, "running": sum(r["running"] for r in runs)}

    def _run(self, run_id: str, source: str, journal: Path, folder: Path | None, now: float) -> dict:
        stats = self._by_file(journal, journal_stats) if journal.is_file() else journal_stats(None)
        request = _read_json(folder / "request.json") if folder else None
        report = folder / "report.json" if folder else None
        log = folder / "log.txt" if folder else None
        pid = (folder / "pid").read_text().strip() if folder and (folder / "pid").is_file() else None
        times = [t for t in (_mtime(journal), _mtime(log) if log else None, _mtime(report) if report else None) if t]
        updated = max(times) if times else None
        starts = [t for t in (_mtime(folder / "request.json") if folder else None, stats["first_seen"]) if t]
        planned = None
        if isinstance(request, dict):
            try:
                planned = (int(request.get("limit") or 0) * len(request.get("benchmarks") or [])
                           * len(request.get("models") or []) * int(request.get("attempts") or 1))
            except (TypeError, ValueError):
                planned = None
        finished = bool(report and report.is_file())
        running = not finished and (_pid_alive(pid) if pid else bool(updated and now - updated < RUNNING_WINDOW))
        if finished:
            state = "finished"
        elif running:
            state = "running"
        elif log and log.is_file() and "Traceback" in "\n".join(tail_lines(log, 40)):
            state = "failed"
        else:
            state = "stopped"
        return {"id": run_id, "source": source, "state": state, "running": running, "planned": planned or None,
                "rows": stats["rows"], "passed": stats["passed"], "failed": stats["failed"], "unscored": stats["unscored"],
                "cache_hits": stats["cache_hits"], "benchmarks": stats["benchmarks"], "models": stats["models"],
                "cells": stats["cells"], "started_at": _iso(min(starts)) if starts else None, "updated_at": _iso(updated),
                "request": {k: request.get(k) for k in ("benchmarks", "models", "limit", "jobs", "cache")}
                if isinstance(request, dict) else None, "_updated": updated}

    # ---- plan
    def plan(self) -> dict:
        def build():
            plan_path = self.root / "docs" / "roadmap" / "product_plan.md"
            status_path = self.root / "docs" / "roadmap" / "implementation_status.md"
            plan = board.parse_plan(plan_path.read_text(encoding="utf-8")) if plan_path.is_file() else {"stages": []}
            for stage in plan["stages"]:
                for item in stage["items"]:
                    for key in ("title", "note", "acceptance"):
                        item[key] = self._red(item[key])
            checklist = board.checklist(status_path.read_text(encoding="utf-8")) if status_path.is_file() \
                else {"sections": [], "done": 0, "todo": 0}
            return {"schema": feeds.PLAN_SCHEMA, "generated_at": _iso(self.clock()), **plan, "checklist": checklist}
        return self._cached("plan", build)

    # ---- overview
    def overview(self) -> dict:
        return self._cached("overview", self._overview)

    def _overview(self) -> dict:
        bench, dispatch, runs, plan, repo = self.benchmarks(), self.dispatch(), self.runs(), self.plan(), self.repo()
        items = [i for s in plan["stages"] for i in s["items"]]
        status = bench.get("status") or []
        lifecycle = bench.get("lifecycle") or {"items": [], "counts": {}}
        queue: dict[str, int] = {}
        for item in lifecycle["items"]:
            key = item["dispatch"].split(":")[0]
            queue[key] = queue.get(key, 0) + 1
        workers = [w for wave in dispatch["waves"] for w in wave["workers"]]
        counts = {
            "tracked": len(lifecycle["items"]) + sum(1 for g in bench.get("groups", []) for i in g["items"] if i.get("status") == "integrated"),
            "catalog_entries": len(status),
            "certified": sum(1 for r in status if r["state"] == "certified"),
            "levels": {str(level): sum(1 for r in status if r["level"] == level) for level in range(5)},
            "coverage": {c: sum(1 for r in status if r["coverage"] == c) for c in ("none", "partial", "full")},
            "queue": queue,
            "workers": {s: sum(1 for w in workers if w["state"] == s) for s in {w["state"] for w in workers}},
            "workers_total": len(workers), "waves": len(dispatch["waves"]), "rounds": len(dispatch["rounds"]),
            "runs": len(runs["runs"]), "runs_running": runs["running"],
            "rows": sum(r["rows"] for r in runs["runs"]),
            "plan": {s: sum(1 for i in items if i["status"] == s) for s in ("done", "usable", "partial", "todo", "skipped")},
            "plan_total": len(items), "checklist": {"done": plan["checklist"]["done"], "todo": plan["checklist"]["todo"]},
        }
        return {"generated_at": _iso(self.clock()), "repo": repo, "counts": counts, "funnel": bench.get("funnel") or [],
                "activity": self._activity(repo, status, dispatch, runs), "error": bench.get("error"),
                "state_dir": bool(self.state.is_dir())}

    def _activity(self, repo: dict, status: list[dict], dispatch: dict, runs: dict) -> list[dict]:
        events = [{"at": c["date"], "type": "commit", "title": c["subject"], "ref": c["sha"]} for c in repo["commits"]]
        events += [{"at": r["certified_at"], "type": "certify", "title": r["benchmark_id"], "ref": r["state"]}
                   for r in status if r.get("certified_at")]
        for wave in dispatch["waves"]:
            for w in wave["workers"]:
                if w.get("finished_at"):
                    events.append({"at": w["finished_at"], "type": "worker", "title": f"{wave['wave']} · {w['id']}", "ref": w["state"]})
                if w.get("started_at"):
                    events.append({"at": w["started_at"], "type": "worker", "title": f"{wave['wave']} · {w['id']}", "ref": "started"})
        for run in runs["runs"]:
            if run.get("updated_at"):
                events.append({"at": run["updated_at"], "type": "run", "title": run["id"], "ref": run["state"]})
        keyed = sorted(((t, e) for e in events if (t := _parse_time(e["at"]))), key=lambda pair: pair[0], reverse=True)
        return [{**e, "at": _iso(t)} for t, e in keyed[:40]]

    # ---- routing
    def route(self, path: str, query: dict) -> tuple[int, object]:
        parts = [unquote(p) for p in path.strip("/").split("/")][1:]  # drop "api"
        first = lambda key, default: (query.get(key) or [default])[0]  # noqa: E731
        try:
            if parts == ["manifest"]:
                return 200, self.manifest()
            if parts == ["overview"]:
                return 200, self.overview()
            if parts == ["site", "overview"]:
                return 200, self.site_overview(first("lang", "zh"))
            if parts == ["benchmarks"]:
                return 200, self.benchmarks(first("lang", "zh"))
            if parts == ["benchmarks", "index"]:
                return 200, self.benchmarks_index(first("lang", "zh"))
            if parts == ["pipeline"]:
                return 200, self.pipeline()
            if parts == ["sota-fail", "index"]:
                return 200, self.sota_fail_index()
            if len(parts) == 2 and parts[0] == "benchmarks":
                return 200, self.benchmark_detail(parts[1])
            if len(parts) == 3 and parts[0] == "benchmarks":
                if parts[2] == "protocol":
                    return 200, self.benchmark_protocol(parts[1])
                if parts[2] == "engineering":
                    return 200, self.benchmark_engineering(parts[1])
                if parts[2] == "tasks":
                    return 200, self.benchmark_tasks(parts[1], shard=_int_param(query, "shard", 0))
                if parts[2] == "tasks-browser":
                    return 200, self.benchmark_tasks_browser(
                        parts[1], bucket=first("bucket", "all"), q=first("q", ""),
                        page=_int_param(query, "page", 1), page_size=_int_param(query, "page_size", 25),
                    )
            if len(parts) >= 4 and parts[0] == "benchmarks" and parts[2] == "task":
                return 200, self.benchmark_task_detail(parts[1], "/".join(parts[3:]), catalog_id=first("catalog_id", "") or None)
            if parts == ["matrix"]:
                return 200, self.matrix_feed()
            if parts == ["leaderboard"]:
                return 200, self.leaderboard(first("lang", "zh"))
            if parts == ["dispatch"]:
                return 200, self.dispatch()
            if len(parts) == 4 and parts[0] == "dispatch":
                if parts[3] == "log":
                    return 200, self.worker_log(parts[1], parts[2], _int_param(query, "tail", 200))
                if parts[3] == "notes":
                    return 200, self.notes(parts[1], parts[2])
                if parts[3] == "report":
                    return 200, self.report(parts[1], parts[2])
            if parts == ["runs"]:
                return 200, self.runs()
            if parts == ["plan"]:
                return 200, self.plan()
            if parts in ([], [""]):
                return 200, {"endpoints": list(_API_ENDPOINTS)}
        except LookupError as error:
            return 404, {"error": str(error)}
        return 404, {"error": f"unknown endpoint /{path.strip('/')}"}
