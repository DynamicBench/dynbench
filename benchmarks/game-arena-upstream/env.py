"""Game Arena Connect Four live match sandbox (google-deepmind/game_arena).

Uses the pinned upstream `game_arena/harness/games/connect_four` board notation
(6x7 ASCII grid `.` / `x` / `o`, 0-indexed columns 0..6, OpenSpiel move strings
`x0`..`x6` / `o0`..`o6`) and parser semantics. The agent plays live turns as
Player `x` against a deterministic tactical opponent `o` inside Docker.
"""
from __future__ import annotations

import re

ROWS = 6
COLS = 7
IN_A_ROW = 4
CENTER_ORDER = (3, 2, 4, 1, 5, 0, 6)


def _check_winner(board: list[list[str]], mark: str) -> bool:
    for r in range(ROWS):
        for c in range(COLS):
            if board[r][c] != mark:
                continue
            for dr, dc in ((0, 1), (1, 0), (1, 1), (1, -1)):
                if all(
                    0 <= r + k * dr < ROWS
                    and 0 <= c + k * dc < COLS
                    and board[r + k * dr][c + k * dc] == mark
                    for k in range(IN_A_ROW)
                ):
                    return True
    return False


def _drop_row(board: list[list[str]], col: int) -> int | None:
    if not (0 <= col < COLS) or board[0][col] != ".":
        return None
    for r in range(ROWS - 1, -1, -1):
        if board[r][col] == ".":
            return r
    return None


def _legal_cols(board: list[list[str]]) -> list[int]:
    return [c for c in range(COLS) if board[0][c] == "."]


def _parse_connect_four_move(selected_action: str, spiel_legal_moves: list[str]) -> str | None:
    """Faithful port of game_arena.harness.games.connect_four.parsers.connect_four_soft_parser."""
    if selected_action is None:
        return None
    s = str(selected_action).strip()
    if not s:
        return None
    m = re.search(r"(\d+)", s)
    if not m:
        return None
    col = m.group(1)
    for legal in spiel_legal_moves:
        if legal.endswith(col):
            return legal
    return None


def _opponent_choose_col(board: list[list[str]]) -> int:
    """Deterministic tactical opponent 'o': win immediately, block immediate x win, avoid giving direct win, prefer center."""
    legal = _legal_cols(board)
    # 1. Immediate win for 'o'
    for c in legal:
        r = _drop_row(board, c)
        board[r][c] = "o"
        wins = _check_winner(board, "o")
        board[r][c] = "."
        if wins:
            return c
    # 2. Block immediate win for 'x'
    for c in legal:
        r = _drop_row(board, c)
        board[r][c] = "x"
        x_wins = _check_winner(board, "x")
        board[r][c] = "."
        if x_wins:
            return c
    # 3. Prefer center-first columns that do not directly hand 'x' an immediate win above
    safe = []
    for c in CENTER_ORDER:
        if c not in legal:
            continue
        r = _drop_row(board, c)
        board[r][c] = "o"
        gives_win = False
        if r - 1 >= 0:
            board[r - 1][c] = "x"
            gives_win = _check_winner(board, "x")
            board[r - 1][c] = "."
        board[r][c] = "."
        if not gives_win:
            safe.append(c)
    if safe:
        return safe[0]
    for c in CENTER_ORDER:
        if c in legal:
            return c
    return legal[0]


