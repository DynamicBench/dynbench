"""On-demand upstream fetcher for nolima-upstream (NoLiMa 32K, Adobe Research License).

Invoked by ``dynbench data pull --select nolima-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/nolima-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id nolima-upstream [--limit N]

Downloads the pinned HuggingFace commit of ``amodaresi/NoLiMa`` (``needlesets/needle_set.json`` and
all 5 official pre-filtered shuffled books under ``haystack/rand_shuffle/``), verifies every
upstream file's SHA-256 digest, and deterministically builds the 290-task 32K-context evaluation
slice covering all 58 official ``(exp_id, test_id, question_type)`` needle-question pairs across
all 5 official haystacks and all 5 canonical depths (0%, 25%, 50%, 75%, 100%).

Alignment reference: ``adobe-research/NoLiMa@cb14780b249fecf2851127b2101a062c1b2c6430``
(``evaluation/run_config/multi_test_config_book_32K.yaml``, ``evaluation/run_tests.py``,
``data/book_haystack.py``). Pure Python stdlib; bit-for-bit reproducible across platforms.
"""
from __future__ import annotations

import argparse
from bisect import bisect_left
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
import urllib.request

HF_REPO = "amodaresi/NoLiMa"
HF_REVISION = "378115b1f136b6ba78f90f78682bc55f70ec3ddd"
HF_BASE_URL = f"https://huggingface.co/datasets/{HF_REPO}/resolve/{HF_REVISION}"

CONTEXT_LENGTH = 32000
DEPTHS_PERCENT = (0, 25, 50, 75, 100)
BASE_SEED = 42

NEEDLE_SET_PATH = "needlesets/needle_set.json"
HAYSTACK_FILES = (
    "haystack/rand_shuffle/rand_book_1.txt",
    "haystack/rand_shuffle/rand_book_2.txt",
    "haystack/rand_shuffle/rand_book_3.txt",
    "haystack/rand_shuffle/rand_book_4.txt",
    "haystack/rand_shuffle/rand_book_5.txt",
)

PINNED_SHA256: dict[str, str] = {
    "needlesets/needle_set.json": "b197f5633668be11aa5855144716b3009d6246c5fb05a508c37db0d08303aa99",
    "haystack/rand_shuffle/rand_book_1.txt": "1f7bdc697141b888565c851e6c34dbd649aaf580280eae92199561c4f0e93dab",
    "haystack/rand_shuffle/rand_book_2.txt": "e77a1c8c52b31b0cb02b4b78af2e4f662ef7baaf0cfca52d84b33c710e353357",
    "haystack/rand_shuffle/rand_book_3.txt": "3a45fdf98871e0a0e4924037661646b6ec20ecea490e2195fbd7103582782010",
    "haystack/rand_shuffle/rand_book_4.txt": "9cf0ee84b8969c7a6a3b607d241af6b4f4dd4d6ab13ae8464d8cd4787ad5f618",
    "haystack/rand_shuffle/rand_book_5.txt": "0424d75836f692d04c07c14dad362828e89ff69c802c7021774a32ec289a62b9",
}

# Official 10 NoLiMa-Hard (exp_id, test_id, question_type) pairs from needlesets/needle_set_hard.json.
NOLIMA_HARD_KEYS = frozenset(
    {
        ("0401Inv", "T15_C02", "twohop"),
        ("0408", "T01_C02", "twohop"),
        ("0408", "T04_C02", "twohop"),
        ("0408", "T05_C02", "twohop"),
        ("0408Inv", "T04_C02", "twohop"),
        ("0408Inv", "T04_C02", "twohop2"),
        ("0408Inv", "T05_C02", "twohop"),
        ("0408Inv", "T05_C02", "twohop2"),
        ("0409Inv", "T10_C02", "onehop"),
        ("0409Inv", "T04_C02", "onehop"),
    }
)

# Lossless word+punctuation+newline tokenizer (~1.34 tokens/word on English prose, matching o200k_base/cl100k_base).
_TOKEN_RE = re.compile(r"[ \t]*(?:\w+|[^\w\s])|\r?\n|[^\S\n]+")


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


