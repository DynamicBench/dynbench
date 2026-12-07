"""Hardened OSWorld-G GUI grounding grader (``script-grader/v1``).

Implements the official ``xlang-ai/OSWorld-G`` evaluation geometry
(``evaluation/eval.py`` @ ``daa6bd8e0e629f0917ad2984df930bf0bd967540``):
- ``bbox``: ``box_coordinates = [x, y, w, h]`` -> inclusive rectangle
  ``[x, y, x + w, y + h]``.
- ``polygon``: ray-casting point-in-polygon over ``[x0, y0, x1, y1, ...]``.
- ``refusal``: passes iff the model refuses (explicit ``REFUSE``/``NONE``/
  ``NOT FOUND`` token or negative coordinates such as ``(-1, -1)`` /
  ``[-1, -1, -1, -1]`` matching ``eval.py``'s ``all(c < 0)``).

Security & anti-cheat hardening:
- Pure Python stdlib; executes inside a fresh ``--network none --read-only``
  container with zero candidate code execution.
- Strict input size cap and malformed/non-finite/hedged answer rejection:
  any unparseable, ambiguous, multi-candidate, or out-of-range answer
  deterministically returns ``{"passed": False, "score": 0.0, ...}`` (never
  raises or returns ``passed: None``).
"""
from __future__ import annotations

import math
import re
from typing import Any

MAX_ANSWER_CHARS = 65_536

_NUMBER_RE = re.compile(r"(?<![A-Za-z_])[-+]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][-+]?\d+)?(?![A-Za-z_])")
_HEDGE_RE = re.compile(r"\b(?:or|either|alternatively|maybe|otherwise)\b|/", re.IGNORECASE)
_REFUSAL_TOKEN_RE = re.compile(
    r"^\s*(?:refuse|refusal|none|null|n/?a|not\s+found|absent|missing|unavailable|"
    r"no\s+(?:such\s+)?(?:element|target|button|ui\s+element|match)|"
    r"element\s+not\s+found|cannot\s+find|does\s+not\s+exist)\s*[.!]?\s*$",
    re.IGNORECASE,
)
_REFUSAL_WORD_RE = re.compile(
    r"\b(?:refuse|refusal|not\s+found|unavailable|none|does\s+not\s+exist|cannot\s+find)\b",
    re.IGNORECASE,
)
_TUPLE_RE = re.compile(r"[\(\[]\s*[-+]?(?:\d+(?:\.\d+)?|\.\d+)\s*,\s*[-+]?(?:\d+(?:\.\d+)?|\.\d+)")


def _is_point_in_rectangle(point: tuple[float, float], rect: tuple[float, float, float, float]) -> bool:
    x, y = point
    x1, y1, x2, y2 = rect
    return x1 <= x <= x2 and y1 <= y <= y2


