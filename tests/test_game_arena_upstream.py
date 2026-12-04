"""Unit tests for game-arena-upstream (40 multi-game live matches, pointer-only, zero-leak)."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENTRY_PATH = ROOT / "configs" / "benchmarks" / "entries" / "game-arena-upstream.json"
SOURCE_PATH = ROOT / "benchmarks" / "game-arena-upstream" / "source.json"
FETCH_PATH = ROOT / "benchmarks" / "game-arena-upstream" / "fetch.py"
ENV_PATH = ROOT / "benchmarks" / "game-arena-upstream" / "env.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_game_arena_entry_and_source_pins():
    entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))
    source = json.loads(SOURCE_PATH.read_text(encoding="utf-8"))
    cat = entry["catalog"]

    assert cat["benchmark_id"] == "game-arena-upstream"
    assert cat["task_kind"] == "composed"
    assert "t0-probe" not in cat["tags"]
    assert cat["tasks"] == "data/benchmarks/game-arena-upstream/tasks.jsonl"
    assert not (ROOT / "benchmarks" / "game-arena-upstream" / "tasks.jsonl").exists()

    assert cat["data_recipe"]["script"] == "benchmarks/game-arena-upstream/fetch.py"
    assert cat["data_recipe"]["sha256"] == source["data_recipe"]["sha256"] == source["tasks_sha256"]
    assert cat["composition"]["interaction"]["environment"]["sha256"] == _sha256(ENV_PATH)
    assert source["tasks_count"] == 40
    assert source["by_game"] == {"chess": 16, "connect_four": 12, "go": 6, "tic_tac_toe": 6}


def test_game_arena_fetch_build_rows_and_zero_leak():
    fetch = _load_module("game_arena_fetch", FETCH_PATH)
    rows = fetch.build_rows()
    assert len(rows) == 40
    ids = [r["task_id"] for r in rows]
    assert len(set(ids)) == 40

    by_game: dict[str, int] = {}
    for row in rows:
        game = row["payload"]["game"]
        by_game[game] = by_game.get(game, 0) + 1
        assert "reference" not in row["payload"]
        assert row["reference"]["expected_state"] == {"won": True}
        assert len(row["reference"]["solution_calls"]) >= 4
        assert len(row["reference"]["call_controls"]) >= 1
    assert by_game == {"chess": 16, "connect_four": 12, "go": 6, "tic_tac_toe": 6}

    entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))
    for tid in entry["catalog"]["certify_tasks"]:
        assert tid in ids


def test_game_arena_non_chess_envs_replay_locally():
    """Verify Connect Four, Go 5x5, and Tic-Tac-Toe positive/negative controls directly in Python."""
    fetch = _load_module("game_arena_fetch", FETCH_PATH)
    env_mod = _load_module("game_arena_env", ENV_PATH)

    dummy_assets = {k: v for k, v in env_mod._REQUIRED_ASSET_SIGNATURES.items()}
    rows = [r for r in fetch.build_rows() if r["payload"]["game"] != "chess"]
    assert len(rows) == 24

    for row in rows:
        # Positive control: solution_calls must win with 0 illegal moves
        e = env_mod.Environment({"environment": row["payload"]["environment"], "assets": dummy_assets})
        for call in row["reference"]["solution_calls"]:
            e.call(call["name"], call["arguments"])
        st = e.state()
        assert st["won"] is True, f"{row['task_id']} solution failed: {st}"
        assert st["illegal_moves"] == 0

        # Negative control: no calls must fail
        e_empty = env_mod.Environment({"environment": row["payload"]["environment"], "assets": dummy_assets})
        assert e_empty.state()["won"] is False

        # Negative controls: supplied call_controls must match expected
        for ctrl in row["reference"]["call_controls"]:
            e_ctrl = env_mod.Environment({"environment": row["payload"]["environment"], "assets": dummy_assets})
            for call in ctrl["calls"]:
                e_ctrl.call(call["name"], call["arguments"])
            assert e_ctrl.state()["won"] is bool(ctrl["expected"]), (
                f"{row['task_id']} control {ctrl['name']} got {e_ctrl.state()}"
            )
