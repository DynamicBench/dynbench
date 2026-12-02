"""Opt-in response cache for model calls (evaluation acceleration).

Use it to re-grade, resume or re-run a pipeline without paying again for the same request.
It must never stand in for an independent attempt: the key includes a ``salt`` (the run's
attempt / sample label), so attempt 2 never reuses attempt 1's reply. Every row records
whether its reply came from the cache, and cached replies are never counted as fresh calls.

Key = sha256 of the endpoint identity (no key material), the exact messages or rendered
prompt, the task protocol hash, the output budget and the salt. Failed calls are not cached.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import tempfile
from pathlib import Path

from ...core.models import ModelResponse


class CachingAdapter:
    def __init__(self, adapter, endpoint, directory: Path, salt: str = ""):
        self.adapter, self.endpoint, self.directory, self.salt = adapter, endpoint, Path(directory), salt
        self.hits = 0
        self.misses = 0

    def __getattr__(self, name):
        return getattr(self.adapter, name)

    def _key(self, kind: str, payload) -> str:
        if hasattr(self.endpoint, "local_fingerprint"):
            identity = self.endpoint.local_fingerprint()
        elif hasattr(self.endpoint, "identity"):
            identity = self.endpoint.identity()
        else:
            identity = {"model": self.endpoint.model_name}
        blob = json.dumps({"kind": kind, "endpoint": identity, "payload": payload, "salt": self.salt},
                          sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(blob.encode()).hexdigest()

    def _path(self, key: str) -> Path:
        return self.directory / key[:2] / f"{key}.json"

    def _load(self, key: str) -> ModelResponse | None:
        path = self._path(key)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            fields = {f.name for f in dataclasses.fields(ModelResponse)}
            values = {k: v for k, v in data.items() if k in fields}
            values["tool_calls"] = tuple(values.get("tool_calls") or ())
            return ModelResponse(**values)
        except (ValueError, TypeError):
            return None

    def _store(self, key: str, response: ModelResponse) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(dataclasses.asdict(response), stream, sort_keys=True)
        os.replace(tmp, path)

    def _cached(self, key: str, call) -> ModelResponse:
        found = self._load(key)
        if found is not None:
            self.hits += 1
            return dataclasses.replace(found, cache_hit=True, http_requests=0)
        response = call()
        self.misses += 1
        self._store(key, response)
        return response

    def generate(self, task, spec, slot: int) -> ModelResponse:
        payload = {"prompt": spec.render(task), "protocol": spec.protocol_hash,
                   "max_output_tokens": spec.max_output_tokens, "slot": slot}
        return self._cached(self._key("generate", payload), lambda: self.adapter.generate(task, spec, slot))

    def chat(self, messages, spec, tools=None) -> ModelResponse:
        payload = {"messages": messages, "protocol": spec.protocol_hash, "max_output_tokens": spec.max_output_tokens}
        if tools:
            payload["tools"] = tools
            return self._cached(self._key("chat", payload), lambda: self.adapter.chat(messages, spec, tools))
        return self._cached(self._key("chat", payload), lambda: self.adapter.chat(messages, spec))
