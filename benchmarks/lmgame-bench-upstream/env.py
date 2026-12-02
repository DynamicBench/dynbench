"""LMGame-Bench Sokoban interactive game tool sandbox (lmgame-org/GamingAgent).

Parses the pinned upstream computer_use/games/sokoban/levels file and executes
exact deterministic Sokoban physics (player '@', boxes '$', docks '?', walls '#').
"""
from __future__ import annotations

DIRS = {
    "up": (-1, 0),
    "down": (1, 0),
    "left": (0, -1),
    "right": (0, 1),
}


def _parse_level(levels_text: str, level_num: int) -> tuple[int, int, set[tuple[int, int]], set[tuple[int, int]], set[tuple[int, int]], tuple[int, int]]:
    text = levels_text.replace("\r\n", "\n")
    marker = f"Level {level_num}\n"
    if marker not in text:
        raise ValueError(f"Level {level_num} not found in upstream levels file")
    body = text.split(marker, 1)[1]
    next_marker = f"Level {level_num + 1}"
    if next_marker in body:
        body = body.split(next_marker, 1)[0]
    lines = [ln for ln in body.splitlines() if ln.strip()]
    rows = len(lines)
    cols = max(len(ln) for ln in lines)
    walls, targets, boxes = set(), set(), set()
    player = None
    for r, ln in enumerate(lines):
        for c, ch in enumerate(ln):
            if ch == "#":
                walls.add((r, c))
            elif ch == "?":
                targets.add((r, c))
            elif ch == "$":
                boxes.add((r, c))
            elif ch == "@":
                player = (r, c)
            elif ch == "*":
                boxes.add((r, c))
                targets.add((r, c))
            elif ch == "+":
                player = (r, c)
                targets.add((r, c))
    if player is None:
        raise ValueError("player '@' missing in level")
    return rows, cols, walls, targets, boxes, player


class Environment:
    tools = [
        {
            "name": "get_board",
            "description": "Return the current ASCII Sokoban board (# wall, @ player, + player on dock, $ box, * box on dock, ? empty dock).",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "move",
            "description": "Move the player one step in a cardinal direction ('up', 'down', 'left', or 'right'), pushing an adjacent box if the cell behind it is free.",
            "parameters": {
                "type": "object",
                "properties": {
                    "direction": {
                        "type": "string",
                        "enum": ["up", "down", "left", "right"],
                        "description": "Direction to move.",
                    }
                },
                "required": ["direction"],
            },
        },
        {
            "name": "reset",
            "description": "Reset the Sokoban board back to the initial level state.",
            "parameters": {"type": "object", "properties": {}},
        },
    ]

    def __init__(self, task: dict):
        assets = task.get("assets") or {}
        levels_text = str(assets["levels"])
        level_num = int((task.get("environment") or {}).get("level", 1))
        self.rows, self.cols, self.walls, self.targets, init_boxes, init_player = _parse_level(levels_text, level_num)
        self._init_boxes = frozenset(init_boxes)
        self._init_player = init_player
        self.boxes = set(init_boxes)
        self.player = init_player
        self.steps = 0

    def _render(self) -> str:
        grid = []
        for r in range(self.rows):
            row = []
            for c in range(self.cols):
                pos = (r, c)
                if pos in self.walls:
                    row.append("#")
                elif pos == self.player:
                    row.append("+" if pos in self.targets else "@")
                elif pos in self.boxes:
                    row.append("*" if pos in self.targets else "$")
                elif pos in self.targets:
                    row.append("?")
                else:
                    row.append(" ")
            grid.append("".join(row))
        done = self.boxes == self.targets
        status = f"steps={self.steps} boxes_on_targets={len(self.boxes & self.targets)}/{len(self.targets)} solved={done}"
        return "\n".join(grid) + "\n" + status

    def call(self, name: str, arguments: dict) -> str:
        if name == "get_board":
            return self._render()
        if name == "reset":
            self.boxes = set(self._init_boxes)
            self.player = self._init_player
            self.steps = 0
            return self._render()
        if name == "move":
            d = str(arguments["direction"]).strip().lower()
            if d not in DIRS:
                raise ValueError(f"invalid direction: {d!r}")
            dr, dc = DIRS[d]
            pr, pc = self.player
            nr, nc = pr + dr, pc + dc
            if (nr, nc) in self.walls:
                return "BLOCKED by wall.\n" + self._render()
            if (nr, nc) in self.boxes:
                br, bc = nr + dr, nc + dc
                if (br, bc) in self.walls or (br, bc) in self.boxes:
                    return "BLOCKED cannot push box.\n" + self._render()
                self.boxes.remove((nr, nc))
                self.boxes.add((br, bc))
            self.player = (nr, nc)
            self.steps += 1
            return self._render()
        raise KeyError(f"unknown tool: {name}")

    def state(self) -> dict:
        return {
            "solved": self.boxes == self.targets,
            "boxes_on_targets": len(self.boxes & self.targets),
            "total_boxes": len(self.targets),
            "steps": self.steps,
        }
