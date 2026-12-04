"""Game Arena multi-game live match sandbox (google-deepmind/game_arena).

Supports all four official deterministic complete-information OpenSpiel games in pinned
``google-deepmind/game_arena@6ddcc7dac06321472f2f22fabdeceab97eebeb73`` (Apache-2.0):

- ``chess``: FEN + ASCII board, SAN/UCI moves via ``chess_soft_parser_v1`` + ``python-chess``,
  live deterministic alpha-beta opponent.
- ``connect_four``: 6x7 ASCII grid (``.``/``x``/``o``), columns ``0``..``6`` / OpenSpiel
  ``x0``..``x6``, ``connect_four_soft_parser``, live deterministic alpha-beta opponent.
- ``go``: 5x5 mini-Go in Game Arena coordinate notation (``a1``..``e5``, ``pass``),
  ``GoSoftParser``, exact capture/suicide/simple-ko rules, Tromp-Taylor area scoring with komi,
  live deterministic tactical opponent.
- ``tic_tac_toe``: 3x3 ASCII grid (``.``/``x``/``o``), zero-based ``(row,col)`` notation,
  ``TicTacToeSoftParser``, live deterministic tactical opponent.
"""
from __future__ import annotations

import random
import re
from typing import Any

# =============================================================================
# Connect Four (6x7, OpenSpiel notation & connect_four_soft_parser)
# =============================================================================

C4_ROWS = 6
C4_COLS = 7
C4_IN_A_ROW = 4
C4_CENTER_ORDER = (3, 2, 4, 1, 5, 0, 6)


def _c4_check_winner(board: list[list[str]], mark: str) -> bool:
    for r in range(C4_ROWS):
        for c in range(C4_COLS):
            if board[r][c] != mark:
                continue
            for dr, dc in ((0, 1), (1, 0), (1, 1), (1, -1)):
                if all(
                    0 <= r + k * dr < C4_ROWS
                    and 0 <= c + k * dc < C4_COLS
                    and board[r + k * dr][c + k * dc] == mark
                    for k in range(C4_IN_A_ROW)
                ):
                    return True
    return False


def _c4_drop_row(board: list[list[str]], col: int) -> int | None:
    if not (0 <= col < C4_COLS) or board[0][col] != ".":
        return None
    for r in range(C4_ROWS - 1, -1, -1):
        if board[r][col] == ".":
            return r
    return None


def _c4_legal_cols(board: list[list[str]]) -> list[int]:
    return [c for c in range(C4_COLS) if board[0][c] == "."]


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


def _c4_eval_window(window: list[str], me: str, opp: str) -> int:
    mc = window.count(me)
    oc = window.count(opp)
    ec = window.count(".")
    if mc == 4:
        return 10000
    if mc == 3 and ec == 1:
        return 12
    if mc == 2 and ec == 2:
        return 3
    if oc == 3 and ec == 1:
        return -15
    if oc == 2 and ec == 2:
        return -3
    return 0


def _c4_score_board(board: list[list[str]], me: str) -> int:
    opp = "x" if me == "o" else "o"
    score = 0
    for r in range(C4_ROWS):
        if board[r][3] == me:
            score += 4
        elif board[r][3] == opp:
            score -= 4
    # Horizontal
    for r in range(C4_ROWS):
        for c in range(C4_COLS - 3):
            score += _c4_eval_window([board[r][c + k] for k in range(4)], me, opp)
    # Vertical
    for c in range(C4_COLS):
        for r in range(C4_ROWS - 3):
            score += _c4_eval_window([board[r + k][c] for k in range(4)], me, opp)
    # Diagonals
    for r in range(C4_ROWS - 3):
        for c in range(C4_COLS - 3):
            score += _c4_eval_window([board[r + k][c + k] for k in range(4)], me, opp)
            score += _c4_eval_window([board[r + 3 - k][c + k] for k in range(4)], me, opp)
    return score


def _c4_negamax(board: list[list[str]], depth: int, alpha: int, beta: int, turn: str) -> int:
    opp = "x" if turn == "o" else "o"
    if _c4_check_winner(board, opp):
        return -100000 - depth * 100
    legal = [c for c in C4_CENTER_ORDER if board[0][c] == "."]
    if not legal:
        return 0
    if depth <= 0:
        return _c4_score_board(board, turn)
    # Immediate winning move check
    for c in legal:
        r = _c4_drop_row(board, c)
        board[r][c] = turn
        win = _c4_check_winner(board, turn)
        board[r][c] = "."
        if win:
            return 100000 + depth * 100
    best = -10**9
    for c in legal:
        r = _c4_drop_row(board, c)
        board[r][c] = turn
        val = -_c4_negamax(board, depth - 1, -beta, -alpha, opp)
        board[r][c] = "."
        if val > best:
            best = val
        if best > alpha:
            alpha = best
        if alpha >= beta:
            break
    return best


