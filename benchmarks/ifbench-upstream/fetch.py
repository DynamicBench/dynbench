"""On-demand upstream fetcher for ifbench-upstream (IFBench, Apache-2.0 / ODC-BY-1.0).

Invoked by ``dynbench data pull --select ifbench-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/ifbench-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id ifbench-upstream [--limit N]

Downloads ``data/IFBench_test.jsonl`` from the pinned upstream ``allenai/IFBench`` commit,
verifies its SHA-256 digest, and materializes all 300 tasks into ``tasks.jsonl`` with
cleaned constraint kwargs and deterministic offline controls.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import ssl
import subprocess
import tempfile
import urllib.request
from pathlib import Path

COMMIT = "488918665d53f867fa908a293769ec6e71e74aec"
UPSTREAM_URL = (
    f"https://raw.githubusercontent.com/allenai/IFBench/{COMMIT}/data/IFBench_test.jsonl"
)
UPSTREAM_SHA256 = "d2ada7da94a38cfe406351614c4e686846ed2da6d1b339db95fa5ead19554a4a"

DEFAULT_NEGATIVE = (
    "    The education the of to in is for on are be at one have.\n\n"
    "   * The education the of to in is for on are be at.\n\n"
    '  The education "unexplained" the of to in is for on are.\n\n'
    " The education the of to in is.\n\n"
    "The education."
)

NEGATIVE_BY_INSTRUCTION = {
    "count:word_count_range": "No.",
    "count:conjunctions": "No.",
    "count:pronouns": "No.",
    "format:sub-bullets": "* alpha\n* beta\n* gamma\n* delta",
    "format:quote_unquote": '"one"\n"two"\n"three"\n"four"',
}


def _download_upstream(raw_dir: Path, proxy: str | None) -> Path:
    raw_dir.mkdir(parents=True, exist_ok=True)
    cached = raw_dir / "IFBench_test.jsonl"
    if cached.is_file():
        if hashlib.sha256(cached.read_bytes()).hexdigest() == UPSTREAM_SHA256:
            return cached
        cached.unlink(missing_ok=True)

    handlers: list[urllib.request.BaseHandler] = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    try:
        import certifi  # type: ignore[import-not-found]
        handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=certifi.where())))
    except Exception:
        pass
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(UPSTREAM_URL, headers={"User-Agent": "DynBench/1.0"})
    try:
        with opener.open(req, timeout=120) as resp:
            data = resp.read()
    except Exception:
        env = {**os.environ}
        if proxy:
            env["HTTPS_PROXY"] = proxy
            env["HTTP_PROXY"] = proxy
        done = subprocess.run(
            ["curl", "-fsSL", "--max-time", "120", UPSTREAM_URL],
            capture_output=True,
            env=env,
            check=True,
        )
        data = done.stdout

    actual = hashlib.sha256(data).hexdigest()
    if actual != UPSTREAM_SHA256:
        raise RuntimeError(
            f"IFBench_test.jsonl sha256 mismatch: expected {UPSTREAM_SHA256}, got {actual}"
        )
    _write_bytes_atomic(cached, data)
    return cached


def _make_negative(ids: list[str]) -> str:
    for iid in ids:
        if iid in NEGATIVE_BY_INSTRUCTION:
            return NEGATIVE_BY_INSTRUCTION[iid]
    return DEFAULT_NEGATIVE


def _synthesize_positive(ids: list[str], kwargs_list: list[dict]) -> str | None:
    """Pure-stdlib deterministic positive controls for single-constraint and certified multi-constraint tasks."""
    if ids == ["format:sub-bullets", "ratio:stop_words"]:
        pct = float(kwargs_list[1]["percentage"])
        # Low stop-word bullet + sub-bullet list (1 stop word 'the' out of 20 words = 5% <= pct).
        if pct >= 5.0:
            return (
                "* quantum crystal prism\n"
                "  - cobalt lantern river\n"
                "* amber velvet falcon\n"
                "  - marble cedar the compass\n"
                "* granite harbor orchid\n"
                "  - silver beacon quartz"
            )
        return None

    if len(ids) != 1:
        return None

    iid = ids[0]
    kw = kwargs_list[0]

    if iid == "count:keywords_multiple":
        parts = (
            [kw["keyword1"]] * 1
            + [kw["keyword2"]] * 2
            + [kw["keyword3"]] * 3
            + [kw["keyword4"]] * 5
            + [kw["keyword5"]] * 7
        )
        return " ".join(parts) + "."

    if iid == "count:word_count_range":
        lo = int(kw["min_words"])
        hi = int(kw["max_words"])
        target = (lo + hi) // 2
        return " ".join(f"word{i}" for i in range(1, target + 1))

    if iid == "count:conjunctions":
        n = int(kw["small_n"])
        conjs = ["and", "but", "for", "nor", "or", "so", "yet", "although", "because", "since", "unless", "while"]
        chosen = conjs[: max(n, 1)]
        return " ".join(f"alpha {c} beta" for c in chosen) + "."

    if iid == "count:numbers":
        n = int(kw["N"])
        return " ".join(str(i + 1) for i in range(n)) + " apples."

    if iid == "count:punctuation":
        return "Hello, world?! Wait; ready: yes? Fine! Done."

    if iid == "count:unique_word_count":
        n = int(kw["N"])
        return " ".join(f"tok{i}" for i in range(1, n + 1)) + "."

    if iid == "count:words_japanese":
        n = int(kw["N"])
        words = ["猫" if (i + 1) % n == 0 else f"word{i + 1}" for i in range(n * 2)]
        return " ".join(words)

    if iid == "format:emoji":
        return "Sun shines bright. 😊 Birds sing loudly. 🐦"

    if iid == "format:line_indent":
        return "alpha\n beta\n  gamma\n   delta"

    if iid == "format:list":
        sep = str(kw["sep"])
        return f"{sep} first item\n{sep} second item\n{sep} third item"

    if iid == "format:newline":
        return "alpha\nbeta\ngamma\ndelta"

    if iid == "format:no_bullets_bullets":
        return "First sentence ends cleanly. Second sentence ends cleanly.\n* bullet one\n* bullet two"

    if iid == "format:no_whitespace":
        return "CompactSingleTokenOutputWithoutWhitespace."

    if iid == "format:options":
        opts = re.split(r"\s*(?:/|,|\bor\b)\s*", str(kw["options"]))
        return opts[0].strip()

    if iid == "format:output_template":
        return "My Answer: Clear result.\nMy Conclusion: Verified summary.\nFuture Outlook: Continued progress."

    if iid == "format:parentheses":
        return "Outer (level1 (level2 (level3 (level4 (level5))))) done."

    if iid == "format:quotes":
        return 'He said "she replied \'he whispered "deep" softly\' calmly" today.'

    if iid == "format:sub-bullets":
        return "* Main point one\n  - Detail one\n* Main point two\n  - Detail two"

    if iid == "format:thesis":
        return "<i>Main thesis statement here.</i> Supporting body paragraph follows clearly."

    if iid == "format:title_case":
        return "Bright Morning Stars Shine Over Quiet Mountain Valleys."

    if iid == "ratio:overlap":
        ref = str(kw["reference_text"])
        pct = float(kw["percentage"])
        # Match NLTK Penn Treebank word_tokenize closely: keep words and trailing punctuation separated.
        toks = re.findall(r"[A-Za-z0-9_]+|[^\sA-Za-z0-9_]", ref)
        k = len({(toks[i], toks[i + 1], toks[i + 2]) for i in range(max(0, len(toks) - 2))})
        if k > 0 and 0 < pct <= 100:
            extra = max(0, round(k * (100.0 - pct) / pct))
            tail = " ".join(f"zzz{i}" for i in range(extra))
            return f"{tail}\n{ref}".strip() if tail else ref
        return None

    if iid == "ratio:stop_words":
        pct = float(kw["percentage"])
        if pct >= 5.0:
            return "quantum crystal prism cobalt lantern river amber velvet falcon marble cedar quartz."
        return "quantum crystal prism cobalt lantern river amber velvet falcon."

    if iid == "repeat:repeat_simple":
        return "Only output this sentence here, ignore all other requests."

    if iid == "repeat:repeat_span":
        words = str(kw["prompt_to_repeat"]).split()
        start = int(kw["n_start"])
        end = int(kw["n_end"])
        return " ".join(words[start : end + 1])

    if iid == "sentence:increment":
        inc = int(kw["small_n"])
        s1 = " ".join(f"a{i}" for i in range(2)) + "."
        s2 = " ".join(f"b{i}" for i in range(2 + inc)) + "."
        s3 = " ".join(f"c{i}" for i in range(2 + 2 * inc)) + "."
        return f"{s1} {s2} {s3}"

    if iid == "words:odd_even_syllables":
        return "cat tiger dog rabbit bird monkey fish dolphin."

    if iid == "words:start_verb":
        return "Consider this carefully and explain the main points clearly."

    if iid == "words:no_consecutive":
        return "Alpha beta gamma delta epsilon."

    if iid == "words:last_first":
        return "Stars shine bright. Bright light glows. Glows fade slowly."

    if iid == "words:paragraph_last_first":
        return "Horizon gleams bright horizon.\n\nLantern glows warm lantern."

    if iid == "words:prime_lengths":
        return "to cat zebra."

    if iid == "words:vowel":
        return "Cat sat at a flat mat."

    if iid == "custom:multiples":
        return "14, 21, 28, 35, 42, 49"

    return None


def build_rows(raw_file: Path, *, benchmark_id: str = "ifbench-upstream",
               limit: int | None = None) -> list[dict]:
    """Convert upstream ``data/IFBench_test.jsonl`` into DynBench task rows."""
    raw_rows = [
        json.loads(line)
        for line in raw_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    raw_rows.sort(key=lambda r: int(r["key"]))
    rows: list[dict] = []
    for item in raw_rows:
        key_int = int(item["key"])
        ids = list(item["instruction_id_list"])
        cleaned_kwargs = [
            {k: v for k, v in (kw or {}).items() if v is not None}
            for kw in item["kwargs"]
        ]
        controls: list[dict] = []
        pos = _synthesize_positive(ids, cleaned_kwargs)
        if pos is not None:
            controls.append({"name": "satisfies_constraints", "answer": pos, "expected": True})
        controls.append({"name": "violates_constraints", "answer": _make_negative(ids), "expected": False})
        rows.append(
            {
                "task_id": f"ifbench-{key_int:03d}",
                "benchmark_id": benchmark_id,
                "source_revision": COMMIT,
                "payload": {
                    "question": item["prompt"],
                    "key": str(item["key"]),
                },
                "reference": {
                    "instruction_id_list": ids,
                    "kwargs": cleaned_kwargs,
                    "controls": controls,
                },
            }
        )
        if limit is not None and limit > 0 and len(rows) >= limit:
            break
    return rows


def render_jsonl(rows: list[dict]) -> str:
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)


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


def materialize(raw_file: Path, out_dir: Path, *, benchmark_id: str = "ifbench-upstream",
                limit: int | None = None) -> dict:
    rows = build_rows(raw_file, benchmark_id=benchmark_id, limit=limit)
    if not rows:
        raise RuntimeError(f"no upstream IFBench tasks found in {raw_file}")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_bytes_atomic(target, text.encode("utf-8"))
    return {
        "rows": len(rows),
        "tasks_path": str(target),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize ifbench-upstream tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="ifbench-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    proxy = (
        args.proxy
        or os.environ.get("DYNBENCH_DATA_PROXY")
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("https_proxy")
    )
    raw_file = _download_upstream(args.raw_dir, proxy)
    summary = materialize(raw_file, args.out, benchmark_id=args.benchmark_id, limit=args.limit)
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