class Environment:
    tools = [
        {
            "name": "get_board",
            "description": "Return the current 6x7 Connect Four ASCII board ('.' empty, 'x' you, 'o' opponent), column indices 0-6, move history, and match status.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "list_legal_moves",
            "description": "Return the list of legal Game Arena / OpenSpiel move strings for Player 'x' (e.g. ['x0', 'x1', ..., 'x6']).",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "make_move",
            "description": "Play a move as Player 'x' (pass column index '0'-'6' or Game Arena move string 'x0'-'x6'). If the game continues, opponent 'o' replies immediately.",
            "parameters": {
                "type": "object",
                "properties": {
                    "move": {
                        "type": "string",
                        "description": "Zero-based column index ('0'..'6') or Game Arena move string ('x0'..'x6').",
                    }
                },
                "required": ["move"],
            },
        },
    ]

    def __init__(self, task: dict):
        assets = task.get("assets") or {}
        # Verify pinned upstream game_arena reference files are loaded
        game_py = str(assets.get("connect_four_game") or "")
        parsers_py = str(assets.get("connect_four_parsers") or "")
        if "ConnectFourGameAdapter" not in game_py or "connect_four_soft_parser" not in parsers_py:
            raise ValueError("pinned upstream game_arena Connect Four reference files missing")

        self.board = [["." for _ in range(COLS)] for _ in range(ROWS)]
        self.history: list[str] = []
        self.winner: str | None = None
        self.game_over = False
        self.illegal_moves = 0
        self.moves_played = 0

        # Optional deterministic opening moves from task environment config
        opening = (task.get("environment") or {}).get("opening_moves") or []
        turn = "x"
        for col in opening:
            c = int(col)
            r = _drop_row(self.board, c)
            if r is None:
                raise ValueError(f"illegal opening move: {col}")
            self.board[r][c] = turn
            self.history.append(f"{turn}{c}")
            turn = "o" if turn == "x" else "x"

    def _render(self, note: str = "") -> str:
        lines = ["".join(row) for row in self.board]
        lines.append("0123456")
        status = f"winner={self.winner}" if self.game_over else "turn=x (ongoing)"
        header = f"{note}\n" if note else ""
        return (
            header
            + "\n".join(lines)
            + f"\nhistory={' '.join(self.history) if self.history else '(none)'}"
            + f"\nstatus={status} moves_played={self.moves_played} illegal_moves={self.illegal_moves}"
        )

    def _spiel_legal_x(self) -> list[str]:
        if self.game_over:
            return []
        return [f"x{c}" for c in _legal_cols(self.board)]

    def call(self, name: str, arguments: dict) -> str:
        if name == "get_board":
            return self._render()

        if name == "list_legal_moves":
            return str(self._spiel_legal_x())

        if name == "make_move":
            if self.game_over:
                return self._render(note="Game is already over.")
            legal = self._spiel_legal_x()
            parsed = _parse_connect_four_move(str(arguments.get("move", "")), legal)
            if parsed is None:
                self.illegal_moves += 1
                return self._render(note=f"ILLEGAL move {arguments.get('move')!r}; legal moves: {legal}")
            col = int(parsed[1:])
            r = _drop_row(self.board, col)
            self.board[r][col] = "x"
            self.history.append(parsed)
            self.moves_played += 1

            if _check_winner(self.board, "x"):
                self.winner = "x"
                self.game_over = True
                return self._render(note=f"You played {parsed}. Player x wins!")
            if not _legal_cols(self.board):
                self.winner = "draw"
                self.game_over = True
                return self._render(note=f"You played {parsed}. Draw!")

            ocol = _opponent_choose_col(self.board)
            orow = _drop_row(self.board, ocol)
            self.board[orow][ocol] = "o"
            self.history.append(f"o{ocol}")

            if _check_winner(self.board, "o"):
                self.winner = "o"
                self.game_over = True
                return self._render(note=f"You played {parsed}; opponent played o{ocol}. Opponent o wins!")
            if not _legal_cols(self.board):
                self.winner = "draw"
                self.game_over = True
                return self._render(note=f"You played {parsed}; opponent played o{ocol}. Draw!")

            return self._render(note=f"You played {parsed}; opponent played o{ocol}.")

        raise KeyError(f"unknown tool: {name}")

    def state(self) -> dict:
        return {
            "game_over": self.game_over,
            "winner": self.winner,
            "moves_played": self.moves_played,
            "illegal_moves": self.illegal_moves,
            "won": bool(self.winner == "x" and self.illegal_moves == 0),
        }