def _c4_opponent_choose_col(board: list[list[str]], mark: str, depth: int = 2) -> int:
    """Deterministic Connect Four opponent with configurable search depth."""
    opp = "x" if mark == "o" else "o"
    legal = [c for c in C4_CENTER_ORDER if board[0][c] == "."]
    # 1. Immediate win
    for c in legal:
        r = _c4_drop_row(board, c)
        board[r][c] = mark
        wins = _c4_check_winner(board, mark)
        board[r][c] = "."
        if wins:
            return c
    # 2. Immediate block
    for c in legal:
        r = _c4_drop_row(board, c)
        board[r][c] = opp
        opp_wins = _c4_check_winner(board, opp)
        board[r][c] = "."
        if opp_wins:
            return c
    if depth <= 1:
        # Tactical depth 1: prefer center columns that do not directly hand opp a win above
        safe = []
        for c in legal:
            r = _c4_drop_row(board, c)
            board[r][c] = mark
            gives_win = False
            if r - 1 >= 0:
                board[r - 1][c] = opp
                gives_win = _c4_check_winner(board, opp)
                board[r - 1][c] = "."
            board[r][c] = "."
            if not gives_win:
                safe.append(c)
        return safe[0] if safe else legal[0]
    # Depth >= 2: deterministic alpha-beta negamax with fixed CENTER_ORDER tie-break
    best_col = legal[0]
    best_val = -10**9
    for c in legal:
        r = _c4_drop_row(board, c)
        board[r][c] = mark
        val = -_c4_negamax(board, depth - 1, -10**9, 10**9, opp)
        board[r][c] = "."
        if val > best_val:
            best_val = val
            best_col = c
    return best_col


class _ConnectFourMatch:
    def __init__(self, cfg: dict[str, Any]):
        self.board = [["." for _ in range(C4_COLS)] for _ in range(C4_ROWS)]
        self.history: list[str] = []
        self.winner: str | None = None
        self.game_over = False
        self.illegal_moves = 0
        self.moves_played = 0
        self.agent_mark = str(cfg.get("agent_mark", "x"))
        self.opp_mark = "o" if self.agent_mark == "x" else "x"
        self.opponent_depth = int(cfg.get("opponent_depth", 2))

        turn = "x"
        for col in cfg.get("opening_moves") or []:
            c = int(col)
            r = _c4_drop_row(self.board, c)
            if r is None:
                raise ValueError(f"illegal opening move: {col}")
            self.board[r][c] = turn
            self.history.append(f"{turn}{c}")
            turn = "o" if turn == "x" else "x"
        if turn != self.agent_mark:
            raise ValueError(f"Connect Four opening ends on turn={turn}, expected agent_mark={self.agent_mark}")

    def legal_moves(self) -> list[str]:
        if self.game_over:
            return []
        return [f"{self.agent_mark}{c}" for c in _c4_legal_cols(self.board)]

    def render(self, note: str = "") -> str:
        lines = ["".join(row) for row in self.board]
        lines.append("0123456")
        status = f"winner={self.winner}" if self.game_over else f"turn={self.agent_mark} (ongoing)"
        header = f"{note}\n" if note else ""
        return (
            header
            + "\n".join(lines)
            + f"\nhistory={' '.join(self.history) if self.history else '(none)'}"
            + f"\nstatus={status} moves_played={self.moves_played} illegal_moves={self.illegal_moves}"
        )

    def make_move(self, move_text: str) -> str:
        if self.game_over:
            return self.render(note="Game is already over.")
        legal = self.legal_moves()
        parsed = _parse_connect_four_move(move_text, legal)
        if parsed is None:
            self.illegal_moves += 1
            return self.render(note=f"ILLEGAL move {move_text!r}; legal moves: {legal}")
        col = int(parsed[1:])
        r = _c4_drop_row(self.board, col)
        self.board[r][col] = self.agent_mark
        self.history.append(parsed)
        self.moves_played += 1

        if _c4_check_winner(self.board, self.agent_mark):
            self.winner = self.agent_mark
            self.game_over = True
            return self.render(note=f"You played {parsed}. Player {self.agent_mark} wins!")
        if not _c4_legal_cols(self.board):
            self.winner = "draw"
            self.game_over = True
            return self.render(note=f"You played {parsed}. Draw!")

        ocol = _c4_opponent_choose_col(self.board, self.opp_mark, self.opponent_depth)
        orow = _c4_drop_row(self.board, ocol)
        self.board[orow][ocol] = self.opp_mark
        self.history.append(f"{self.opp_mark}{ocol}")

        if _c4_check_winner(self.board, self.opp_mark):
            self.winner = self.opp_mark
            self.game_over = True
            return self.render(note=f"You played {parsed}; opponent played {self.opp_mark}{ocol}. Opponent {self.opp_mark} wins!")
        if not _c4_legal_cols(self.board):
            self.winner = "draw"
            self.game_over = True
            return self.render(note=f"You played {parsed}; opponent played {self.opp_mark}{ocol}. Draw!")
        return self.render(note=f"You played {parsed}; opponent played {self.opp_mark}{ocol}.")

    def state(self) -> dict[str, Any]:
        return {
            "game": "connect_four",
            "game_over": self.game_over,
            "winner": self.winner,
            "moves_played": self.moves_played,
            "illegal_moves": self.illegal_moves,
            "won": bool(self.winner == self.agent_mark and self.illegal_moves == 0),
        }


