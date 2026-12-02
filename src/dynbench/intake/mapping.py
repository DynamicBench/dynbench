"""Declarative row mapping: how one upstream row becomes one DynBench task.

A mapping is data, not code. The agent drafts it from the inspection sample; ``check_mapping``
rejects anything outside this vocabulary before a single row is converted.

    {"task_kind": "math-expr",
     "file": "test.jsonl",                       # one of the inspected files
     "id_field": "unique_id",                    # stable upstream id (or null: row index)
     "payload": {"question": {"field": "problem"}},
     "reference": {"answer": {"field": "answer", "transform": "str"}},
     "filter": [{"field": "split", "equals": "test"}],   # optional
     "selection": {"strategy": "first", "rows": 100}}   # first | sha256 (order by sha256 of the id)

Field specs: {"field": name} reads a top-level field; "path": ["a", "b", 0] reads nested values;
"transform" is one of TRANSFORMS. ``options_letters`` turns a list of option texts plus a gold
text or index into the letter the ``mcq`` kind grades.
"""
from __future__ import annotations

import hashlib
import json
import re

# What each convertible kind needs in payload and reference (and what it may carry besides).
KIND_FIELDS = {
    "mcq": ({"question", "options"}, {"answer"}),
    "math": ({"question"}, {"answer"}),
    "math-expr": ({"question"}, {"answer"}),
    "judge-qa": ({"question"}, {"answer"}),
    # Code: hidden tests are either MBPP-style assert lines ("tests") or a HumanEval-style check(candidate)
    # ("test"); a reference solution is required so every task can be checked to pass its own tests.
    "code": ({"prompt", "entry_point"}, {"canonical_solution"}),
    "code-numpy": ({"prompt", "entry_point"}, {"canonical_solution"}),
    # Images: {"images": {"image_fields": ["image", ...]}}; bytes are pinned by sha256 and kept out of the repo.
    "mcq-image": ({"question", "options", "images"}, {"answer"}),
}
CODE_KINDS = {"code", "code-numpy"}
TRANSFORMS = ("str", "int_str", "strip", "letter_from_index", "letter_upper", "list", "boxed", "entry_point_from_tests")
STRATEGIES = ("first", "sha256")
MAX_ROWS = 2000


class MappingError(ValueError):
    pass


def check_mapping(mapping: dict, inspection: dict) -> dict:
    """Validate a mapping against the vocabulary and the inspected files; returns it normalised."""
    if not isinstance(mapping, dict):
        raise MappingError("mapping must be an object")
    kind = mapping.get("task_kind")
    if kind not in KIND_FIELDS:
        raise MappingError(f"task_kind must be one of {sorted(KIND_FIELDS)} (got {kind!r})")
    files = {f["name"]: f for f in inspection["files"] if "rows" in f}
    if mapping.get("file") not in files:
        raise MappingError(f"file must be one of the inspected files {sorted(files)}")
    fields = set(files[mapping["file"]]["fields"])
    need_payload, need_reference = KIND_FIELDS[kind]
    for part, needed in (("payload", need_payload), ("reference", need_reference)):
        specs = mapping.get(part)
        if not isinstance(specs, dict) or not needed <= set(specs):
            raise MappingError(f"{part} needs keys {sorted(needed)}")
        for key, spec in specs.items():
            _check_spec(f"{part}.{key}", spec, fields)
    if kind in CODE_KINDS and not ({"tests", "test"} & set(mapping["reference"])):
        raise MappingError("code tasks need reference.tests (list of assert lines) or reference.test (check(candidate))")
    id_field = mapping.get("id_field")
    if id_field is not None and id_field not in fields:
        raise MappingError(f"id_field {id_field!r} is not a field of {mapping['file']}")
    for rule in mapping.get("filter") or []:
        if not isinstance(rule, dict) or rule.get("field") not in fields or set(rule) - {"field", "equals", "in", "present"} \
                or len(set(rule) & {"equals", "in", "present"}) != 1:
            raise MappingError(f"filter rules look like {{field, equals}}, {{field, in}} or {{field, present: true}}: {rule}")
    selection = mapping.get("selection") or {"strategy": "first", "rows": 100}
    if selection.get("strategy") not in STRATEGIES or not 1 <= int(selection.get("rows", 0)) <= MAX_ROWS:
        raise MappingError(f"selection needs strategy in {STRATEGIES} and 1..{MAX_ROWS} rows")
    return {**mapping, "selection": {"strategy": selection["strategy"], "rows": int(selection["rows"])}}