def _download_one(rel_path: str, raw_dir: Path, opener: urllib.request.OpenerDirector) -> Path:
    expected = PINNED_SHA256[rel_path]
    target = raw_dir / rel_path
    if target.is_file() and _sha256_file(target) == expected:
        return target
    url = f"{HF_BASE_URL}/{rel_path}"
    last_err: Exception | None = None
    for attempt in range(5):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "DynBench/1.0"})
            with opener.open(req, timeout=60) as resp:
                data = resp.read()
            actual = _sha256_bytes(data)
            if actual != expected:
                raise RuntimeError(f"sha256 mismatch for {rel_path}: expected {expected}, got {actual}")
            _write_bytes_atomic(target, data)
            return target
        except Exception as exc:
            last_err = exc
            if attempt < 4:
                time.sleep(min(8, 2**attempt))
    raise RuntimeError(f"failed to fetch {url}: {last_err}") from last_err


def fetch_raw_assets(raw_dir: Path, *, proxy: str | None = None) -> None:
    handlers: list[urllib.request.BaseHandler] = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    files = [NEEDLE_SET_PATH, *HAYSTACK_FILES]
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(_download_one, rel, raw_dir, opener) for rel in files]
        for fut in futures:
            fut.result()


class _TokenizedBook:
    """Lossless deterministic tokenization mirroring adobe-research/NoLiMa's BookHaystack."""

    def __init__(self, text: str) -> None:
        self.tokens: list[str] = _TOKEN_RE.findall(text)
        if "".join(self.tokens) != text:
            raise RuntimeError("internal tokenizer invariant failed: lossless roundtrip mismatch")
        self.valid_positions: list[int] = [0] + [i for i, tok in enumerate(self.tokens) if "\n" in tok]

    def place_needle(self, needle: str, *, context_length: int, depth: float) -> str:
        """Insert ``needle`` at a line break near ``depth`` within a ``context_length``-token window.

        Follows ``BookHaystack._generate_w_needle_placement`` (``static_depth=-1, shift=0``).
        """
        threshold = depth * (context_length + 1)
        idx = bisect_left(self.valid_positions, threshold)
        if idx >= len(self.valid_positions):
            raise RuntimeError(f"book too short for context_length={context_length}, depth={depth}")
        pos = self.valid_positions[idx]
        target_offset = int(round(context_length * depth))
        start_pos = pos - target_offset
        end_pos = start_pos + context_length
        if start_pos < 0 or end_pos > len(self.tokens):
            raise RuntimeError(
                f"invalid placement window [{start_pos}, {end_pos}] for book length {len(self.tokens)}"
            )
        pre = "".join(self.tokens[start_pos : pos + 1])
        nl = pre.rfind("\n")
        pre = pre[: max(nl, 0)]
        post = "".join(self.tokens[pos + 1 : end_pos])
        return pre + " " + needle + "\n" + post


def _expand_needle_tests(needle_set: list[dict]) -> list[dict]:
    """Expand ``needle_set.json`` into all 58 official tests, round-robin interleaved across experiments."""
    per_exp: list[list[dict]] = []
    for exp in needle_set:
        exp_id = exp["id"]
        exp_tests: list[dict] = []
        for question_type, question_tpl in exp["questions"].items():
            for test_id, test_cfg in exp["tests"].items():
                needle = str(exp["needle"])
                question = str(question_tpl)
                for arg_no, arg in enumerate(test_cfg["input_args"]):
                    placeholder = "{" + str(arg_no + 1) + "}"
                    if placeholder in question:
                        question = question.replace(placeholder, arg)
                    if placeholder in needle:
                        needle = needle.replace(placeholder, arg)
                exp_tests.append(
                    {
                        "exp_id": exp_id,
                        "test_id": test_id,
                        "question_type": question_type,
                        "test_name": f"{exp_id}_{test_id}_{question_type}",
                        "reasoning_type": exp.get("reasoning_type", ""),
                        "needle_template": needle,
                        "question_template": question,
                        "character_set": list(exp["character_set"]),
                        "is_nolima_hard": (exp_id, test_id, question_type) in NOLIMA_HARD_KEYS,
                    }
                )
        per_exp.append(exp_tests)

    # Round-robin across all 10 experiments so prefix slices (--limit 2 / --limit 10) cover diverse families.
    ordered: list[dict] = []
    max_len = max((len(group) for group in per_exp), default=0)
    for slot in range(max_len):
        for group in per_exp:
            if slot < len(group):
                ordered.append(group[slot])
    return ordered