# =============================================================================
# Chess (FEN, python-chess, exact chess_soft_parser_v1, alpha-beta opponent)
# =============================================================================

_PIECE_VALUES = {1: 100, 2: 320, 3: 330, 4: 500, 5: 900, 6: 20000}

_PAWN_PST = (
     0,  0,  0,  0,  0,  0,  0,  0,
    50, 50, 50, 50, 50, 50, 50, 50,
    10, 10, 20, 30, 30, 20, 10, 10,
     5,  5, 10, 25, 25, 10,  5,  5,
     0,  0,  0, 20, 20,  0,  0,  0,
     5, -5,-10,  0,  0,-10, -5,  5,
     5, 10, 10,-20,-20, 10, 10,  5,
     0,  0,  0,  0,  0,  0,  0,  0,
)
_KNIGHT_PST = (
   -50,-40,-30,-30,-30,-30,-40,-50,
   -40,-20,  0,  0,  0,  0,-20,-40,
   -30,  0, 10, 15, 15, 10,  0,-30,
   -30,  5, 15, 20, 20, 15,  5,-30,
   -30,  0, 15, 20, 20, 15,  0,-30,
   -30,  5, 10, 15, 15, 10,  5,-30,
   -40,-20,  0,  5,  5,  0,-20,-40,
   -50,-40,-30,-30,-30,-30,-40,-50,
)
_BISHOP_PST = (
   -20,-10,-10,-10,-10,-10,-10,-20,
   -10,  0,  0,  0,  0,  0,  0,-10,
   -10,  0,  5, 10, 10,  5,  0,-10,
   -10,  5,  5, 10, 10,  5,  5,-10,
   -10,  0, 10, 10, 10, 10,  0,-10,
   -10, 10, 10, 10, 10, 10, 10,-10,
   -10,  5,  0,  0,  0,  0,  5,-10,
   -20,-10,-10,-10,-10,-10,-10,-20,
)
_ROOK_PST = (
     0,  0,  0,  0,  0,  0,  0,  0,
     5, 10, 10, 10, 10, 10, 10,  5,
    -5,  0,  0,  0,  0,  0,  0, -5,
    -5,  0,  0,  0,  0,  0,  0, -5,
    -5,  0,  0,  0,  0,  0,  0, -5,
    -5,  0,  0,  0,  0,  0,  0, -5,
    -5,  0,  0,  0,  0,  0,  0, -5,
     0,  0,  0,  5,  5,  0,  0,  0,
)
_QUEEN_PST = (
   -20,-10,-10, -5, -5,-10,-10,-20,
   -10,  0,  0,  0,  0,  0,  0,-10,
   -10,  0,  5,  5,  5,  5,  0,-10,
    -5,  0,  5,  5,  5,  5,  0, -5,
     0,  0,  5,  5,  5,  5,  0, -5,
   -10,  5,  5,  5,  5,  5,  0,-10,
   -10,  0,  5,  0,  0,  0,  0,-10,
   -20,-10,-10, -5, -5,-10,-10,-20,
)
_KING_PST = (
   -30,-40,-40,-50,-50,-40,-40,-30,
   -30,-40,-40,-50,-50,-40,-40,-30,
   -30,-40,-40,-50,-50,-40,-40,-30,
   -30,-40,-40,-50,-50,-40,-40,-30,
   -20,-30,-30,-40,-40,-30,-30,-20,
   -10,-20,-20,-20,-20,-20,-20,-10,
    20, 20,  0,  0,  0,  0, 20, 20,
    20, 30, 10,  0,  0, 10, 30, 20,
)
_PSTS = {1: _PAWN_PST, 2: _KNIGHT_PST, 3: _BISHOP_PST, 4: _ROOK_PST, 5: _QUEEN_PST, 6: _KING_PST}


def _chess_soft_parser_v1(state_str: str, selected_action: str, spiel_legal_moves: list[str]) -> str | None:
    """Faithful port of game_arena.harness.games.chess.parsers.chess_soft_parser_v1 (plus exact UCI fallback)."""
    import chess

    if selected_action is None:
        return None
    s = str(selected_action).strip()
    if not s:
        return None

    if not s.startswith("0-0") and s[0].isdigit():
        match = re.search(r"(\d+)(\.{1,3})(.*)", s)
        if match is not None:
            _, _, s = match.groups()
        else:
            return None
    s = s.lstrip()
    for ch in (":", ".", "*", ",", "&", "^", "\\", "<", ">", "{", "}", "[", "]", "?", "!"):
        s = s.replace(ch, "")
    s = s.removesuffix("ep")

    board = chess.Board(state_str)
    selected_uci = None
    try:
        selected_uci = board.parse_san(s).uci()
    except ValueError as e:
        if "ambiguous" in str(e):
            possible = []
            short = s.rstrip("+#")
            for lm in board.legal_moves:
                lm_san = board.san(lm).rstrip("+#")
                if len(short) >= 3 and lm_san.startswith(short[0]) and lm_san.endswith(short[-2:]):
                    possible.append(lm.uci())
            if possible:
                selected_uci = random.Random(42).choice(sorted(possible))
        else:
            # Clean fallback for pure UCI coordinate moves (e.g. e2e4, e7e8q)
            try:
                mv = chess.Move.from_uci(s.lower())
                if mv in board.legal_moves:
                    selected_uci = mv.uci()
            except ValueError:
                pass
    if selected_uci is None:
        return None
    legal_move = board.parse_uci(selected_uci)
    san = board.san(legal_move)
    if san not in spiel_legal_moves:
        return None
    return san


