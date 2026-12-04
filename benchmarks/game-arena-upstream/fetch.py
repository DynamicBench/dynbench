"""On-demand upstream fetcher for game-arena-upstream (google-deepmind/game_arena, Apache-2.0, 40 tasks).

Invoked by ``dynbench data pull --select game-arena-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/game-arena-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id game-arena-upstream [--limit N]

Downloads and SHA-256-verifies the pinned upstream Game Arena game adapters and parsers across
all four official deterministic complete-information OpenSpiel games in
``google-deepmind/game_arena@6ddcc7dac06321472f2f22fabdeceab97eebeb73`` (Chess, Connect Four,
Go, Tic-Tac-Toe), and deterministically materializes 40 leak-free live-match tasks into
gitignored ``<out>/tasks.jsonl``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

COMMIT = "6ddcc7dac06321472f2f22fabdeceab97eebeb73"
RAW_BASE = f"https://raw.githubusercontent.com/google-deepmind/game_arena/{COMMIT}"

PINNED_FILES: dict[str, dict[str, str]] = {
    "connect_four_game.py": {
        "url": f"{RAW_BASE}/game_arena/harness/games/connect_four/game.py",
        "sha256": "7cc58dba4494a683cc2842543e0a58796045afe6eaff3d0896d3b0f0bc567bfc",
    },
    "connect_four_parsers.py": {
        "url": f"{RAW_BASE}/game_arena/harness/games/connect_four/parsers.py",
        "sha256": "d24afc59a2db4b6f7e0874a4df1cdc49e55358f4a16f486e5aef23fd073e8680",
    },
    "connect_four_prompts.py": {
        "url": f"{RAW_BASE}/game_arena/harness/games/connect_four/prompt_templates.py",
        "sha256": "d773aacf7a49099e450a05ed33cdc5f5cf72bb07cdb948ad51bd36f1796f096f",
    },
    "chess_game.py": {
        "url": f"{RAW_BASE}/game_arena/harness/games/chess/game.py",
        "sha256": "5ac2051deba9d04401de32e61850f453b9f14e487569e757e7bf756ef0c30a7e",
    },
    "chess_parsers.py": {
        "url": f"{RAW_BASE}/game_arena/harness/games/chess/parsers.py",
        "sha256": "b854a4edd56ebb88da4d5a29f89d587b7127837ad8a0f6600246628909362085",
    },
    "go_game.py": {
        "url": f"{RAW_BASE}/game_arena/harness/games/go/game.py",
        "sha256": "143c3a6ab8748e87641174b0061be196c3af2236766aaa8955e521b7fb915de3",
    },
    "go_parsers.py": {
        "url": f"{RAW_BASE}/game_arena/harness/games/go/parsers.py",
        "sha256": "a59b4b093e8d5112bd907cf1089d38429aa347c0190ddb6d748165b7d1aa50fd",
    },
    "ttt_game.py": {
        "url": f"{RAW_BASE}/game_arena/harness/games/tic_tac_toe/game.py",
        "sha256": "170b80712715abc21e1eb35bee188a071063c5d64509b362eb62c2162bdd92c5",
    },
    "ttt_parsers.py": {
        "url": f"{RAW_BASE}/game_arena/harness/games/tic_tac_toe/parsers.py",
        "sha256": "c5b1dab251a367c0b21402b82a34a8e5b2b5b6a6f3721c5fa564f6ab6573c7c0",
    },
}

EXPECTED_TOTAL_ROWS = 40

# 16 Chess live matches (classic mating nets & endgame checkmate conversions, White & Black)
CHESS_SCENARIOS: list[dict[str, Any]] = [
    {
        "slug": "chess-01-opera-m2",
        "fen": "4kb1r/p2n1ppp/4q3/4p1B1/4P3/1Q6/PPP2PPP/2KR4 w k - 0 1",
        "depth": 2,
        "side": "White",
        "sol": ["Qb8+", "Rd8#"],
        "bad": "Bd2",
    },
    {
        "slug": "chess-02-backrank-deflect",
        "fen": "2r3k1/5ppp/8/8/8/8/4QPPP/4R1K1 w - - 0 1",
        "depth": 2,
        "side": "White",
        "sol": ["Qe8+", "Rxe8#"],
        "bad": "Kf1",
    },
    {
        "slug": "chess-03-smothered-m2",
        "fen": "r4r1k/6pp/7N/8/8/1Q6/6PP/6K1 w - - 0 1",
        "depth": 2,
        "side": "White",
        "sol": ["Qg8+", "Nf7#"],
        "bad": "Kh1",
    },
    {
        "slug": "chess-04-damiano-m2",
        "fen": "5rk1/5p1p/5Pp1/8/8/7Q/6PP/5RK1 w - - 0 1",
        "depth": 2,
        "side": "White",
        "sol": ["Qh6", "Qg7#"],
        "bad": "Kf2",
    },
    {
        "slug": "chess-05-endgame-kr-k",
        "fen": "7k/8/5K2/8/8/8/8/R7 w - - 0 1",
        "depth": 2,
        "side": "White",
        "sol": ["Kf7", "Rh1#"],
        "bad": "Ke5",
    },
    {
        "slug": "chess-06-endgame-krr-k",
        "fen": "4k3/8/8/8/8/8/R7/1R4K1 w - - 0 1",
        "depth": 2,
        "side": "White",
        "sol": ["Ra7", "Rb8#"],
        "bad": "Kf1",
    },
    {
        "slug": "chess-07-endgame-kq-k",
        "fen": "7k/8/5K2/8/8/8/8/3Q4 w - - 0 1",
        "depth": 2,
        "side": "White",
        "sol": ["Qd7", "Qg7#"],
        "bad": "Ke5",
    },
    {
        "slug": "chess-08-black-endgame-kr",
        "fen": "r7/8/8/8/8/5k2/8/7K b - - 0 1",
        "depth": 2,
        "side": "Black",
        "sol": ["Kf2", "Rh8#"],
        "bad": "Ke2",
    },
    {
        "slug": "chess-09-black-backrank-m3",
        "fen": "3r2k1/5ppp/8/8/8/8/2q2PPP/2R1R1K1 b - - 0 1",
        "depth": 2,
        "side": "Black",
        "sol": ["Qd2", "Qxc1+", "Qxe1#"],
        "bad": "Kf8",
    },
    {
        "slug": "chess-10-anastasia-m3",
        "fen": "5r1k/pp3ppp/8/4N3/8/7Q/PPP2PPP/4R1K1 w - - 0 1",
        "depth": 2,
        "side": "White",
        "sol": ["Nxf7+", "Re8+", "Rxf8#"],
        "bad": "Kf1",
    },
    {
        "slug": "chess-11-bodens-m3",
        "fen": "2kr4/ppp5/2n5/8/5B2/2Q5/PPP5/2KR1B2 w - - 0 1",
        "depth": 2,
        "side": "White",
        "sol": ["Qxc6", "Ba6+", "Rxd8#"],
        "bad": "Ba6",
    },
    {
        "slug": "chess-12-promotion-m2",
        "fen": "6rk/5Ppp/8/8/8/8/8/4R1K1 w - - 0 1",
        "depth": 2,
        "side": "White",
        "sol": ["Re8", "fxe8=Q#"],
        "bad": "Kf1",
    },
    {
        "slug": "chess-13-queen-knight-m3",
        "fen": "5rk1/5ppp/4N3/8/8/7Q/5PPP/4R1K1 w - - 0 1",
        "depth": 2,
        "side": "White",
        "sol": ["Ng5", "Qxh7+", "Qh8#"],
        "bad": "Kf1",
    },
    {
        "slug": "chess-14-corner-battery-m3",
        "fen": "6k1/5p1p/6pQ/8/8/8/6PP/5R1K w - - 0 1",
        "depth": 2,
        "side": "White",
        "sol": ["Ra1", "Ra7", "Qg7#"],
        "bad": "Kg1",
    },
    {
        "slug": "chess-15-black-opera-m2",
        "fen": "2kr4/ppp2ppp/1q6/4p3/4P1b1/4Q3/P2N1PPP/4KB1R b K - 0 1",
        "depth": 2,
        "side": "Black",
        "sol": ["Qb1+", "Rd1#"],
        "bad": "Bd1",
    },
    {
        "slug": "chess-16-black-smothered-m2",
        "fen": "6k1/6pp/1q6/8/8/7n/6PP/R4R1K b - - 0 1",
        "depth": 2,
        "side": "Black",
        "sol": ["Qg1+", "Nf2#"],
        "bad": "Kh8",
    },
]

# 12 Connect Four live matches across opponent depths 1, 2, and 3
C4_SCENARIOS: list[dict[str, Any]] = [
    {"slug": "c4-01-empty-d2", "opening": [], "depth": 2, "sol": ["x2", "x3", "x3", "x2", "x3", "x2", "x6", "x6", "x4", "x4", "x5", "x5"]},
    {"slug": "c4-02-empty-d1", "opening": [], "depth": 1, "sol": ["x3", "x3", "x2", "x4", "x5"]},
    {"slug": "c4-03-empty-d3", "opening": [], "depth": 3, "sol": ["x1", "x3", "x3", "x2", "x6", "x5", "x4", "x6"]},
    {"slug": "c4-04-center-left-d2", "opening": [3, 2], "depth": 2, "sol": ["x3", "x3", "x6", "x2", "x4", "x4", "x4", "x3", "x0", "x6", "x6", "x5", "x5"]},
    {"slug": "c4-05-wing-left-d2", "opening": [2, 3], "depth": 2, "sol": ["x3", "x3", "x2", "x3", "x2", "x6", "x6", "x4", "x4", "x5", "x5"]},
    {"slug": "c4-06-wing-right-d2", "opening": [4, 3], "depth": 2, "sol": ["x3", "x3", "x4", "x3", "x4", "x0", "x0", "x2", "x2", "x1", "x1"]},
    {"slug": "c4-07-double-center-d2", "opening": [3, 3, 2, 2], "depth": 2, "sol": ["x4", "x5"]},
    {"slug": "c4-08-split-mid-d2", "opening": [3, 3, 4, 2], "depth": 2, "sol": ["x5", "x3", "x2", "x6", "x3", "x4", "x3", "x4", "x5", "x2", "x2", "x1", "x6", "x6", "x0", "x0", "x1", "x1"]},
    {"slug": "c4-09-tactical-fork-d2", "opening": [3, 3, 2, 4, 4, 2], "depth": 2, "sol": ["x3", "x2", "x2", "x2", "x3", "x0", "x0", "x5", "x5", "x5", "x4", "x6", "x4", "x0", "x0", "x6", "x1"]},
    {"slug": "c4-10-center-stack-d3", "opening": [3, 2, 3, 4], "depth": 3, "sol": ["x3", "x2", "x2", "x3", "x2", "x1", "x1", "x1", "x1", "x4", "x6", "x4", "x6", "x5", "x5"]},
    {"slug": "c4-11-fork-trap-d3", "opening": [3, 3, 2, 4, 3, 2], "depth": 3, "sol": ["x4", "x2", "x4", "x3", "x3", "x2", "x5", "x5", "x5", "x1", "x1", "x0", "x0", "x4", "x6"]},
    {"slug": "c4-12-open-d3", "opening": [3, 4, 2, 3], "depth": 3, "sol": ["x3", "x4", "x2", "x4", "x3", "x3", "x2", "x5", "x5", "x5", "x1", "x1", "x0", "x0", "x4", "x6"]},
]

# 6 Go (5x5) live matches (Game Arena Go notation & Tromp-Taylor area scoring)
GO_SCENARIOS: list[dict[str, Any]] = [
    {"slug": "go-01-empty-5x5", "opening": [], "komi": 1.5, "sol": ["b4", "b2", "d2", "a5", "a3", "c1", "e2", "e3", "d5", "a2", "b1", "pass"]},
    {"slug": "go-02-center-contact", "opening": ["c3", "c2"], "komi": 1.5, "sol": ["b4", "c5", "a3", "c4", "d1", "b2", "c1", "b5", "a4", "b1", "pass"]},
    {"slug": "go-03-crosscut-5x5", "opening": ["c3", "d3", "c4", "d4"], "komi": 1.5, "sol": ["b2", "d5", "a3", "c1", "d1", "e1", "c5", "e5", "e2", "c2", "d4", "pass"]},
    {"slug": "go-04-mirror-corners", "opening": ["b2", "d4"], "komi": 1.5, "sol": ["b4", "d2", "e3", "c1", "a3", "b5", "e4", "c5", "pass"]},
    {"slug": "go-05-atari-capture", "opening": ["c3", "c4", "b4", "d4", "c5", "b3"], "komi": 1.5, "sol": ["a3", "b2", "c1", "d2", "e3", "e4", "e2", "pass"]},
    {"slug": "go-06-territory-endgame", "opening": ["c3", "b3", "c4", "b4", "c2", "b2", "d3", "a3"], "komi": 2.5, "sol": ["d5", "b5", "e2", "a1", "d1", "e5", "d4", "pass"]},
]

# 6 Tic-Tac-Toe live fork matches (Game Arena TicTacToeGameAdapter notation)
TTT_SCENARIOS: list[dict[str, Any]] = [
    {"slug": "ttt-01-empty-edge-opp", "opening": [], "prio": [[0, 1], [1, 0], [1, 2], [2, 1], [1, 1], [0, 0], [0, 2], [2, 0], [2, 2]], "sol": ["x(0,0)", "x(0,2)", "x(1,1)", "x(2,2)"]},
    {"slug": "ttt-02-empty-corner-opp", "opening": [], "prio": [[0, 0], [0, 2], [2, 0], [2, 2], [0, 1], [1, 0], [1, 2], [2, 1], [1, 1]], "sol": ["x(0,0)", "x(0,1)", "x(1,1)", "x(2,2)"]},
    {"slug": "ttt-03-center-edge-fork", "opening": [[1, 1], [0, 1]], "prio": [[0, 0], [0, 2], [2, 0], [2, 2], [1, 0], [1, 2], [2, 1]], "sol": ["x(0,0)", "x(1,0)", "x(2,0)"]},
    {"slug": "ttt-04-corner-edge-fork", "opening": [[0, 0], [1, 2]], "prio": [[1, 1], [0, 2], [2, 0], [2, 2], [0, 1], [1, 0], [2, 1]], "sol": ["x(0,2)", "x(1,1)", "x(2,2)"]},
    {"slug": "ttt-05-opposite-corners", "opening": [[0, 0], [0, 1]], "prio": [[1, 1], [2, 2], [0, 2], [2, 0], [1, 0], [1, 2], [2, 1]], "sol": ["x(1,0)", "x(1,1)", "x(2,2)"]},
    {"slug": "ttt-06-diagonal-trap", "opening": [[2, 2], [1, 0]], "prio": [[1, 1], [0, 0], [0, 2], [2, 0], [0, 1], [1, 2], [2, 1]], "sol": ["x(0,2)", "x(1,1)", "x(2,0)"]},
]


class _NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_p = urllib.parse.urlparse(req.full_url)
        new_p = urllib.parse.urlparse(urllib.parse.urljoin(req.full_url, newurl))
        if old_p.scheme == "https" and new_p.scheme != "https":
            raise RuntimeError(f"refusing HTTPS downgrade redirect to {new_p.scheme}://")
        if new_p.scheme not in ("http", "https"):
            raise RuntimeError(f"refusing redirect to unsupported scheme {new_p.scheme!r}")
        next_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if next_req is not None and (new_p.netloc or "").lower() != (old_p.netloc or "").lower():
            next_req.remove_header("Authorization")
            next_req.remove_header("authorization")
        return next_req


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_bytes_atomic(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _find_cached(raw_dir: Path, filename: str, expected_sha256: str, benchmark_id: str, env: dict[str, str]) -> Path | None:
    repo_root = Path(__file__).resolve().parents[2]
    candidates = [
        raw_dir / filename,
        repo_root / "data" / "benchmarks" / benchmark_id / "raw" / filename,
        repo_root / "data" / "benchmarks" / "_assets" / expected_sha256,
        repo_root / ".local" / "state" / "assets" / expected_sha256,
    ]
    data_override = env.get("DYNBENCH_DATA_DIR")
    if data_override:
        base = Path(data_override).expanduser()
        candidates.extend([base / benchmark_id / "raw" / filename, base / "_assets" / expected_sha256])
    for cand in candidates:
        if cand.is_file() and _sha256_file(cand) == expected_sha256:
            return cand
    return None


def _ensure_file(raw_dir: Path, filename: str, *, benchmark_id: str, env: dict[str, str], proxy: str | None) -> Path:
    spec = PINNED_FILES[filename]
    cached = _find_cached(raw_dir, filename, spec["sha256"], benchmark_id, env)
    if cached is not None:
        return cached
    handlers: list[urllib.request.BaseHandler] = [_NoDowngradeRedirect()]
    if proxy:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(spec["url"], headers={"User-Agent": "DynBench/1.0"})
    raw: bytes | None = None
    last_err: Exception | None = None
    for attempt in range(1, 4):
        try:
            with opener.open(req, timeout=120) as resp:
                raw = resp.read()
            break
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as err:
            last_err = err
            if attempt < 3:
                time.sleep(attempt)
    if raw is None:
        raise RuntimeError(f"failed to fetch {filename} after 3 attempts: {last_err}") from last_err
    digest = _sha256_bytes(raw)
    if digest != spec["sha256"]:
        raise RuntimeError(f"SHA-256 mismatch for {filename}: expected {spec['sha256']}, got {digest}")
    dest = raw_dir / filename
    _write_bytes_atomic(dest, raw)
    return dest


def build_rows(*, limit: int | None = None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    for sc in CHESS_SCENARIOS:
        sol_calls = [{"name": "get_board", "arguments": {}}, {"name": "list_legal_moves", "arguments": {}}] + [
            {"name": "make_move", "arguments": {"move": mv}} for mv in sc["sol"]
        ]
        rows.append({
            "task_id": f"game-arena:{sc['slug']}",
            "payload": {
                "game": "chess",
                "question": (
                    f"Play a live Chess match as {sc['side']} using the Game Arena tools "
                    "(`get_board`, `list_legal_moves`, `make_move`). Call `get_board` and `list_legal_moves` "
                    "to inspect the current FEN position and legal SAN moves, then play legal SAN moves "
                    "against the deterministic engine opponent until you deliver checkmate with zero illegal moves."
                ),
                "environment": {
                    "game": "chess",
                    "fen": sc["fen"],
                    "opponent_depth": sc["depth"],
                },
            },
            "reference": {
                "expected_state": {"won": True},
                "solution_calls": sol_calls,
                "call_controls": [
                    {
                        "name": "non_winning_move",
                        "calls": [{"name": "get_board", "arguments": {}}, {"name": "make_move", "arguments": {"move": sc["bad"]}}],
                        "expected": False,
                    },
                    {
                        "name": "illegal_chess_move",
                        "calls": [{"name": "get_board", "arguments": {}}, {"name": "make_move", "arguments": {"move": "Kz9"}}],
                        "expected": False,
                    },
                ],
            },
        })

    for sc in C4_SCENARIOS:
        sol_calls = [{"name": "get_board", "arguments": {}}, {"name": "list_legal_moves", "arguments": {}}] + [
            {"name": "make_move", "arguments": {"move": mv}} for mv in sc["sol"]
        ]
        rows.append({
            "task_id": f"game-arena:{sc['slug']}",
            "payload": {
                "game": "connect_four",
                "question": (
                    "Play a live Connect Four match (6 rows x 7 columns, connect 4 in a row to win) as Player `x` "
                    "using the Game Arena tools (`get_board`, `list_legal_moves`, `make_move`). Columns are "
                    "0-indexed from left to right (`0` to `6`, OpenSpiel notation `x0`..`x6`). Call `get_board` "
                    "and `list_legal_moves` to inspect the board, then play legal moves against the deterministic "
                    "opponent `o` until you win with zero illegal moves."
                ),
                "environment": {
                    "game": "connect_four",
                    "opening_moves": sc["opening"],
                    "opponent_depth": sc["depth"],
                },
            },
            "reference": {
                "expected_state": {"won": True},
                "solution_calls": sol_calls,
                "call_controls": [
                    {
                        "name": "naive_column_zero_loss",
                        "calls": [{"name": "get_board", "arguments": {}}] + [{"name": "make_move", "arguments": {"move": "x0"}}] * 6,
                        "expected": False,
                    },
                    {
                        "name": "illegal_column_out_of_range",
                        "calls": [{"name": "get_board", "arguments": {}}, {"name": "make_move", "arguments": {"move": "x9"}}],
                        "expected": False,
                    },
                ],
            },
        })

    for sc in GO_SCENARIOS:
        sol_calls = [{"name": "get_board", "arguments": {}}, {"name": "list_legal_moves", "arguments": {}}] + [
            {"name": "make_move", "arguments": {"move": mv}} for mv in sc["sol"]
        ]
        rows.append({
            "task_id": f"game-arena:{sc['slug']}",
            "payload": {
                "game": "go",
                "question": (
                    f"Play a live 5x5 Go match (komi={sc['komi']}, Tromp-Taylor area scoring) as Black (`B`) "
                    "using the Game Arena tools (`get_board`, `list_legal_moves`, `make_move`). Coordinates are "
                    "`a1`..`e5` or `pass`. Call `get_board` and `list_legal_moves` to inspect the board, then "
                    "play legal moves against the deterministic White opponent (`W`) and pass once ahead to finish "
                    "the game with a higher Tromp-Taylor area score and zero illegal moves."
                ),
                "environment": {
                    "game": "go",
                    "board_size": 5,
                    "komi": sc["komi"],
                    "opening_moves": sc["opening"],
                },
            },
            "reference": {
                "expected_state": {"won": True},
                "solution_calls": sol_calls,
                "call_controls": [
                    {
                        "name": "immediate_double_pass_loss",
                        "calls": [
                            {"name": "get_board", "arguments": {}},
                            {"name": "make_move", "arguments": {"move": "pass"}},
                            {"name": "make_move", "arguments": {"move": "pass"}},
                        ],
                        "expected": False,
                    },
                    {
                        "name": "illegal_go_coordinate",
                        "calls": [{"name": "get_board", "arguments": {}}, {"name": "make_move", "arguments": {"move": "z9"}}],
                        "expected": False,
                    },
                ],
            },
        })

    for sc in TTT_SCENARIOS:
        sol_calls = [{"name": "get_board", "arguments": {}}, {"name": "list_legal_moves", "arguments": {}}] + [
            {"name": "make_move", "arguments": {"move": mv}} for mv in sc["sol"]
        ]
        rows.append({
            "task_id": f"game-arena:{sc['slug']}",
            "payload": {
                "game": "tic_tac_toe",
                "question": (
                    "Play a live 3x3 Tic-Tac-Toe match as Player `x` using the Game Arena tools "
                    "(`get_board`, `list_legal_moves`, `make_move`). Moves use zero-based `(row,col)` coordinates "
                    "(e.g. `x(0,0)` or `(0,0)`). Call `get_board` and `list_legal_moves` to inspect the board, then "
                    "play legal moves to create a winning line against the deterministic opponent `o` with zero illegal moves."
                ),
                "environment": {
                    "game": "tic_tac_toe",
                    "opening_moves": sc["opening"],
                    "opp_priority": sc["prio"],
                },
            },
            "reference": {
                "expected_state": {"won": True},
                "solution_calls": sol_calls,
                "call_controls": [
                    {
                        "name": "illegal_ttt_coordinate",
                        "calls": [{"name": "get_board", "arguments": {}}, {"name": "make_move", "arguments": {"move": "(9,9)"}}],
                        "expected": False,
                    },
                ],
            },
        })

    if len(rows) != EXPECTED_TOTAL_ROWS:
        raise RuntimeError(f"expected {EXPECTED_TOTAL_ROWS} Game Arena tasks, got {len(rows)}")
    if limit is not None:
        rows = rows[:limit]
    return rows


def render_jsonl(rows: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(r, separators=(",", ":"), ensure_ascii=False) + "\n" for r in rows)


def materialize(
    raw_dir: Path,
    out_dir: Path,
    *,
    benchmark_id: str = "game-arena-upstream",
    env: dict[str, str],
    proxy: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    for filename in PINNED_FILES:
        _ensure_file(raw_dir, filename, benchmark_id=benchmark_id, env=env, proxy=proxy)
    rows = build_rows(limit=limit)
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_bytes_atomic(target, text.encode("utf-8"))

    by_game: dict[str, int] = {}
    for r in rows:
        g = r["payload"]["game"]
        by_game[g] = by_game.get(g, 0) + 1

    return {
        "rows": len(rows),
        "by_game": by_game,
        "tasks_path": str(target),
        "tasks_sha256": _sha256_bytes(text.encode("utf-8")),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize game-arena-upstream (40 multi-game live matches)")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="game-arena-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    env = {**os.environ}
    proxy = args.proxy or env.get("DYNBENCH_DATA_PROXY") or env.get("HTTPS_PROXY") or env.get("https_proxy")
    summary = materialize(
        args.raw_dir,
        args.out,
        benchmark_id=args.benchmark_id,
        env=env,
        proxy=proxy,
        limit=args.limit,
    )
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