def _pick_character(character_set: list[str], *, test_name: str, depth_pct: int, book_num: int) -> str:
    key = f"nolima:v1:seed={BASE_SEED}:{test_name}:d{depth_pct}:b{book_num}"
    digest = int.from_bytes(hashlib.sha256(key.encode("utf-8")).digest()[:8], "big")
    return character_set[digest % len(character_set)]


def build_rows(raw_dir: Path, *, benchmark_id: str = "nolima-upstream", limit: int | None = None) -> list[dict]:
    needle_set = json.loads((raw_dir / NEEDLE_SET_PATH).read_text(encoding="utf-8"))
    tests = _expand_needle_tests(needle_set)
    books = [
        (Path(rel).name, _TokenizedBook((raw_dir / rel).read_text(encoding="utf-8")))
        for rel in HAYSTACK_FILES
    ]
    n_books = len(books)
    n_depths = len(DEPTHS_PERCENT)

    rows: list[dict] = []
    for round_idx in range(n_depths):
        for test_idx, test in enumerate(tests):
            depth_pct = DEPTHS_PERCENT[(test_idx + round_idx) % n_depths]
            book_idx = (test_idx * 2 + round_idx) % n_books
            book_name, book = books[book_idx]
            book_num = book_idx + 1

            char = _pick_character(
                test["character_set"],
                test_name=test["test_name"],
                depth_pct=depth_pct,
                book_num=book_num,
            )
            needle = test["needle_template"].replace("{CHAR}", char)
            question = test["question_template"].replace("{CHAR}", char)
            haystack = book.place_needle(needle, context_length=CONTEXT_LENGTH, depth=depth_pct / 100.0)

            rows.append(
                {
                    "task_id": f"nolima:{test['test_name']}_32k_d{depth_pct}_b{book_num}",
                    "benchmark_id": benchmark_id,
                    "source_revision": HF_REVISION,
                    "payload": {
                        "haystack": haystack,
                        "question": question,
                        "metadata": {
                            "exp_id": test["exp_id"],
                            "test_id": test["test_id"],
                            "question_type": test["question_type"],
                            "reasoning_type": test["reasoning_type"],
                            "context_length_tokens": CONTEXT_LENGTH,
                            "depth_percent": depth_pct,
                            "haystack_book": book_name,
                            "is_nolima_hard": test["is_nolima_hard"],
                        },
                    },
                    "reference": {"answer": char},
                }
            )
            if limit is not None and limit > 0 and len(rows) >= limit:
                return rows
    return rows


def render_jsonl(rows: list[dict]) -> str:
    return "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in rows)


def materialize(raw_dir: Path, out_dir: Path, *, benchmark_id: str = "nolima-upstream",
                limit: int | None = None) -> dict:
    rows = build_rows(raw_dir, benchmark_id=benchmark_id, limit=limit)
    if not rows:
        raise RuntimeError(f"no NoLiMa tasks generated from {raw_dir}")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_text_atomic(target, text)
    return {
        "rows": len(rows),
        "tasks_path": str(target),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize nolima-upstream tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="nolima-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    proxy = args.proxy or os.environ.get("DYNBENCH_DATA_PROXY")
    fetch_raw_assets(args.raw_dir, proxy=proxy)
    summary = materialize(args.raw_dir, args.out, benchmark_id=args.benchmark_id, limit=args.limit)
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