def _chess_eval(board) -> int:
    """Static evaluation from the side-to-move's perspective (centipawns)."""
    import chess

    score = 0
    for sq, piece in board.piece_map().items():
        val = _PIECE_VALUES[piece.piece_type]
        pst = _PSTS[piece.piece_type]
        idx = (7 - chess.square_rank(sq)) * 8 + chess.square_file(sq) if piece.color == chess.WHITE else sq
        delta = val + pst[idx]
        score += delta if piece.color == chess.WHITE else -delta
    return score if board.turn == chess.WHITE else -score


def _chess_ordered_moves(board) -> list:
    moves = sorted(board.legal_moves, key=lambda m: m.uci())

    def _key(m):
        pri = 0
        if m.promotion:
            pri += 800 + _PIECE_VALUES.get(m.promotion, 0)
        if board.is_capture(m):
            victim = board.piece_at(m.to_square)
            attacker = board.piece_at(m.from_square)
            pri += 500 + (_PIECE_VALUES.get(victim.piece_type, 100) if victim else 100) - (_PIECE_VALUES.get(attacker.piece_type, 0) // 10 if attacker else 0)
        if board.gives_check(m):
            pri += 200
        return (-pri, m.uci())

    moves.sort(key=_key)
    return moves


def _chess_negamax(board, depth: int, alpha: int, beta: int) -> int:
    if board.is_checkmate():
        return -1000000 - depth * 1000
    if board.is_stalemate() or board.is_insufficient_material() or board.is_seventyfive_moves() or board.is_fivefold_repetition():
        return 0
    if depth <= 0:
        return _chess_eval(board)
    best = -10**9
    for move in _chess_ordered_moves(board):
        board.push(move)
        val = -_chess_negamax(board, depth - 1, -beta, -alpha)
        board.pop()
        if val > best:
            best = val
        if best > alpha:
            alpha = best
        if alpha >= beta:
            break
    return best


def _chess_opponent_choose_move(board, depth: int = 2):
    """Deterministic alpha-beta chess opponent (fixed UCI tie-break)."""
    moves = _chess_ordered_moves(board)
    best_move = moves[0]
    best_val = -10**9
    alpha = -10**9
    beta = 10**9
    for move in moves:
        board.push(move)
        val = -_chess_negamax(board, depth - 1, -beta, -alpha)
        board.pop()
        if val > best_val:
            best_val = val
            best_move = move
        if best_val > alpha:
            alpha = best_val
    return best_move


class _ChessMatch:
    def __init__(self, cfg: dict[str, Any]):
        import chess

        self.board = chess.Board(str(cfg["fen"]))
        self.agent_color = "white" if self.board.turn == chess.WHITE else "black"
        self.opp_color = "black" if self.agent_color == "white" else "white"
        self.opponent_depth = int(cfg.get("opponent_depth", 2))
        self.history: list[str] = []
        self.winner: str | None = None
        self.game_over = False
        self.illegal_moves = 0
        self.moves_played = 0

    def legal_moves(self) -> list[str]:
        if self.game_over:
            return []
        return sorted(self.board.san(m) for m in self.board.legal_moves)

    def render(self, note: str = "") -> str:
        header = f"{note}\n" if note else ""
        status = f"winner={self.winner}" if self.game_over else f"turn={self.agent_color} (ongoing)"
        return (
            header
            + f"FEN: {self.board.fen()}\n"
            + str(self.board)
            + f"\nhistory={' '.join(self.history) if self.history else '(none)'}"
            + f"\nstatus={status} moves_played={self.moves_played} illegal_moves={self.illegal_moves}"
        )

    def _check_terminal(self, last_actor: str) -> bool:
        if self.board.is_checkmate():
            self.winner = last_actor
            self.game_over = True
            return True
        if (
            self.board.is_stalemate()
            or self.board.is_insufficient_material()
            or self.board.is_seventyfive_moves()
            or self.board.is_fivefold_repetition()
            or self.board.can_claim_threefold_repetition()
        ):
            self.winner = "draw"
            self.game_over = True
            return True
        return False

    def make_move(self, move_text: str) -> str:
        if self.game_over:
            return self.render(note="Game is already over.")
        legal = self.legal_moves()
        parsed_san = _chess_soft_parser_v1(self.board.fen(), move_text, legal)
        if parsed_san is None:
            self.illegal_moves += 1
            return self.render(note=f"ILLEGAL move {move_text!r}; legal moves: {legal}")
        move = self.board.parse_san(parsed_san)
        self.board.push(move)
        self.history.append(parsed_san)
        self.moves_played += 1

        if self._check_terminal(self.agent_color):
            if self.winner == self.agent_color:
                return self.render(note=f"You played {parsed_san}. Checkmate! {self.agent_color.title()} wins!")
            return self.render(note=f"You played {parsed_san}. Draw!")

        opp_move = _chess_opponent_choose_move(self.board, self.opponent_depth)
        opp_san = self.board.san(opp_move)
        self.board.push(opp_move)
        self.history.append(opp_san)

        if self._check_terminal(self.opp_color):
            if self.winner == self.opp_color:
                return self.render(note=f"You played {parsed_san}; opponent played {opp_san}. Checkmate! Opponent ({self.opp_color}) wins!")
            return self.render(note=f"You played {parsed_san}; opponent played {opp_san}. Draw!")
        return self.render(note=f"You played {parsed_san}; opponent played {opp_san}.")

    def state(self) -> dict[str, Any]:
        return {
            "game": "chess",
            "game_over": self.game_over,
            "winner": self.winner,
            "moves_played": self.moves_played,
            "illegal_moves": self.illegal_moves,
            "won": bool(self.winner == self.agent_color and self.illegal_moves == 0),
        }


# =============================================================================
# Go (5x5 mini-Go, Game Arena coordinate notation, GoSoftParser, Tromp-Taylor)
# =============================================================================

_GO_COLS = "abcdefghj"


def _go_coord_to_rc(coord: str, size: int) -> tuple[int, int] | None:
    if len(coord) < 2:
        return None
    col_ch = coord[0].lower()
    if col_ch not in _GO_COLS[:size]:
        return None
    try:
        row_num = int(coord[1:])
    except ValueError:
        return None
    if not (1 <= row_num <= size):
        return None
    return (size - row_num, _GO_COLS.index(col_ch))


def _go_rc_to_coord(r: int, c: int, size: int) -> str:
    return f"{_GO_COLS[c]}{size - r}"


def _go_group(board: list[list[str]], r: int, c: int) -> tuple[set[tuple[int, int]], set[tuple[int, int]]]:
    size = len(board)
    color = board[r][c]
    stack = [(r, c)]
    stones: set[tuple[int, int]] = set()
    liberties: set[tuple[int, int]] = set()
    while stack:
        cr, cc = stack.pop()
        if (cr, cc) in stones:
            continue
        stones.add((cr, cc))
        for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            nr, nc = cr + dr, cc + dc
            if 0 <= nr < size and 0 <= nc < size:
                if board[nr][nc] == ".":
                    liberties.add((nr, nc))
                elif board[nr][nc] == color and (nr, nc) not in stones:
                    stack.append((nr, nc))
    return stones, liberties


def _go_board_key(board: list[list[str]]) -> str:
    return "/".join("".join(row) for row in board)


def _go_try_play(board: list[list[str]], r: int, c: int, color: str, prev_key: str | None) -> tuple[list[list[str]], int] | None:
    size = len(board)
    if board[r][c] != ".":
        return None
    opp = "W" if color == "B" else "B"
    nb = [row[:] for row in board]
    nb[r][c] = color
    captured = 0
    for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1)):
        nr, nc = r + dr, c + dc
        if 0 <= nr < size and 0 <= nc < size and nb[nr][nc] == opp:
            grp, libs = _go_group(nb, nr, nc)
            if not libs:
                for gr, gc in grp:
                    nb[gr][gc] = "."
                captured += len(grp)
    _, own_libs = _go_group(nb, r, c)
    if not own_libs:
        return None  # suicide forbidden
    if prev_key is not None and _go_board_key(nb) == prev_key:
        return None  # simple ko forbidden
    return nb, captured


