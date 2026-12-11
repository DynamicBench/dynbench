from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def file_digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_text_atomic(path: Path, text: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def iter_jsonl(path: Path, *, skip_invalid: bool = False, errors: str = "strict") -> Iterator[dict[str, Any]]:
    with Path(path).open(encoding="utf-8", errors=errors) as stream:
        for line in stream:
            text = line.strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
            except ValueError:
                if skip_invalid:
                    continue
                raise
            if not isinstance(obj, dict):
                if skip_invalid:
                    continue
                raise ValueError(f"{path}: expected JSON object per line, got {type(obj).__name__}")
            yield obj


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: Any, *, immutable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if immutable and path.exists():
        # JSON round-trips tuples as lists; compare canonical JSON, not Python types.
        if canonical(read_json(path)) != canonical(value):
            raise ValueError(f"Refusing to overwrite immutable artifact: {path}")
        return
    payload = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False) as stream:
        stream.write(payload)
        temporary = Path(stream.name)
    try:
        if immutable:
            try:
                os.link(temporary, path)  # Atomic create-if-absent; never overwrite another writer.
            except FileExistsError:
                if canonical(read_json(path)) != canonical(value):
                    raise ValueError(f"Refusing to overwrite immutable artifact: {path}") from None
        else:
            temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)

