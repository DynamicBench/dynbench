from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from dataclasses import asdict
from pathlib import Path

from ...core.io import digest, file_digest, read_json, write_json
from ...core.models import ProblemRevision


class MMLUProAdapter:
    extractor_version = "mmlu_pro/v1"

    def __init__(self, registry: Path):
        self.source = read_json(registry)
        if self.source["benchmark_id"] != "mmlu_pro" or not re.fullmatch(r"[a-f0-9]{40}", self.source["revision"]):
            raise ValueError("Expected a pinned MMLU-Pro source registry")

    def fetch(self, cache: Path, parquet: Path | None = None) -> Path:
        if parquet is not None:
            path = parquet
        else:
            cache.mkdir(parents=True, exist_ok=True)
            path = cache / f"{self.source['sha256']}.parquet"
            if not path.exists():
                url = f"{self.source['dataset']}/resolve/{self.source['revision']}/{self.source['file']}"
                temp = path.with_suffix(".download")
                try:
                    with urllib.request.urlopen(url, timeout=60) as response, temp.open("wb") as output:
                        total = 0
                        while chunk := response.read(1024 * 1024):
                            total += len(chunk)
                            if total > 32 * 1024 * 1024:
                                raise ValueError("Source exceeds the 32 MiB pilot limit")
                            output.write(chunk)
                    if file_digest(temp) != self.source["sha256"]:
                        raise ValueError("Source SHA256 mismatch")
                    temp.replace(path)
                except (urllib.error.URLError, TimeoutError) as error:
                    raise ValueError("Source download failed; check network/CA configuration or use --parquet with a verified local file") from None
        if file_digest(path) != self.source["sha256"]:
            raise ValueError("Source SHA256 mismatch; refusing to import changed data")
        return path

    def extract(self, path: Path, limit: int, seed: int = 42) -> tuple[list[ProblemRevision], dict]:
        if not 1 <= limit <= 12032:
            raise ValueError("limit must be between 1 and 12032")
        try:
            import pyarrow.parquet as pq
        except ImportError:
            raise ValueError("Install the data extra: pip install -e '.[data]'") from None
        rows = pq.read_table(path).to_pylist()
        groups: dict[str, list[ProblemRevision]] = defaultdict(list)
        seen_ids, seen_contents = set(), set()
        duplicate_count = 0
        for row in rows:
            if row.get("question_id") is None:
                raise ValueError("Missing upstream question_id; row numbers are not stable IDs")
            upstream_id = str(row["question_id"])
            task = ProblemRevision(
                problem_id=f"mmlu_pro:test:{upstream_id}", upstream_id=upstream_id,
                benchmark_id="mmlu_pro", source_revision=self.source["revision"],
                question=row["question"], options=tuple(row["options"]), answer=row["answer"],
                category=row["category"], original_source=row.get("src", "unknown"),
            )
            if row["answer_index"] != ord(task.answer) - 65:
                raise ValueError("Reference answer and answer_index disagree")
            if task.problem_id in seen_ids:
                raise ValueError("Duplicate upstream question ID")
            seen_ids.add(task.problem_id)
            if task.content_hash in seen_contents:
                duplicate_count += 1
                continue
            seen_contents.add(task.content_hash)
            groups[task.category].append(task)
        for tasks in groups.values():
            tasks.sort(key=lambda task: digest({"seed": seed, "id": task.problem_id}))
        # Balanced round robin, independent of the upstream file ordering.
        selected = []
        categories = sorted(groups)
        for offset in range(max(map(len, groups.values()))):
            for category in categories:
                if offset < len(groups[category]) and len(selected) < limit:
                    selected.append(groups[category][offset])
            if len(selected) >= limit:
                break
        return selected, {
            "strategy": "category_round_robin_sha256/v1", "seed": seed, "requested_size": limit,
            "actual_size": len(selected), "upstream_rows": len(rows),
            "exact_duplicate_rows_removed": duplicate_count,
            "category_counts": dict(sorted(Counter(task.category for task in selected).items())),
            "near_duplicate_review": "pending", "diversity_quota_exception": "single-source pilot",
        }

    def import_suite(self, state_dir: Path, limit: int, seed: int, parquet: Path | None = None) -> Path:
        path = self.fetch(state_dir / "cache" / "mmlu_pro", parquet)
        tasks, selection = self.extract(path, limit, seed)
        body = {"schema_version": 1, "source": self.source, "extractor_version": self.extractor_version,
                "selection": selection, "tasks": [asdict(task) for task in tasks]}
        suite = {"snapshot_id": f"mmlu_pro-{digest(body)[:16]}", "content_hash": digest(body), **body}
        destination = state_dir / "suites" / suite["snapshot_id"] / "suite.json"
        write_json(destination, suite, immutable=True)
        return destination


def load_suite(path: Path) -> tuple[dict, list[ProblemRevision]]:
    suite = read_json(path)
    body = {key: value for key, value in suite.items() if key not in {"snapshot_id", "content_hash"}}
    if suite.get("schema_version") != 1 or digest(body) != suite.get("content_hash"):
        raise ValueError("Invalid or modified suite manifest")
    tasks = [ProblemRevision(**{**row, "options": tuple(row["options"])}) for row in suite["tasks"]]
    if not tasks or len({task.problem_id for task in tasks}) != len(tasks):
        raise ValueError("Suite must contain unique tasks")
    return suite, tasks


class PinnedMMLUProSourceAdapter:
    """Bridge the existing importer into the versioned maintenance interface."""
    def __init__(self, registry: Path = Path("registry/benchmarks/mmlu_pro.json")):
        self.registry = registry

    def import_suite(self, state_dir: Path, version, limit: int, seed: int = 42) -> Path:
        adapter = MMLUProAdapter(self.registry)
        if version.benchmark_id != "mmlu_pro" or version.revision != adapter.source["revision"] or version.assets.get("sha256") != adapter.source["sha256"]:
            raise ValueError("MMLU-Pro observation must match the reviewed pinned registry; review new revisions first")
        local = Path(version.assets["local_path"]) if "local_path" in version.assets else None
        return adapter.import_suite(state_dir, limit, seed, local)