def _go_tromp_taylor_score(board: list[list[str]], komi: float) -> tuple[float, float]:
    size = len(board)
    b_area = 0.0
    w_area = float(komi)
    visited: set[tuple[int, int]] = set()
    for r in range(size):
        for c in range(size):
            if board[r][c] == "B":
                b_area += 1.0
            elif board[r][c] == "W":
                w_area += 1.0
            elif (r, c) not in visited:
                stack = [(r, c)]
                region: set[tuple[int, int]] = set()
                borders: set[str] = set()
                while stack:
                    cr, cc = stack.pop()
                    if (cr, cc) in region:
                        continue
                    region.add((cr, cc))
                    visited.add((cr, cc))
                    for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                        nr, nc = cr + dr, cc + dc
                        if 0 <= nr < size and 0 <= nc < size:
                            if board[nr][nc] == ".":
                                if (nr, nc) not in region:
                                    stack.append((nr, nc))
                            else:
                                borders.add(board[nr][nc])
                if borders == {"B"}:
                    b_area += len(region)
                elif borders == {"W"}:
                    w_area += len(region)
    return b_area, w_area


def _parse_go_move(selected_action: str, legal_moves: list[str]) -> str | None:
    """Faithful port of game_arena.harness.games.go.parsers.GoSoftParser."""
    if selected_action is None:
        return None
    s = str(selected_action).strip("() \t\r\n").replace(",", "").lower()
    if not s:
        return None
    parts = s.split()
    if len(parts) == 2 and parts[0] in ("b", "w"):
        s = parts[1]
    if s in legal_moves:
        return s
    return None


