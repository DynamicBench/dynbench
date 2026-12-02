"""A small curses multi-select used by ``dynbench setup``. Standard library only."""
from __future__ import annotations

import curses
from typing import Sequence


def _select(screen, title: str, items: Sequence[str], details: Sequence[str], preselected: set[int],
            allow_filter: bool) -> list[int] | None:
    curses.curs_set(0)
    chosen, cursor, top, query = set(preselected), 0, 0, ""
    while True:
        visible = [i for i, item in enumerate(items) if all(w in (item + " " + details[i]).lower() for w in query.split())]
        cursor = min(cursor, max(len(visible) - 1, 0))
        height, width = screen.getmaxyx()
        rows = max(height - 5, 1)
        top = min(max(top, cursor - rows + 1), cursor)
        screen.erase()
        screen.addnstr(0, 0, title, width - 1, curses.A_BOLD)
        help_line = "↑/↓ move  space toggle  a all  enter confirm  q cancel" + ("  / search" if allow_filter else "")
        screen.addnstr(1, 0, help_line + (f"   filter: {query}" if query else ""), width - 1, curses.A_DIM)
        for row, index in enumerate(visible[top:top + rows]):
            mark = "[x]" if index in chosen else "[ ]"
            attr = curses.A_REVERSE if top + row == cursor else curses.A_NORMAL
            screen.addnstr(3 + row, 0, f"{mark} {items[index]:<34} {details[index]}", width - 1, attr)
        screen.addnstr(height - 1, 0, f"{len(chosen)} selected", width - 1, curses.A_DIM)
        key = screen.getch()
        if key in (curses.KEY_UP, ord("k")):
            cursor = max(cursor - 1, 0)
        elif key in (curses.KEY_DOWN, ord("j")):
            cursor = min(cursor + 1, len(visible) - 1)
        elif key == ord(" ") and visible:
            chosen ^= {visible[cursor]}
        elif key == ord("a"):
            chosen = set(visible) if not set(visible) <= chosen else chosen - set(visible)
        elif key in (curses.KEY_ENTER, 10, 13):
            return sorted(chosen)
        elif key in (ord("q"), 27):
            return None
        elif key == ord("/") and allow_filter:
            curses.echo()
            curses.curs_set(1)
            screen.addnstr(height - 1, 0, "search: ".ljust(width - 1), width - 1)
            query = screen.getstr(height - 1, 8, 60).decode("utf-8", "replace").lower()
            curses.noecho()
            curses.curs_set(0)
            cursor = top = 0


def multi_select(title: str, items: Sequence[str], details: Sequence[str] | None = None,
                 preselected: set[int] | None = None, allow_filter: bool = True) -> list[int] | None:
    """Indices the user picked, or None when cancelled."""
    details = details or [""] * len(items)
    return curses.wrapper(_select, title, list(items), list(details), preselected or set(), allow_filter)