def _check_spec(where: str, spec, fields: set) -> None:
    if not isinstance(spec, dict):
        raise MappingError(f"{where}: a field spec is an object")
    if "options_letters" in spec:
        inner = spec["options_letters"]
        if not isinstance(inner, dict) or inner.get("options") not in fields or inner.get("gold") not in fields:
            raise MappingError(f"{where}: options_letters needs existing 'options' and 'gold' fields")
        return
    if "image_fields" in spec:
        names = spec["image_fields"]
        if not isinstance(names, list) or not 1 <= len(names) <= 8 or any(n not in fields for n in names) or set(spec) - {"image_fields"}:
            raise MappingError(f"{where}: image_fields is a list of 1-8 existing image fields")
        return
    if "concat" in spec:
        parts = spec["concat"]
        if not isinstance(parts, list) or not 1 <= len(parts) <= 6 or set(spec) - {"concat", "separator"}:
            raise MappingError(f"{where}: concat is a list of 1-6 field specs or literal strings, plus an optional separator")
        for i, part in enumerate(parts):
            if not isinstance(part, str):
                _check_spec(f"{where}.concat[{i}]", part, fields)
        return
    if "field" in spec:
        if spec["field"] not in fields:
            raise MappingError(f"{where}: {spec['field']!r} is not a field (known: {sorted(fields)})")
    elif not (isinstance(spec.get("path"), list) and spec["path"] and spec["path"][0] in fields):
        raise MappingError(f"{where}: give 'field' or a 'path' starting at a known field")
    if spec.get("transform") not in (None, *TRANSFORMS):
        raise MappingError(f"{where}: transform must be one of {TRANSFORMS}")
    if set(spec) - {"field", "path", "transform"}:
        raise MappingError(f"{where}: unknown keys {sorted(set(spec) - {'field', 'path', 'transform'})}")


def _boxed(text: str) -> str:
    start = text.rfind("\\boxed{")
    if start < 0:
        raise ValueError("no \\boxed{} in value")
    depth, i = 0, start + len("\\boxed{") - 1
    for j in range(i, len(text)):
        depth += {"{": 1, "}": -1}.get(text[j], 0)
        if depth == 0:
            return text[i + 1:j]
    raise ValueError("unbalanced \\boxed{}")


def _transform(value, name):
    if name in (None, "list"):
        if name == "list" and isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                import ast
                value = ast.literal_eval(value)  # Python-literal lists ('...' quotes), as MBPP stores them
        return list(value) if name == "list" else value
    if name == "entry_point_from_tests":
        tests = _transform(value, "list") if not isinstance(value, list) else value
        found = re.search(r"assert\s+(?:not\s+)?\(?\s*(?:set\()?(?:math\.isclose\()?([A-Za-z_][A-Za-z0-9_]*)\s*\(",
                          str(tests[0]))
        if not found:
            raise ValueError("cannot find the called function in the first test")
        return found.group(1)
    if name == "str":
        return str(value)
    if name == "strip":
        return str(value).strip()
    if name == "int_str":
        number = float(str(value).replace(",", "").strip())
        if number != int(number):
            raise ValueError(f"{value!r} is not an integer")
        return str(int(number))
    if name == "letter_from_index":
        return chr(65 + int(value))
    if name == "letter_upper":
        letter = str(value).strip().upper()
        if not re.fullmatch(r"[A-J]", letter):
            raise ValueError(f"{value!r} is not an option letter")
        return letter
    if name == "boxed":
        return _boxed(str(value))
    raise ValueError(name)


def image_values(row: dict, spec: dict) -> list[tuple[str, bytes]]:
    """(field, bytes) for each image field that holds an image (HF Image columns are {bytes, path})."""
    out = []
    for name in spec["image_fields"]:
        value = row.get(name)
        if isinstance(value, dict) and isinstance(value.get("bytes"), (bytes, bytearray)):
            out.append((name, bytes(value["bytes"])))
        elif isinstance(value, (bytes, bytearray)):
            out.append((name, bytes(value)))
    if not out:
        raise ValueError("no image bytes in the image fields")
    return out


def read(row: dict, spec: dict):
    if "image_fields" in spec:
        return image_values(row, spec)
    if "concat" in spec:
        # Literal strings are labels ("Context:"); field values are joined in order, empty ones skipped.
        pieces = [part if isinstance(part, str) else _text(read(row, part)) for part in spec["concat"]]
        return spec.get("separator", "\n\n").join(p for p in pieces if p.strip())
    if "options_letters" in spec:
        options, gold = row[spec["options_letters"]["options"]], row[spec["options_letters"]["gold"]]
        options = json.loads(options) if isinstance(options, str) else list(options)
        if isinstance(gold, int) and not isinstance(gold, bool):
            index = gold
        elif isinstance(gold, str) and re.fullmatch(r"[A-Ja-j]", gold.strip()):
            index = ord(gold.strip().upper()) - 65
        else:
            index = [str(o).strip() for o in options].index(str(gold).strip())
        if not 0 <= index < len(options):
            raise ValueError("gold option outside the options")
        return chr(65 + index)
    if "field" in spec:
        value = row[spec["field"]]
    else:
        value = row
        for step in spec["path"]:
            value = value[step]
    return _transform(value, spec.get("transform"))


def _text(value) -> str:
    if isinstance(value, list):
        return "\n".join(str(v) for v in value)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _keep(row: dict, rule: dict) -> bool:
    value = row.get(rule["field"])
    if "present" in rule:
        return (value not in (None, "", [], {})) is bool(rule["present"])
    return value == rule["equals"] if "equals" in rule else value in rule["in"]


def select(rows: list[dict], mapping: dict) -> list[tuple[str, dict]]:
    """(upstream id, row) pairs after the filter, in the mapping's deterministic order."""
    kept = []
    for index, row in enumerate(rows):
        if all(_keep(row, r) for r in mapping.get("filter") or []):
            upstream = str(row[mapping["id_field"]]) if mapping.get("id_field") else str(index)
            kept.append((upstream, row))
    if mapping["selection"]["strategy"] == "sha256":
        kept.sort(key=lambda pair: hashlib.sha256(pair[0].encode()).hexdigest())
    return kept