def _go_opponent_choose_move(board: list[list[str]], color: str, prev_key: str | None, komi: float, opp_just_passed: bool) -> str:
    """Deterministic tactical Go opponent (captures, liberty defense, territory maximization, pass when settled)."""
    size = len(board)
    opp = "B" if color == "W" else "W"
    base_b, base_w = _go_tromp_taylor_score(board, komi)
    base_diff = (base_w - base_b) if color == "W" else (base_b - base_w)

    best_move = "pass"
    best_score = -10**9
    center = (size - 1) / 2.0

    for r in range(size):
        for c in range(size):
            res = _go_try_play(board, r, c, color, prev_key)
            if res is None:
                continue
            nb, captured = res
            grp, libs = _go_group(nb, r, c)
            # Avoid filling own single-point true eyes unless capturing
            if captured == 0 and len(libs) == 1:
                continue
            nb_b, nb_w = _go_tromp_taylor_score(nb, komi)
            diff = (nb_w - nb_b) if color == "W" else (nb_b - nb_w)
            # Count opponent groups put into atari
            atari_bonus = 0
            seen_opp: set[tuple[int, int]] = set()
            for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                nr, nc = r + dr, c + dc
                if 0 <= nr < size and 0 <= nc < size and nb[nr][nc] == opp and (nr, nc) not in seen_opp:
                    og, ol = _go_group(nb, nr, nc)
                    seen_opp |= og
                    if len(ol) == 1:
                        atari_bonus += 2.0 * len(og)
            dist = abs(r - center) + abs(c - center)
            score = (diff - base_diff) * 4.0 + captured * 12.0 + atari_bonus + min(len(libs), 4) * 0.6 - dist * 0.15
            if score > best_score:
                best_score = score
                best_move = _go_rc_to_coord(r, c, size)

    # Pass if opponent passed and we have no clearly improving move, or if no legal non-eye move improves score
    if best_move == "pass":
        return "pass"
    if opp_just_passed and best_score < 1.5:
        return "pass"
    if best_score < 0.25:
        return "pass"
    return best_move


class _GoMatch:
    def __init__(self, cfg: dict[str, Any]):
        self.size = int(cfg.get("board_size", 5))
        self.komi = float(cfg.get("komi", 2.5))
        self.max_plies = int(cfg.get("max_plies", 50))
        self.board = [["." for _ in range(self.size)] for _ in range(self.size)]
        self.prev_key: str | None = None
        self.history: list[str] = []
        self.consecutive_passes = 0
        self.winner: str | None = None
        self.game_over = False
        self.illegal_moves = 0
        self.moves_played = 0
        self.black_score = 0.0
        self.white_score = self.komi

        turn = "B"
        for mv in cfg.get("opening_moves") or []:
            mv_l = str(mv).strip().lower()
            if mv_l == "pass":
                self.prev_key = _go_board_key(self.board)
                self.history.append(f"{turn} pass")
            else:
                rc = _go_coord_to_rc(mv_l, self.size)
                if rc is None:
                    raise ValueError(f"invalid Go opening move {mv!r}")
                res = _go_try_play(self.board, rc[0], rc[1], turn, self.prev_key)
                if res is None:
                    raise ValueError(f"illegal Go opening move {mv!r}")
                self.prev_key = _go_board_key(self.board)
                self.board = res[0]
                self.history.append(f"{turn} {mv_l}")
            turn = "W" if turn == "B" else "B"
        if turn != "B":
            raise ValueError("Go opening must end on Black's turn")

    def legal_moves(self) -> list[str]:
        if self.game_over:
            return []
        moves = []
        for r in range(self.size):
            for c in range(self.size):
                if _go_try_play(self.board, r, c, "B", self.prev_key) is not None:
                    moves.append(_go_rc_to_coord(r, c, self.size))
        moves.append("pass")
        return moves

    def _finish(self) -> None:
        self.black_score, self.white_score = _go_tromp_taylor_score(self.board, self.komi)
        self.winner = "B" if self.black_score > self.white_score else "W"
        self.game_over = True

    def render(self, note: str = "") -> str:
        header = f"{note}\n" if note else ""
        b_s, w_s = _go_tromp_taylor_score(self.board, self.komi)
        rows = []
        for r in range(self.size):
            row_num = self.size - r
            rows.append(f"{row_num} " + "".join(self.board[r]))
        rows.append("  " + _GO_COLS[: self.size].upper())
        status = f"winner={self.winner} (B={self.black_score:.1f} vs W={self.white_score:.1f})" if self.game_over else f"turn=B (ongoing, est B={b_s:.1f} vs W={w_s:.1f} incl komi={self.komi})"
        return (
            header
            + "\n".join(rows)
            + f"\nhistory={', '.join(self.history) if self.history else '(none)'}"
            + f"\nstatus={status} moves_played={self.moves_played} illegal_moves={self.illegal_moves}"
        )

    def make_move(self, move_text: str) -> str:
        if self.game_over:
            return self.render(note="Game is already over.")
        legal = self.legal_moves()
        parsed = _parse_go_move(move_text, legal)
        if parsed is None:
            self.illegal_moves += 1
            return self.render(note=f"ILLEGAL move {move_text!r}; legal moves: {legal}")
        if parsed == "pass":
            self.prev_key = _go_board_key(self.board)
            self.consecutive_passes += 1
            self.history.append("B pass")
        else:
            rc = _go_coord_to_rc(parsed, self.size)
            res = _go_try_play(self.board, rc[0], rc[1], "B", self.prev_key)
            self.prev_key = _go_board_key(self.board)
            self.board = res[0]
            self.consecutive_passes = 0
            self.history.append(f"B {parsed}")
        self.moves_played += 1

        if self.consecutive_passes >= 2 or len(self.history) >= self.max_plies:
            self._finish()
            return self.render(note=f"You played {parsed}. Game over! Final score B={self.black_score:.1f}, W={self.white_score:.1f}; winner={self.winner}.")

        opp_mv = _go_opponent_choose_move(self.board, "W", self.prev_key, self.komi, parsed == "pass")
        if opp_mv == "pass":
            self.prev_key = _go_board_key(self.board)
            self.consecutive_passes += 1
            self.history.append("W pass")
        else:
            rc = _go_coord_to_rc(opp_mv, self.size)
            res = _go_try_play(self.board, rc[0], rc[1], "W", self.prev_key)
            self.prev_key = _go_board_key(self.board)
            self.board = res[0]
            self.consecutive_passes = 0
            self.history.append(f"W {opp_mv}")

        if self.consecutive_passes >= 2 or len(self.history) >= self.max_plies:
            self._finish()
            return self.render(note=f"You played {parsed}; opponent played {opp_mv}. Game over! Final score B={self.black_score:.1f}, W={self.white_score:.1f}; winner={self.winner}.")
        return self.render(note=f"You played {parsed}; opponent played {opp_mv}.")

    def state(self) -> dict[str, Any]:
        return {
            "game": "go",
            "game_over": self.game_over,
            "winner": self.winner,
            "black_score": self.black_score,
            "white_score": self.white_score,
            "moves_played": self.moves_played,
            "illegal_moves": self.illegal_moves,
            "won": bool(self.winner == "B" and self.illegal_moves == 0),
        }