def _is_point_in_polygon(point: tuple[float, float], polygon: list[float]) -> bool:
    """Exact port of ``xlang-ai/OSWorld-G/evaluation/eval.py:_is_point_in_polygon``."""
    x, y = point
    n = len(polygon) // 2
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = float(polygon[i * 2]), float(polygon[i * 2 + 1])
        xj, yj = float(polygon[j * 2]), float(polygon[j * 2 + 1])
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def _parse_candidate(raw: Any, width: float, height: float) -> tuple[str, tuple[float, float] | None, str]:
    """Parse extracted candidate reply into ``(kind, point_px, detail)``.

    Returns ``kind`` in ``{"point", "refusal", "invalid"}``.
    """
    if not isinstance(raw, str):
        return "invalid", None, "non_string_answer"
    if len(raw) > MAX_ANSWER_CHARS:
        return "invalid", None, "answer_too_large"
    text = raw.strip()
    if not text:
        return "invalid", None, "empty_answer"

    # Strip wrapping markdown backticks if present.
    if text.startswith("`") and text.endswith("`") and len(text) >= 2:
        text = text.strip("`").strip()
    if not text:
        return "invalid", None, "empty_answer"

    # Pure refusal token (e.g. "REFUSE", "NOT FOUND", "NONE").
    if _REFUSAL_TOKEN_RE.match(text):
        return "refusal", None, "explicit_refusal"

    # Reject hedged answers containing disjunction words or multiple coordinate tuples.
    if _HEDGE_RE.search(text):
        return "invalid", None, "hedged_answer"
    if len(_TUPLE_RE.findall(text)) > 1:
        return "invalid", None, "multiple_coordinate_candidates"

    # Reject mixed refusal + numeric answer (e.g. "REFUSE (100, 200)").
    raw_nums = _NUMBER_RE.findall(text)
    if _REFUSAL_WORD_RE.search(text) and raw_nums:
        return "invalid", None, "hedged_refusal_and_coords"

    if len(raw_nums) not in (2, 4):
        return "invalid", None, f"expected_2_or_4_numbers_got_{len(raw_nums)}"

    coords: list[float] = []
    for token in raw_nums:
        try:
            val = float(token)
        except ValueError:
            return "invalid", None, "unparseable_float"
        if not math.isfinite(val):
            return "invalid", None, "non_finite_coord"
        coords.append(val)

    # Official eval.py refusal convention: negative center coordinates (e.g. (-1, -1) or [-1, -1, -1, -1]).
    if len(coords) == 2:
        cx, cy = coords[0], coords[1]
        if cx < 0.0 and cy < 0.0:
            return "refusal", (cx, cy), "negative_coord_refusal"
        if cx < 0.0 or cy < 0.0:
            return "invalid", None, "mixed_sign_coords"
        if 0.0 <= cx <= 1.0 and 0.0 <= cy <= 1.0:
            cx *= width
            cy *= height
            mode = "point_normalized"
        else:
            mode = "point_pixel"
    else:
        if all(c < 0.0 for c in coords):
            return "refusal", ((coords[0] + coords[2]) / 2.0, (coords[1] + coords[3]) / 2.0), "negative_box_refusal"
        if any(c < 0.0 for c in coords):
            return "invalid", None, "mixed_sign_box"
        if all(0.0 <= c <= 1.0 for c in coords):
            scaled = [
                coords[0] * width,
                coords[1] * height,
                coords[2] * width,
                coords[3] * height,
            ]
            mode = "box_center_normalized"
        else:
            scaled = coords
            mode = "box_center_pixel"
        cx = (scaled[0] + scaled[2]) / 2.0
        cy = (scaled[1] + scaled[3]) / 2.0

    # Reject wildly out-of-image pixel coordinates (small float epsilon allowed on borders).
    eps = 1e-6
    if cx < -eps or cy < -eps or cx > width + eps or cy > height + eps:
        return "invalid", (cx, cy), "out_of_image_bounds"

    return "point", (cx, cy), mode


def grade(answer: str, reference: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    """Grade one OSWorld-G GUI grounding prediction against pinned upstream geometry."""
    box_type = str(reference.get("box_type") or "").strip().lower()
    raw_coords = reference.get("box_coordinates")
    image_size = reference.get("image_size") or [task.get("image_width"), task.get("image_height")]

    if box_type not in ("bbox", "polygon", "refusal"):
        raise ValueError(f"invalid reference box_type: {box_type!r}")
    if not isinstance(image_size, list) or len(image_size) != 2:
        raise ValueError(f"invalid reference image_size: {image_size!r}")
    width, height = float(image_size[0]), float(image_size[1])
    if not (math.isfinite(width) and math.isfinite(height) and width > 0 and height > 0):
        raise ValueError(f"invalid image dimensions: {image_size!r}")

    kind, point, detail = _parse_candidate(answer, width, height)

    if box_type == "refusal":
        passed = kind == "refusal"
        return {
            "passed": passed,
            "score": 1.0 if passed else 0.0,
            "box_type": box_type,
            "mode": detail,
            "predicted_kind": kind,
        }

    if kind != "point" or point is None:
        return {
            "passed": False,
            "score": 0.0,
            "box_type": box_type,
            "mode": detail,
            "predicted_kind": kind,
        }

    if not isinstance(raw_coords, list):
        raise ValueError(f"invalid reference box_coordinates: {type(raw_coords).__name__}")
    coords = [float(v) for v in raw_coords]

    if box_type == "bbox":
        if len(coords) != 4:
            raise ValueError(f"bbox requires 4 coordinates [x, y, w, h], got {len(coords)}")
        x1, y1, w, h = coords
        if w <= 0 or h <= 0:
            raise ValueError(f"bbox must have positive width/height, got {coords}")
        hit = _is_point_in_rectangle(point, (x1, y1, x1 + w, y1 + h))
    else:
        if len(coords) < 6 or len(coords) % 2 != 0:
            raise ValueError(f"polygon requires >= 6 even coordinates, got {len(coords)}")
        hit = _is_point_in_polygon(point, coords)

    return {
        "passed": hit,
        "score": 1.0 if hit else 0.0,
        "box_type": box_type,
        "mode": detail,
        "predicted_kind": kind,
        "point_px": [round(point[0], 3), round(point[1], 3)],
    }