# =============================================================================
# Tic-Tac-Toe (3x3, Game Arena TicTacToeGameAdapter & TicTacToeSoftParser)
# =============================================================================

_TTT_LINES = (
    ((0, 0), (0, 1), (0, 2)),
    ((1, 0), (1, 1), (1, 2)),
    ((2, 0), (2, 1), (2, 2)),
    ((0, 0), (1, 0), (2, 0)),
    ((0, 1), (1, 1), (2, 1)),
    ((0, 2), (1, 2), (2, 2)),
    ((0, 0), (1, 1), (2, 2)),
    ((0, 2), (1, 1), (2, 0)),
)


def _ttt_winner(board: list[list[str]], mark: str) -> bool:
    return any(all(board[r][c] == mark for r, c in line) for line in _TTT_LINES)


def _parse_ttt_move(selected_action: str, legal_moves: list[str]) -> str | None:
    """Faithful port of game_arena.harness.games.tic_tac_toe.parsers.TicTacToeSoftParser."""
    if selected_action is None:
        return None
    s = str(selected_action).strip().lower()
    if not s:
        return None
    s = re.sub(r"^[xo]", "", s).replace(" ", "")
    if not s.startswith("("):
        s = "(" + s
    if not s.endswith(")"):
        s = s + ")"
    for lm in legal_moves:
        if lm.endswith(s):
            return lm
    return None


class _TicTacToeMatch:
    def __init__(self, cfg: dict[str, Any]):
        self.board = [["." for _ in range(3)] for _ in range(3)]
        self.history: list[str] = []
        self.winner: str | None = None
        self.game_over = False
        self.illegal_moves = 0
        self.moves_played = 0
        self.opp_priority = [tuple(p) for p in (cfg.get("opp_priority") or [[0, 1], [1, 0], [1, 2], [2, 1], [1, 1], [0, 0], [0, 2], [2, 0], [2, 2]])]

        turn = "x"
        for rc in cfg.get("opening_moves") or []:
            r, c = int(rc[0]), int(rc[1])
            if self.board[r][c] != ".":
                raise ValueError(f"illegal TTT opening move: {rc}")
            self.board[r][c] = turn
            self.history.append(f"{turn}({r},{c})")
            turn = "o" if turn == "x" else "x"
        if turn != "x":
            raise ValueError("TTT opening must end on x's turn")

    def legal_moves(self) -> list[str]:
        if self.game_over:
            return []
        return [f"x({r},{c})" for r in range(3) for c in range(3) if self.board[r][c] == "."]

    def _opp_choose(self) -> tuple[int, int]:
        empty = [(r, c) for r in range(3) for c in range(3) if self.board[r][c] == "."]
        # 1. Immediate win for 'o'
        for r, c in empty:
            self.board[r][c] = "o"
            win = _ttt_winner(self.board, "o")
            self.board[r][c] = "."
            if win:
                return (r, c)
        # 2. Block immediate win for 'x'
        for r, c in empty:
            self.board[r][c] = "x"
            xwin = _ttt_winner(self.board, "x")
            self.board[r][c] = "."
            if xwin:
                return (r, c)
        # 3. Deterministic priority order
        for rc in self.opp_priority:
            if rc in empty:
                return rc
        return empty[0]

    def render(self, note: str = "") -> str:
        header = f"{note}\n" if note else ""
        lines = ["".join(row) for row in self.board]
        status = f"winner={self.winner}" if self.game_over else "turn=x (ongoing)"
        return (
            header
            + "\n".join(lines)
            + f"\nhistory={' '.join(self.history) if self.history else '(none)'}"
            + f"\nstatus={status} moves_played={self.moves_played} illegal_moves={self.illegal_moves}"
        )

    def make_move(self, move_text: str) -> str:
        if self.game_over:
            return self.render(note="Game is already over.")
        legal = self.legal_moves()
        parsed = _parse_ttt_move(move_text, legal)
        if parsed is None:
            self.illegal_moves += 1
            return self.render(note=f"ILLEGAL move {move_text!r}; legal moves: {legal}")
        m = re.search(r"\((\d),(\d)\)", parsed)
        r, c = int(m.group(1)), int(m.group(2))
        self.board[r][c] = "x"
        self.history.append(parsed)
        self.moves_played += 1

        if _ttt_winner(self.board, "x"):
            self.winner = "x"
            self.game_over = True
            return self.render(note=f"You played {parsed}. Player x wins!")
        if not any(self.board[rr][cc] == "." for rr in range(3) for cc in range(3)):
            self.winner = "draw"
            self.game_over = True
            return self.render(note=f"You played {parsed}. Draw!")

        or_, oc = self._opp_choose()
        self.board[or_][oc] = "o"
        self.history.append(f"o({or_},{oc})")
        if _ttt_winner(self.board, "o"):
            self.winner = "o"
            self.game_over = True
            return self.render(note=f"You played {parsed}; opponent played o({or_},{oc}). Opponent o wins!")
        if not any(self.board[rr][cc] == "." for rr in range(3) for cc in range(3)):
            self.winner = "draw"
            self.game_over = True
            return self.render(note=f"You played {parsed}; opponent played o({or_},{oc}). Draw!")
        return self.render(note=f"You played {parsed}; opponent played o({or_},{oc}).")

    def state(self) -> dict[str, Any]:
        return {
            "game": "tic_tac_toe",
            "game_over": self.game_over,
            "winner": self.winner,
            "moves_played": self.moves_played,
            "illegal_moves": self.illegal_moves,
            "won": bool(self.winner == "x" and self.illegal_moves == 0),
        }


# =============================================================================
# Unified DynBench Tool Environment
# =============================================================================

_REQUIRED_ASSET_SIGNATURES = {
    "connect_four_game": "ConnectFourGameAdapter",
    "connect_four_parsers": "connect_four_soft_parser",
    "chess_game": "format_chess_movetext",
    "chess_parsers": "chess_soft_parser_v1",
    "go_game": "format_state",
    "go_parsers": "GoSoftParser",
    "ttt_game": "TicTacToeGameAdapter",
    "ttt_parsers": "TicTacToeSoftParser",
}


class Environment:
    tools = [
        {
            "name": "get_board",
            "description": "Return the current Game Arena board/FEN state, move history, and match status.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "list_legal_moves",
            "description": "Return the list of legal Game Arena move strings for your turn.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "make_move",
            "description": "Play a legal move in Game Arena notation. If the game continues, the deterministic opponent replies immediately.",
            "parameters": {
                "type": "object",
                "properties": {
                    "move": {
                        "type": "string",
                        "description": "Move string in Game Arena notation (e.g. SAN 'Qh7#' for Chess, 'x3'/'3' for Connect Four, 'c3'/'pass' for Go, '(1,1)'/'x(1,1)' for Tic-Tac-Toe).",
                    }
                },
                "required": ["move"],
            },
        },
    ]

    def __init__(self, task: dict):
        assets = task.get("assets") or {}
        for asset_name, marker in _REQUIRED_ASSET_SIGNATURES.items():
            text = str(assets.get(asset_name) or "")
            if marker not in text:
                raise ValueError(f"pinned upstream game_arena reference asset missing or invalid: {asset_name}")

        cfg = task.get("environment") or {}
        game = str(cfg.get("game", "connect_four"))
        if game == "connect_four":
            self.match: Any = _ConnectFourMatch(cfg)
        elif game == "chess":
            self.match = _ChessMatch(cfg)
        elif game == "go":
            self.match = _GoMatch(cfg)
        elif game == "tic_tac_toe":
            self.match = _TicTacToeMatch(cfg)
        else:
            raise ValueError(f"unsupported game: {game!r}")

    def call(self, name: str, arguments: dict) -> str:
        if name == "get_board":
            return self.match.render()
        if name == "list_legal_moves":
            return str(self.match.legal_moves())
        if name == "make_move":
            return self.match.make_move(str(arguments.get("move", "")))
        raise KeyError(f"unknown tool: {name}")

    def state(self) -> dict:
        return self.match.state()
