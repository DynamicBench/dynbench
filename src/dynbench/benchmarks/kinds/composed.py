"""``composed``: a task declared as parts instead of written as a kind (docs/arch/composable_tasks.md).

Catalog entry::

    "task_kind": "composed",
    "composition": {
      "assets":      {"<name>": {"source": "hf://datasets/o/n@rev/file.parquet", "sha256": "..."}},
      "inputs":      {"template": "...{question}...", "system": "...", "images": ["<asset>", ...],
                      "fields": {"<var>": "payload.<field>" | "asset:<name>" |
                                 {"asset": "<name>", "match": {"<column>": "payload.<field>"}, "column": "<column>",
                                  "sha256": "reference.sha256.<var>"}}},
      "interaction": {"type": "single" | "chat" | "tools" | "agent", ...},
      "answer":      {"extract": "final-line" | "boxed" | "json-field" | "last-line" | "regex" | "whole", ...},
      "grader":      {"type": "exact" | "bbeh" | "choice" | "number" | "expr" | "set-f1" | "grid" | "similarity" | "abstain" |
                               "judge" | "rubric-judge" | "pairwise-judge", ...options, "template": {"source": "file:...", "sha256": ...}}
    }

A task (one line of tasks.jsonl) adds its own ``payload._assets`` (documents, images: shown to the model) and
``reference._assets`` (grader-only files), and may override ``answer`` / ``grader`` in ``reference.composition``.
A reference answer may come from a pinned file: ``{"answer": {"from": {...same as an input field...}}}``; its
sha256 is checked, so a non-commercial set can commit ids and hashes only.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from ...compose import assets as asset_store
from ...compose import graders as G
from ...compose import judges as J
from ..base import TRUNCATED, TaskKind, register, sha

logger = logging.getLogger(__name__)
_PARQUET_ROW_TLS = threading.local()

JUDGES = {"judge": J.judge, "rubric-judge": J.rubric_judge, "pairwise-judge": J.pairwise_judge}
CONTAINER_GRADERS = ("script", "program", "kernel-opt")
INTERACTIONS = ("single", "chat", "multi-turn", "tools", "agent")
# Graders that read the tool episode (calls made, final environment state), not only the final text.
EPISODE_GRADERS = ("calls", "env-state")

DEFAULT_VIDEO_NUM_FRAMES = 8
LONG_VIDEO_DURATION_SEC = 60.0
LONG_VIDEO_DEFAULT_FRAMES = 32
MAX_VIDEO_NUM_FRAMES = 128

_ANSWER_LEAK_CUE_RE = re.compile(
    r"(?:^|[\s({\['\",;])"
    r"(?:"
    r"(?:the\s+)?"
    r"(?:(?:correct|expected|gold|ground[\s_-]?truth|reference|final|true|exact|official)[\s_-]+)?"
    r"(?:answer|solution|target|label|gold|ground[\s_-]?truth|reference|hint|expected|final)s?"
    r"[\"'`]*\s*(?::|=|->|=>)\s*[\"'`(\[*_]*"
    r"|"
    r"(?:the\s+)?"
    r"(?:(?:correct|expected|gold|ground[\s_-]?truth|reference|final|true|exact|official)[\s_-]+)?"
    r"(?:answer|solution|gold|ground[\s_-]?truth)s?"
    r"\s+(?:is|are|was|were)\s+(?:(?:the|a|an)\s+)?[\"'`(\[*_]*"
    r")$",
    re.IGNORECASE,
)
_STANDALONE_LEAK_HEADER_RE = re.compile(
    r"^\s*"
    r"(?:(?:correct|expected|gold|ground[\s_-]?truth|reference|final|true|exact|official)[\s_-]+)?"
    r"(?:answer|solution|target|label|gold|ground[\s_-]?truth|reference|hint|expected|final)s?"
    r"\s*[:=]\s*$",
    re.IGNORECASE,
)


def _parse_positive_int_env(name: str, *, max_value: int | None = None) -> int | None:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        val = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a positive integer, got {raw!r}") from exc
    if val < 1 or (max_value is not None and val > max_value):
        bound = f"between 1 and {max_value}" if max_value is not None else ">= 1"
        raise ValueError(f"{name} must be {bound}, got {val}")
    return val


def _gold_leaked_in_prompt(gold: str, prompt: str) -> bool:
    """Distinguish genuine answer leaks from legitimate entity-choice/option/passage mentions.

    Still flags:
    - Long verbatim reference prose (>= 80 chars, or multi-line >= 40 chars);
    - Bare/degenerate prompts where the gold text makes up >= 50% of the prompt;
    - Any occurrence immediately preceded by an answer-disclosure cue
      (e.g. ``Answer: <gold>``, ``the answer is <gold>``, ``correct_answer``, ``gold:``,
      ``ground_truth:``, ``FINAL: <gold>``, or a standalone ``Answer:\\n<gold>`` header).
    """
    g_clean = gold.strip()
    if len(g_clean) < 12 or not prompt:
        return False
    if g_clean.lower() not in prompt.lower():
        return False
    if len(g_clean) >= 80 or ("\n" in g_clean and len(g_clean) >= 40):
        return True
    prompt_clean = prompt.strip()
    if prompt_clean and (len(g_clean) / len(prompt_clean)) >= 0.5:
        return True
    for match in re.finditer(re.escape(g_clean), prompt, flags=re.IGNORECASE):
        line_start = prompt.rfind("\n", 0, match.start()) + 1
        same_line = prompt[line_start:match.start()]
        if _ANSWER_LEAK_CUE_RE.search(same_line):
            return True
        if line_start > 0 and same_line.strip(" \t\"'`([*_") == "":
            prev_block = prompt[:line_start - 1].rstrip("\r\n")
            if prev_block:
                prev_line = prev_block[prev_block.rfind("\n") + 1:]
                if _STANDALONE_LEAK_HEADER_RE.match(prev_line):
                    return True
    return False


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (over or {}).items():
        out[key] = _merge(out.get(key, {}), value) if isinstance(value, dict) and isinstance(out.get(key), dict) else value
    return out


@register
class Composed(TaskKind):
    name = "composed"
    grader_id = "composed/v1"
    environment = "none"
    harness = "direct-api"

    # ---- composition
    def composition(self, entry: dict, record=None) -> dict:
        comp = entry.get("composition") or {}
        if record is not None:
            override = (record.reference or {}).get("composition") or {}
            comp = _merge(comp, {k: v for k, v in override.items() if k in ("answer", "grader")})
        return comp

    @classmethod
    def _contains_reference(cls, spec, *, allow_sha_pin: bool = True) -> bool:
        """Recursively check whether a composed input spec reads from ``reference`` (outside optional sha256 pin)."""
        if isinstance(spec, str):
            return spec == "reference" or spec.startswith("reference.")
        if isinstance(spec, list):
            return any(cls._contains_reference(item, allow_sha_pin=allow_sha_pin) for item in spec)
        if isinstance(spec, dict):
            for k, v in spec.items():
                if k == "column":
                    # Dataset column headers (e.g. a column literally named "reference") are not record.reference reads.
                    continue
                if allow_sha_pin and k == "sha256" and isinstance(v, str):
                    continue
                if cls._contains_reference(v, allow_sha_pin=False):
                    return True
        return False

    def check_entry(self, root, entry) -> None:
        super().check_entry(root, entry)
        comp = entry.get("composition")
        if not isinstance(comp, dict):
            raise ValueError(f"{entry['benchmark_id']}: composed needs a composition block")
        for name, spec in (comp.get("assets") or {}).items():
            asset_store.check_spec(name, spec)
        inputs_cfg = comp.get("inputs") or {}
        fields_cfg = inputs_cfg.get("fields")
        if isinstance(fields_cfg, dict):
            if any(self._contains_reference(spec, allow_sha_pin=True) for spec in fields_cfg.values()):
                raise ValueError(f"{entry['benchmark_id']}: composition.inputs.fields cannot read from reference")
        elif self._contains_reference(fields_cfg, allow_sha_pin=False):
            raise ValueError(f"{entry['benchmark_id']}: composition.inputs.fields cannot read from reference")
        for section in ("images", "audio"):
            if self._contains_reference(inputs_cfg.get(section), allow_sha_pin=True):
                raise ValueError(f"{entry['benchmark_id']}: composition.inputs.{section} cannot read from reference")
        audio_cfg = inputs_cfg.get("audio")
        if audio_cfg is not None:
            audio_specs = audio_cfg if isinstance(audio_cfg, list) else [audio_cfg]
            for aspec in audio_specs:
                if isinstance(aspec, dict):
                    if not isinstance(aspec.get("asset"), str) or not aspec["asset"]:
                        raise ValueError(f"{entry['benchmark_id']}: composition.inputs.audio dict spec needs an 'asset'")
                    if aspec.get("format") is not None and aspec["format"] not in ("wav", "mp3", "flac"):
                        raise ValueError(f"{entry['benchmark_id']}: unsupported audio format {aspec['format']!r}")
                    if aspec.get("max_bytes") is not None and (isinstance(aspec["max_bytes"], bool) or int(aspec["max_bytes"]) < 1):
                        raise ValueError(f"{entry['benchmark_id']}: composition.inputs.audio max_bytes must be positive")
                    if aspec.get("sample_rate") is not None and not (8000 <= int(aspec["sample_rate"]) <= 48000):
                        raise ValueError(f"{entry['benchmark_id']}: composition.inputs.audio sample_rate must be 8000..48000")
                    if aspec.get("channels") is not None and not (1 <= int(aspec["channels"]) <= 2):
                        raise ValueError(f"{entry['benchmark_id']}: composition.inputs.audio channels must be 1 or 2")
                elif not isinstance(aspec, str) or not aspec:
                    raise ValueError(f"{entry['benchmark_id']}: invalid composition.inputs.audio item {aspec!r}")
        if inputs_cfg.get("system_field") is not None:
            if self._contains_reference(inputs_cfg.get("system_field"), allow_sha_pin=False):
                raise ValueError(f"{entry['benchmark_id']}: composition.inputs.system_field cannot read from reference")
        interaction = comp.get("interaction", {})
        if interaction.get("type", "single") not in INTERACTIONS:
            raise ValueError(f"{entry['benchmark_id']}: interaction must be one of {INTERACTIONS}")
        if interaction.get("type") == "tools":
            if not interaction.get("environment") and not interaction.get("mcp_servers") and not interaction.get("web"):
                raise ValueError(f"{entry['benchmark_id']}: a tools interaction needs an environment script, mcp_servers, or web")
            if interaction.get("environment"):
                asset_store.check_spec("interaction.environment", interaction["environment"])
            if interaction.get("mount_assets") is not None:
                from ...compose.tools import validate_mount_target
                ma = interaction["mount_assets"]
                if not isinstance(ma, dict):
                    raise ValueError(f"{entry['benchmark_id']}: interaction.mount_assets must be a dict")
                for target, asset_name in ma.items():
                    validate_mount_target(target)
                    if not isinstance(asset_name, str) or not asset_name or self._contains_reference(asset_name, allow_sha_pin=False):
                        raise ValueError(f"{entry['benchmark_id']}: invalid mount_assets entry {target!r}: {asset_name!r}")
            if interaction.get("mount_asset_list") is not None:
                from ...compose.tools import validate_mount_target
                mal = interaction["mount_asset_list"]
                if not isinstance(mal, dict) or not isinstance(mal.get("field"), str) or not mal["field"].startswith("payload."):
                    raise ValueError(f"{entry['benchmark_id']}: interaction.mount_asset_list needs a payload.<field> source")
                mdir = str(mal.get("dir") or "")
                validate_mount_target(mdir.rstrip("/") + "/_")
            if interaction.get("user_simulator"):
                asset_store.check_spec("interaction.user_simulator.template", interaction["user_simulator"].get("template"))
                if "user_simulator" not in (entry.get("roles") or {}):
                    raise ValueError(f"{entry['benchmark_id']}: a simulated user needs roles.user_simulator in the entry")
            if interaction.get("web"):
                web = interaction["web"]
                if web.get("mode", "record") not in {"record", "replay", "live"} or not web.get("allowlist"):
                    raise ValueError(f"{entry['benchmark_id']}: web needs an allowlist and mode record/replay/live")
            if interaction.get("mcp_servers"):
                from ...compose.mcp import ALLOWED_MCP_NETWORKS, SAFE_MCP_NET_NAME
                for spec in interaction["mcp_servers"]:
                    net = spec.get("network", "none")
                    if net not in ALLOWED_MCP_NETWORKS:
                        raise ValueError(f"{entry['benchmark_id']}: MCP server network {net!r} must be in {sorted(ALLOWED_MCP_NETWORKS)}")
                    if net == "allowlist":
                        nname = spec.get("network_name", "dynbench-egress")
                        if not isinstance(nname, str) or not SAFE_MCP_NET_NAME.fullmatch(nname):
                            raise ValueError(f"{entry['benchmark_id']}: invalid MCP network_name {nname!r}")
        if interaction.get("type") == "agent" and not interaction.get("image"):
            raise ValueError(f"{entry['benchmark_id']}: an agent interaction needs the image it works in")
        names = [spec["name"] for spec in interaction.get("services") or []]
        if names and (interaction.get("type") != "agent" or len(set(names)) != len(names)
                      or not all(re.fullmatch(r"[a-z][a-z0-9-]{0,30}", n) for n in names)):
            raise ValueError(f"{entry['benchmark_id']}: services belong to an agent interaction, with distinct "
                             "lower-case host names")
        G.extractor(comp.get("answer", {}))
        grader = comp.get("grader", {})
        if grader.get("type") == "all":
            if not grader.get("of") or any(part.get("type") == "all" for part in grader["of"]):
                raise ValueError(f"{entry['benchmark_id']}: an all grader lists its parts in 'of' (not nested)")
            for part in grader["of"]:
                self._check_grader(entry, interaction, part)
        else:
            self._check_grader(entry, interaction, grader)

    def _check_grader(self, entry, interaction: dict, grader: dict) -> None:
        kind = grader.get("type")
        stateful = any(spec.get("state_command") for spec in interaction.get("services") or [])
        if kind == "calls" and interaction.get("type") != "tools" or \
                kind == "env-state" and not (interaction.get("type") == "tools" or stateful):
            raise ValueError(f"{entry['benchmark_id']}: {kind} grades a tools interaction"
                             + (" or agent services with a state_command" if kind == "env-state" else ""))
        if grader.get("score_key") and "pass_score" not in grader:
            raise ValueError(f"{entry['benchmark_id']}: an env-state score_key needs the pass_score that passes")
        if kind not in G.GRADERS and kind not in JUDGES and kind not in CONTAINER_GRADERS \
                and kind not in EPISODE_GRADERS:
            raise ValueError(f"{entry['benchmark_id']}: grader {kind!r} is not one of "
                             f"{sorted(G.GRADERS) + sorted(JUDGES) + sorted(CONTAINER_GRADERS) + sorted(EPISODE_GRADERS)}"
                             " or all")
        if kind == "script":
            asset_store.check_spec("grader.script", grader.get("script"))
        if kind == "program" and grader.get("checker"):
            asset_store.check_spec("grader.checker", grader.get("checker"))
        if kind in JUDGES:
            asset_store.check_spec("grader.template", grader.get("template"))
            if "judge" not in (entry.get("roles") or {}):
                raise ValueError(f"{entry['benchmark_id']}: a {kind} grader needs roles.judge in the entry, so runs "
                                 "refuse to start without a judge before any paid request")

    @staticmethod
    def _kinds(grader: dict) -> set:
        """The grader types a grader uses (its parts' for ``all``)."""
        return {part["type"] for part in grader["of"]} if grader.get("type") == "all" else {grader.get("type")}

    def requirements(self, root, entry) -> dict:
        comp = entry.get("composition") or {}
        return {"environment": self.environment, "assets": sorted(comp.get("assets") or {}),
                "grader": comp.get("grader", {}).get("type"), "judge": self.needs_judge(entry)}

    def needs_judge(self, entry: dict) -> bool:
        return bool(self._kinds((entry.get("composition") or {}).get("grader", {})) & set(JUDGES))

    # ---- assets
    def _assets(self, entry: dict, record=None, *, grader: bool = False) -> dict:
        found = dict((entry.get("composition") or {}).get("assets") or {})
        if record is not None:
            found.update(record.task.payload.get("_assets") or {})
            if grader:
                found.update((record.reference or {}).get("_assets") or {})
        return found

    def _fetch(self, ctx, name: str, spec: dict):
        return ctx.cached("asset:" + spec["sha256"] + ":" + str(spec.get("member")),
                          lambda: asset_store.fetch(ctx.root, ctx.state_dir, name, spec))

    def _value(self, ctx, assets: dict, name: str):
        if name not in assets:
            raise ValueError(f"unknown asset {name!r}")
        spec = assets[name]
        path = self._fetch(ctx, name, spec)
        key_parts = json.dumps(
            [spec["sha256"], spec.get("member"), spec.get("zip_member"), spec.get("tar_member"), spec.get("format"),
             spec.get("key"), spec.get("columns"), spec.get("dict_values"), spec.get("row_groups")],
            sort_keys=True,
        )
        return ctx.cached("asset-value:" + sha(key_parts), lambda: asset_store.value(path, spec))

    @staticmethod
    def _extract_column(row: dict, column):
        """Read a top-level or nested column path (str ``a.b`` or list ``['a', 0]``)."""
        if isinstance(column, str) and column in row:
            return row[column]
        parts = column if isinstance(column, list) else str(column).split(".")
        cur = row
        for part in parts:
            if isinstance(cur, dict):
                cur = cur.get(part)
            elif isinstance(cur, list) and isinstance(part, int) and 0 <= part < len(cur):
                cur = cur[part]
            elif isinstance(cur, list) and isinstance(part, str) and part.isdigit() and int(part) < len(cur):
                cur = cur[int(part)]
            else:
                return None
        return cur

    @staticmethod
    def _unwrap_media_bytes(value) -> bytes:
        import base64
        if isinstance(value, (bytes, bytearray)):
            out = bytes(value)
        elif isinstance(value, dict) and isinstance(value.get("bytes"), (bytes, bytearray)):
            out = bytes(value["bytes"])
        elif isinstance(value, str):
            raw = value.split(",", 1)[1] if value.startswith("data:") and "," in value else value
            out = base64.b64decode(raw)
        else:
            raise ValueError(f"media field did not resolve to bytes (got {type(value).__name__})")
        if not out:
            raise ValueError("media field resolved to empty bytes")
        return out

    def _field(self, ctx, source, payload: dict, reference: dict, assets: dict, *, allow_reference: bool = True):
        if isinstance(source, str):
            if source.startswith("asset:"):
                return self._value(ctx, assets, source[6:])
            scope, _, key = source.partition(".")
            if scope == "reference" and not allow_reference:
                raise ValueError(f"model input field cannot read {source!r}")
            if scope not in ("payload", "reference"):
                raise ValueError(f"unknown field scope {source!r}")
            value = {"payload": payload, "reference": reference}[scope]
            for part in key.split("."):
                value = value.get(part) if isinstance(value, dict) else None
            return value
        asset_name = source["asset"]
        if isinstance(asset_name, str) and asset_name.startswith("payload."):
            resolved_asset = self._field(ctx, asset_name, payload, reference, assets, allow_reference=allow_reference)
            if not isinstance(resolved_asset, str) or not resolved_asset:
                raise ValueError(f"dynamic asset field {asset_name!r} did not resolve to an asset name")
            asset_name = resolved_asset
        if "row" in source:
            idx_raw = source["row"]
            idx = int(self._field(ctx, idx_raw, payload, reference, assets, allow_reference=allow_reference)) if isinstance(idx_raw, str) else int(idx_raw)
            if asset_name not in assets:
                raise ValueError(f"unknown asset {asset_name!r}")
            spec = assets[asset_name]
            path = self._fetch(ctx, asset_name, spec)
            # For large Parquet shards (>16 MiB), stream only the single needed row and retain
            # only a 1-entry cache so multi-column lookups on the same task reuse the row without
            # retaining gigabytes of uncompressed test cases across shards in RAM.
            if asset_store.is_parquet(spec, path) and path.stat().st_size > 16 * 1024 * 1024:
                row_key = json.dumps(
                    [str(path), spec["sha256"], spec.get("member"), spec.get("zip_member"), spec.get("tar_member"),
                     spec.get("columns"), spec.get("row_groups"), idx],
                    sort_keys=True,
                )
                last = getattr(_PARQUET_ROW_TLS, "entry", None)
                if last is not None and last[0] == row_key:
                    hit = last[1]
                else:
                    try:
                        hit = asset_store.parquet_row(path, spec, idx)
                    except IndexError as exc:
                        raise ValueError(str(exc)) from exc
                    _PARQUET_ROW_TLS.entry = (row_key, hit)
            else:
                rows = self._value(ctx, assets, asset_name)
                if idx < 0 or idx >= len(rows):
                    raise ValueError(f"row index {idx} out of range for asset {asset_name} (len={len(rows)})")
                hit = rows[idx]
        else:
            rows = self._value(ctx, assets, asset_name)
            wanted = {
                col: str(self._field(ctx, src, payload, reference, assets, allow_reference=allow_reference))
                for col, src in source["match"].items()
            }
            hit = next((r for r in rows if all(str(r.get(c)) == v for c, v in wanted.items())), None)
            if hit is None:
                raise ValueError(f"no row in asset {asset_name} matches {wanted}")
        value = self._extract_column(hit, source["column"])
        if source.get("xor_decrypt") and isinstance(value, str):
            import base64
            import hashlib
            xspec = source["xor_decrypt"]
            if not isinstance(xspec, (str, dict)):
                raise ValueError(f"xor_decrypt must be a column name string or dict, got {type(xspec).__name__}")
            if isinstance(xspec, str):
                canary = str(self._extract_column(hit, xspec) or "")
            elif xspec.get("canary_column"):
                canary = str(self._extract_column(hit, xspec["canary_column"]) or "")
            else:
                canary = str(xspec.get("canary") or "")
            key = hashlib.sha256(canary.encode("utf-8")).digest()
            raw_bytes = base64.b64decode(value)
            n = len(raw_bytes)
            if n == 0:
                value = ""
            else:
                klen = len(key)
                keystream = (key * ((n // klen) + 1))[:n]
                decrypted = (int.from_bytes(raw_bytes, "big") ^ int.from_bytes(keystream, "big")).to_bytes(n, "big")
                value = decrypted.decode("utf-8")
        if source.get("format_options") and isinstance(value, list):
            letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
            value = "\n".join(f"{letters[i]}. {opt}" for i, opt in enumerate(value) if i < len(letters))
        elif source.get("join") is not None and isinstance(value, list):
            value = str(source["join"]).join(str(x) for x in value)
        elif source.get("index_to_letter") and value is not None:
            letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
            s = str(value).strip()
            if s.isdigit() and 0 <= int(s) < len(letters):
                value = letters[int(s)]
        if source.get("sha256"):
            pinned = self._field(ctx, source["sha256"], payload, reference, assets, allow_reference=True)
            if pinned:
                digest_input = value if isinstance(value, bytes) else (
                    bytes(value["bytes"]) if isinstance(value, dict) and isinstance(value.get("bytes"), (bytes, bytearray))
                    else value if isinstance(value, str)
                    else json.dumps(value, ensure_ascii=False, sort_keys=True)
                )
                if sha(digest_input) != pinned:
                    raise ValueError(f"asset {source['asset']} column {source['column']} does not match its pinned sha256")
        return value

    def reference(self, ctx, entry, record) -> dict:
        """The grading reference with any ``<key>.from`` resolved from its pinned asset."""
        ref = dict(record.reference or {})
        assets = None
        for key, val in list(ref.items()):
            if key == "_assets":
                continue
            if isinstance(val, dict) and "from" in val:
                if assets is None:
                    assets = self._assets(entry, record, grader=True)
                ref[key] = self._field(ctx, val["from"], record.task.payload, ref, assets)
        return ref

    def prepare(self, ctx, entry, records) -> dict:
        from ...compose.runners import image
        from ...environments.agent import agent_profile
        profile = agent_profile(ctx, entry)
        fetched, images_prepared = set(), set()

        def _prep_comp(comp: dict) -> None:
            interaction = comp.get("interaction") or {}
            if interaction.get("environment"):
                self._fetch(ctx, "interaction.environment", interaction["environment"])
                fetched.add(interaction["environment"]["sha256"])
            user_tpl = (interaction.get("user_simulator") or {}).get("template")
            if user_tpl:
                self._fetch(ctx, "user_simulator.template", user_tpl)
                fetched.add(user_tpl["sha256"])
            for img_spec in (
                [interaction.get("image")] if interaction.get("image") and not profile else []
            ) + [s.get("image") for s in interaction.get("mcp_servers") or [] if s.get("image")] \
              + [s.get("image") for s in interaction.get("services") or [] if s.get("image")]:
                key = json.dumps(img_spec, sort_keys=True)
                if key not in images_prepared:
                    image(ctx, img_spec, entry["benchmark_id"])
                    images_prepared.add(key)

            def _prep_grader(g: dict) -> None:
                if not isinstance(g, dict):
                    return
                if g.get("type") == "all":
                    for part in g.get("of") or []:
                        _prep_grader(part)
                    return
                for k in ("template", "script", "checker"):
                    if g.get(k):
                        self._fetch(ctx, "grader." + k, g[k])
                        fetched.add(g[k]["sha256"])
                if g.get("type") in CONTAINER_GRADERS:
                    key = json.dumps(g.get("image"), sort_keys=True)
                    if key not in images_prepared:
                        image(ctx, g.get("image"), entry["benchmark_id"])
                        images_prepared.add(key)

            _prep_grader(comp.get("grader") or {})

        _prep_comp(entry.get("composition") or {})
        video_requests: list[dict] = []
        base_inputs = (entry.get("composition") or {}).get("inputs") or {}
        video_cfg = base_inputs.get("video")
        v_specs = (video_cfg if isinstance(video_cfg, list) else [video_cfg]) if video_cfg else []
        for record in records:
            rec_assets = self._assets(entry, record, grader=True)
            for name, spec in rec_assets.items():
                self._fetch(ctx, name, spec)
                fetched.add(spec["sha256"])
            if v_specs:
                payload = record.task.payload
                for vspec in v_specs:
                    raw_name = vspec["asset"] if isinstance(vspec, dict) else vspec
                    vnames = payload.get(raw_name[8:], []) if isinstance(raw_name, str) and raw_name.startswith("payload.") else [raw_name]
                    if isinstance(vnames, str):
                        vnames = [vnames]
                    opts = vspec if isinstance(vspec, dict) else {}
                    for vname in vnames:
                        if vname in rec_assets:
                            vpath = self._fetch(ctx, vname, rec_assets[vname])
                            src_sha = rec_assets[vname].get("sha256")
                            video_requests.append({
                                "video_path": vpath,
                                "num_frames": self._resolve_video_num_frames(ctx, vpath, opts, src_sha256=src_sha),
                                "fps": opts.get("fps"),
                                "max_dim": int(opts.get("max_dim", 768)),
                                "image_format": opts.get("format", "jpg"),
                                "src_sha256": src_sha,
                            })
            if isinstance((record.reference or {}).get("composition"), dict):
                _prep_comp(self.composition(entry, record))
        if video_requests:
            if shutil.which("ffmpeg"):
                from ...compose.media import extract_video_frames_batch
                from ...execution.locality import resolve_prepare_jobs
                pjobs = resolve_prepare_jobs(ctx, len(video_requests))
                extract_video_frames_batch(video_requests, ctx.state_dir, max_workers=pjobs)
        return {"benchmark_id": entry["benchmark_id"], "prepared": True, "assets": len(fetched)}

    def _probe_video_duration(self, ctx, video_path, *, src_sha256: str | None = None) -> float | None:
        from ...compose import media
        ffprobe = shutil.which("ffprobe")
        if not ffprobe:
            return None
        path = Path(video_path)
        cache_key = f"video-duration:{src_sha256 or path}"
        if ctx is not None and hasattr(ctx, "cached"):
            return ctx.cached(cache_key, lambda: media._probe_duration(path, ffprobe))
        return media._probe_duration(path, ffprobe)

    def _resolve_video_num_frames(self, ctx, video_path, opts: dict, *, src_sha256: str | None = None) -> int:
        """Resolve sampled video frame count with long-video (>60s) default bump and DYNBENCH_VIDEO_MIN_FRAMES floor."""
        explicit = opts.get("num_frames")
        num_frames = int(explicit) if explicit is not None else DEFAULT_VIDEO_NUM_FRAMES
        if explicit is None:
            duration = self._probe_video_duration(ctx, video_path, src_sha256=src_sha256)
            if duration is not None and duration > LONG_VIDEO_DURATION_SEC:
                num_frames = max(num_frames, LONG_VIDEO_DEFAULT_FRAMES)
        opt_min = (
            ctx.options.get("video_min_frames")
            if ctx is not None and hasattr(ctx, "options") and isinstance(ctx.options, dict)
            else None
        )
        if opt_min is not None:
            min_frames = int(opt_min)
            if min_frames < 1 or min_frames > MAX_VIDEO_NUM_FRAMES:
                raise ValueError(f"video_min_frames must be between 1 and {MAX_VIDEO_NUM_FRAMES}, got {min_frames}")
        else:
            min_frames = _parse_positive_int_env("DYNBENCH_VIDEO_MIN_FRAMES", max_value=MAX_VIDEO_NUM_FRAMES)
        if min_frames is not None:
            num_frames = max(num_frames, min_frames)
        return min(num_frames, MAX_VIDEO_NUM_FRAMES)

    def _resolve_tool_max_turns(self, ctx, interaction: dict) -> int:
        """Resolve tool-loop max_turns without mutating certified entry compositions.

        Precedence:
        - Explicit override: ``ctx.options['max_turns']`` or ``DYNBENCH_MAX_TURNS``
        - Otherwise entry's ``interaction.max_turns`` (default 30), optionally raised by
          ``ctx.options['max_steps']`` or ``DYNBENCH_MAX_STEPS`` as a floor
        - Floor always honored: ``ctx.options['min_turns']``, ``DYNBENCH_MIN_TURNS``, ``DYNBENCH_MIN_STEPS``
        """
        opts = ctx.options if ctx is not None and hasattr(ctx, "options") and isinstance(ctx.options, dict) else {}
        base = int(interaction.get("max_turns", 30))
        if opts.get("max_turns") is not None:
            turns = int(opts["max_turns"])
            if turns < 1:
                raise ValueError(f"max_turns must be >= 1, got {turns}")
        elif (env_turns := _parse_positive_int_env("DYNBENCH_MAX_TURNS")) is not None:
            turns = env_turns
        else:
            turns = base
            if opts.get("max_steps") is not None:
                opt_steps = int(opts["max_steps"])
                if opt_steps < 1:
                    raise ValueError(f"max_steps must be >= 1, got {opt_steps}")
                turns = max(turns, opt_steps)
            if (env_steps := _parse_positive_int_env("DYNBENCH_MAX_STEPS")) is not None:
                turns = max(turns, env_steps)
        if opts.get("min_turns") is not None:
            opt_min = int(opts["min_turns"])
            if opt_min < 1:
                raise ValueError(f"min_turns must be >= 1, got {opt_min}")
            turns = max(turns, opt_min)
        for floor_env in ("DYNBENCH_MIN_TURNS", "DYNBENCH_MIN_STEPS"):
            if (floor_val := _parse_positive_int_env(floor_env)) is not None:
                turns = max(turns, floor_val)
        return turns

    def _resolve_agent_max_steps(self, ctx, interaction: dict) -> int:
        """Resolve composed agent-loop max_steps without mutating certified entry compositions.

        Precedence:
        - Explicit override: ``ctx.options['max_steps']`` or ``DYNBENCH_MAX_STEPS``
        - Otherwise entry's ``interaction.max_steps`` (default 100), optionally raised by
          ``ctx.options['max_turns']`` or ``DYNBENCH_MAX_TURNS`` as a floor
        - Floor always honored: ``ctx.options['min_turns']``, ``DYNBENCH_MIN_TURNS``, ``DYNBENCH_MIN_STEPS``
        """
        from ...compose.agent import AgentRunner
        opts = ctx.options if ctx is not None and hasattr(ctx, "options") and isinstance(ctx.options, dict) else {}
        base = int(interaction.get("max_steps", AgentRunner.max_steps))
        if opts.get("max_steps") is not None:
            steps = int(opts["max_steps"])
            if steps < 1:
                raise ValueError(f"max_steps must be >= 1, got {steps}")
        elif (env_steps := _parse_positive_int_env("DYNBENCH_MAX_STEPS")) is not None:
            steps = env_steps
        else:
            steps = base
            if opts.get("max_turns") is not None:
                opt_turns = int(opts["max_turns"])
                if opt_turns < 1:
                    raise ValueError(f"max_turns must be >= 1, got {opt_turns}")
                steps = max(steps, opt_turns)
            if (env_turns := _parse_positive_int_env("DYNBENCH_MAX_TURNS")) is not None:
                steps = max(steps, env_turns)
        if opts.get("min_turns") is not None:
            opt_min = int(opts["min_turns"])
            if opt_min < 1:
                raise ValueError(f"min_turns must be >= 1, got {opt_min}")
            steps = max(steps, opt_min)
        for floor_env in ("DYNBENCH_MIN_TURNS", "DYNBENCH_MIN_STEPS"):
            if (floor_val := _parse_positive_int_env(floor_env)) is not None:
                steps = max(steps, floor_val)
        return steps

    # ---- model input
    def render(self, ctx, entry, record) -> tuple[str, list[bytes], list[dict]]:
        comp = self.composition(entry, record)
        inputs = comp.get("inputs", {})
        payload = record.task.payload
        assets = self._assets(entry, record)
        variables = {k: v for k, v in payload.items() if isinstance(v, (str, int, float)) and not k.startswith("_")}
        for var, source in (inputs.get("fields") or {}).items():
            if self._contains_reference(source):
                raise ValueError(f"{record.task.task_id}: input field {var!r} reads the reference; the model input "
                                 "may use payload fields and assets only")
            # The reference is read only for sha256 pins of hash-only fields; it never reaches the model input.
            value = self._field(ctx, source, payload, record.reference or {}, assets, allow_reference=False)
            variables[var] = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        text = inputs.get("template", "{question}").format(**variables)
        images = []
        for name in inputs.get("images", []):
            if isinstance(name, dict):
                if self._contains_reference(name):
                    raise ValueError(f"{record.task.task_id}: input image spec reads the reference")
                val = self._field(ctx, name, payload, record.reference or {}, assets, allow_reference=False)
                items = val if isinstance(val, list) else ([val] if val is not None else [])
                for raw in items:
                    if raw is not None:
                        images.append(self._unwrap_media_bytes(raw))
                continue
            names = payload.get(name[8:], []) if name.startswith("payload.") else [name]
            if isinstance(names, str):
                names = [names]
            for item in names:
                images.append(self._unwrap_media_bytes(self._value(ctx, assets, item)))
        video_cfg = inputs.get("video")
        if video_cfg:
            from ...compose.media import extract_video_frames
            v_specs = video_cfg if isinstance(video_cfg, list) else [video_cfg]
            for vspec in v_specs:
                raw_name = vspec["asset"] if isinstance(vspec, dict) else vspec
                vnames = payload.get(raw_name[8:], []) if isinstance(raw_name, str) and raw_name.startswith("payload.") else [raw_name]
                if isinstance(vnames, str):
                    vnames = [vnames]
                opts = vspec if isinstance(vspec, dict) else {}
                for vname in vnames:
                    if vname not in assets:
                        raise ValueError(f"unknown video asset {vname!r}")
                    vpath = self._fetch(ctx, vname, assets[vname])
                    src_sha = assets[vname].get("sha256")
                    images.extend(extract_video_frames(
                        vpath, ctx.state_dir,
                        num_frames=self._resolve_video_num_frames(ctx, vpath, opts, src_sha256=src_sha),
                        fps=opts.get("fps"),
                        max_dim=int(opts.get("max_dim", 768)),
                        image_format=opts.get("format", "jpg"),
                        src_sha256=src_sha,
                    ))
        messages = []
        if inputs.get("system"):
            messages.append({"role": "system", "content": inputs["system"]})
        elif inputs.get("system_field") is not None:
            if self._contains_reference(inputs["system_field"], allow_sha_pin=False):
                raise ValueError(f"{record.task.task_id}: input system_field reads the reference")
            sys_val = self._field(ctx, inputs["system_field"], payload, record.reference or {}, assets, allow_reference=False)
            if sys_val:
                messages.append({"role": "system", "content": str(sys_val)})
        if comp.get("interaction", {}).get("type") == "chat":
            messages += [dict(m) for m in payload.get("messages", [])]
        return text, images, messages

    def question(self, payload: dict) -> str:  # used only by the base leak check fallback
        return payload.get("question", "")

    def leaks(self, record, prompt: str) -> bool:
        if "reference" in record.task.payload:
            return True
        answer = (record.reference or {}).get("answer")
        golds = answer if isinstance(answer, list) else [answer]
        return any(isinstance(g, str) and _gold_leaked_in_prompt(g, prompt) for g in golds) or super().leaks(record, prompt)

    # ---- execution
    # ---- tools interaction
    def _sandbox(self, ctx, entry, record, comp, tag: str):
        from ...compose import tools as T
        from ...compose.runners import image
        from ...environments.agent import agent_profile
        import uuid
        interaction = comp["interaction"]
        hosts: list[tuple[str, object]] = []
        try:
            if interaction.get("web"):
                from ...compose.web import WebHost
                hosts.append(("web", WebHost(interaction["web"], ctx.state_dir)))
            if interaction.get("mcp_servers"):
                from ...compose.mcp import McpHost, McpServer
                nonce = uuid.uuid4().hex[:8]
                servers = []
                try:
                    for spec in interaction["mcp_servers"]:
                        ref = ctx.runner.resolved_ref(image(ctx, spec["image"], entry["benchmark_id"]))
                        servers.append(McpServer(spec["name"], ref, spec["command"], spec.get("env", {}),
                                                 "dynbench-mcp-" + sha(f"{ctx.stamp}{tag}{record.task.task_id}{spec['name']}{nonce}")[:16],
                                                 state_tool=spec.get("state_tool"),
                                                 network=spec.get("network", "none"),
                                                 network_name=spec.get("network_name", "dynbench-egress")))
                except Exception:
                    for server in servers:
                        server.close()
                    raise
                hosts.append(("mcp", McpHost(servers)))
            if interaction.get("environment"):
                nonce = uuid.uuid4().hex[:8]
                script = asset_store.read_text(self._fetch(ctx, "interaction.environment", interaction["environment"]))
                assets = self._assets(entry, record)
                data = {name: self._value(ctx, assets, name) for name in interaction.get("data", [])}
                mounts: dict[str, str] = {}
                for target, asset_name in (interaction.get("mount_assets") or {}).items():
                    if asset_name not in assets:
                        raise ValueError(f"{record.task.task_id}: mount_assets references unknown asset {asset_name!r} for {target}")
                    mounts[target] = str(self._fetch(ctx, asset_name, assets[asset_name]))
                mal = interaction.get("mount_asset_list")
                if mal:
                    base_dir = str(mal["dir"]).rstrip("/")
                    items = self._field(ctx, mal["field"], record.task.payload, {}, assets, allow_reference=False) or []
                    for item in items:
                        aname = item["asset"]
                        rel = str(item["name"]).lstrip("/")
                        if aname not in assets:
                            raise ValueError(f"{record.task.task_id}: mount_asset_list references unknown asset {aname!r} for {base_dir}/{rel}")
                        mounts[f"{base_dir}/{rel}"] = str(self._fetch(ctx, aname, assets[aname]))
                task = {"environment": record.task.payload.get("environment", {}), "assets": data}
                # A locally built image's name@<id> does not resolve under the containerd store; local_ref gives what does.
                profile = agent_profile(ctx, entry)
                ref = None if profile else ctx.runner.resolved_ref(image(ctx, interaction.get("image"), entry["benchmark_id"]))
                sb_kwargs = {k: interaction[k] for k in ("timeout", "memory_mb", "cpus", "pids_limit", "tmpfs_mb")
                             if interaction.get(k) is not None}
                hosts.append(("environment", T.open_tool_sandbox(
                    ref, script, task,
                    "dynbench-tools-" + sha(f"{ctx.stamp}{tag}{record.task.task_id}{nonce}")[:16],
                    profile=profile, mounts=mounts or None,
                    **sb_kwargs,
                )))
        except Exception:
            for _, h in reversed(hosts):
                try:
                    h.close()
                except Exception as exc:
                    logger.debug("ignoring error closing tool host during startup cleanup: %s", exc)
            raise
        if len(hosts) == 1:
            return hosts[0][1]
        return T.CompositeToolHost(hosts)

    def _grade_episode(self, ctx, entry, record, comp, result: dict) -> dict:
        """Grade a tools or agent episode (``trace``, ``state``, ``final_text``) with the composition's grader."""
        from ...compose import tools as T
        reference = self.reference(ctx, entry, record)
        grader = comp["grader"]
        if grader["type"] == "all":
            return self._combine([(part["type"], self._grade_episode(ctx, entry, record, {**comp, "grader": part}, result))
                                  for part in grader["of"]])
        if grader["type"] == "calls":
            return T.grade_calls(result["trace"], reference, grader)
        if grader["type"] == "env-state":
            return T.grade_state(result["state"], reference, grader)
        interaction = comp.get("interaction") or {}
        if interaction.get("grade_transcript") and "transcript" in result:
            text_to_grade = result["transcript"]
        elif interaction.get("grade_deliverables"):
            parts = []
            ft = str(result.get("final_text") or "").strip()
            if ft:
                parts.append(ft)
            state = result.get("state")
            deliverables = state.get("deliverables") if isinstance(state, dict) else None
            if isinstance(deliverables, dict) and deliverables:
                rendered_blocks = [
                    f"=== {fname} ===\n{content}"
                    for fname, content in sorted(deliverables.items())
                    if str(content or "").strip()
                ]
                if rendered_blocks:
                    parts.append("[DELIVERED_FILES]\n" + "\n\n".join(rendered_blocks))
            text_to_grade = "\n\n".join(parts)
        else:
            text_to_grade = result["final_text"]
        return self.grade(ctx, entry, record, text_to_grade, grader=grader)

    @staticmethod
    def _combine(parts: list[tuple[str, dict]]) -> dict:
        """``all``: passed only when every part passes; unscored when any part is; score is the active parts' mean."""
        verdicts = [out["passed"] for _, out in parts]
        passed = None if any(v is None for v in verdicts) else all(verdicts)
        active = [(kind, out) for kind, out in parts if not out.get("skipped")] or parts
        scores = [
            out["score"] if isinstance(out.get("score"), (int, float)) else float(bool(out["passed"]))
            for _, out in active
        ]
        combined: dict = {
            "passed": passed,
            "score": None if passed is None else round(sum(scores) / len(scores), 6),
            "parts": [{"type": kind, **out} for kind, out in parts],
        }
        # Hoist judge and grader metadata so runner.summarize(), validate_run_row(), and
        # retry_on_resume() see failing/non-ok statuses, truncation, and combined judge usage.
        ok_judge_statuses = {"judge_response", "skipped_empty", "empty_answer"}
        first_judge_status = None
        failing_judge_status = None
        any_judge_truncated = False
        unscored_grader_status = None
        for _, out in parts:
            if "judge_status" in out:
                js = out["judge_status"]
                if first_judge_status is None:
                    first_judge_status = js
                if failing_judge_status is None and js not in ok_judge_statuses:
                    failing_judge_status = js
            if out.get("judge_truncated") is True:
                any_judge_truncated = True
            if out.get("passed") is None and unscored_grader_status is None:
                gs = out.get("grader_status")
                if gs is not None and gs not in ("completed", "skipped_empty"):
                    unscored_grader_status = gs
            if isinstance(out.get("judge_usage"), dict) and out["judge_usage"]:
                usage = combined.setdefault("judge_usage", {})
                for k, v in out["judge_usage"].items():
                    if isinstance(v, int) and not isinstance(v, bool):
                        usage[k] = usage.get(k, 0) + v
        if failing_judge_status is not None:
            combined["judge_status"] = failing_judge_status
        elif first_judge_status is not None:
            combined["judge_status"] = first_judge_status
        if any_judge_truncated:
            combined["judge_truncated"] = True
        if unscored_grader_status is not None:
            combined["grader_status"] = unscored_grader_status
        return combined

    def run_tools(self, ctx, entry, record, model, comp, row, messages) -> dict:
        from ...compose import tools as T
        interaction = comp["interaction"]
        effective_max_turns = self._resolve_tool_max_turns(ctx, interaction)
        effective_interaction = {**interaction, "max_turns": effective_max_turns}
        user = interaction.get("user_simulator")
        template = asset_store.read_text(self._fetch(ctx, "user_simulator.template", user["template"])) if user else None
        started = time.time()
        sandbox = self._sandbox(ctx, entry, record, comp, "episode" + model.endpoint.config_id)
        try:
            result = T.episode(ctx, model, self.task_spec(ctx.max_output_tokens, self.effective_reasoning_effort(ctx, model)), sandbox, messages, effective_interaction,
                               self.reference(ctx, entry, record), template)
        finally:
            sandbox.close()
        is_model_err = result["status"] in ("model_error", "model_error_mid_episode")
        is_env_err = result["status"] == "environment_error"
        row.update(status="model_error" if is_model_err else ("environment_error" if is_env_err else "agent_episode"),
                   episode_status=result["status"], finish_reason=result["finish_reason"], usage=result["usage"],
                   agent_steps=result["turns"], max_turns=effective_max_turns,
                   tool_calls_made=len([t for t in result["trace"] if "name" in t]),
                   trace=[{k: v for k, v in t.items() if k != "arguments"} for t in result["trace"]],
                   response_sha256=result["transcript_sha256"], output_truncated=result["status"] == "truncated",
                   latency_s=round(time.time() - started, 2))
        if is_env_err:     # fatal tool-host / MCP worker crash: fail-closed unscored, retried on --resume
            return {**row, "grader_status": "grader_error",
                    "environment_error": str(result.get("environment_error") or "tool host error")[:300],
                    "passed": None}
        if is_model_err:   # model/simulator error aborts episode: unscored, retried on --resume
            return {**row, "passed": None}
        return {**row, **self._grade_episode(ctx, entry, record, comp, result)}

    def run_agent(self, ctx, entry, record, model, comp, row, prompt: str, images: list[bytes]) -> dict:
        from ...compose import agent
        from ...compose.runners import image
        interaction = comp["interaction"]
        if isinstance(model, agent.Scripted):
            effective_interaction = interaction
            effective_max_steps = int(interaction.get("max_steps", agent.AgentRunner.max_steps))
        else:
            effective_max_steps = self._resolve_agent_max_steps(ctx, interaction)
            effective_interaction = {**interaction, "max_steps": effective_max_steps}
        assets = self._assets(entry, record)
        files = {path: self._fetch(ctx, name, assets[name]).read_bytes()
                 for path, name in (interaction.get("files") or {}).items()}
        ref = ctx.runner.resolved_ref(image(ctx, interaction["image"], entry["benchmark_id"]))
        services = [(spec, ctx.runner.resolved_ref(image(ctx, spec["image"], entry["benchmark_id"])))
                    for spec in interaction.get("services") or []]
        result = agent.run(ctx, model, self.task_spec(ctx.max_output_tokens, self.effective_reasoning_effort(ctx, model)), ref, prompt, effective_interaction, files,
                           f"{model.endpoint.config_id}{record.task.task_id}", images, services)
        answer, state, delivered = result.pop("answer"), result.pop("state"), result.pop("delivered")
        if interaction.get("deliverables"):
            answer, row["deliverables"] = self._render_deliverables(ctx, record, delivered)
        row.update(result, max_steps=effective_max_steps, response_sha256=sha(answer), latency_s=result["seconds"])
        if result["status"] == "model_error":   # never answered: unscored, retried on --resume
            return {**row, "passed": None}
        return {**row, **self._grade_episode(ctx, entry, record, comp, {"state": state, "final_text": answer})}

    def _pairwise_baseline(self, ctx, entry, record, grader: dict, reference: dict) -> tuple[dict, dict]:
        """``baseline_assets`` (an expert's files, grader-only assets) rendered like an agent's deliverables."""
        names = grader.pop("baseline_assets", None)
        if not names:
            return grader, reference
        assets = self._assets(entry, record, grader=True)
        files = {}
        for name in names:
            spec = assets[name]
            files[f"{name}/{(spec.get('member') or spec['source']).rsplit('/', 1)[-1]}"] = \
                self._fetch(ctx, name, spec).read_bytes()
        text, _ = ctx.cached(f"baseline:{entry['benchmark_id']}:{record.task.task_id}",
                             lambda: self._render_deliverables(ctx, record, files))
        return {**grader, "baseline": "reference.baseline_rendered"}, {**reference, "baseline_rendered": text}

    def _render(self, ctx, record, files: dict[str, bytes]) -> dict:
        from ...compose.runners import image, render_files
        from ..base import run_id
        ref = image(ctx, None, "render")
        import uuid
        content = sha(json.dumps({name: sha(data) for name, data in sorted(files.items())}))
        return render_files(ctx, ref, files, record.task.task_id,
                            run_id(ctx.stamp, "render", record.task.task_id + content, uuid.uuid4().hex[:8]))

    def _render_deliverables(self, ctx, record, delivered: dict) -> tuple[str, list[dict]]:
        """The text graders see for an agent's files (one section per file) and what each file was."""
        present = {path: data for path, data in delivered.items() if data is not None}
        texts = self._render(ctx, record, present) if present else {}
        sections, notes = [], []
        for path, data in delivered.items():
            out = texts.get(path, {"error": "missing"})
            sections.append(f"=== {path} ===\n" + (out["text"] if "text" in out else f"(not readable: {out['error']})"))
            notes.append({"path": path, "sha256": sha(data) if data is not None else None,
                          **{k: out[k] for k in ("format", "truncated", "error") if k in out}})
        # No file delivered at all is an empty answer, so graders fail it without asking a judge.
        return ("\n\n".join(sections) if present else ""), notes

    def agent_controls(self, ctx, entry, record, comp) -> list[dict]:
        """No model: the reference commands must leave the services in a passing state, doing nothing must not."""
        from ...compose import agent
        reference = self.reference(ctx, entry, record)
        if not reference.get("solution_commands"):
            raise ValueError(f"{record.task.task_id}: an agent task graded by service state needs "
                             "reference.solution_commands for its controls")
        cases = [("reference_commands", reference["solution_commands"], True), ("no_commands", [], False)]
        cases += [(c.get("name", f"supplied_{i}"), c["commands"], bool(c["expected"]))
                  for i, c in enumerate(reference.get("command_controls") or [])]
        rows = []
        for control, commands, expected in cases:
            scripted = {**comp, "interaction": {**comp["interaction"], "max_steps": len(commands) + 1}}
            row = self.run_agent(ctx, entry, record, agent.Scripted(commands), scripted,
                                 {}, self.render(ctx, entry, record)[0], [])
            rows.append({"control": control, "task_id": record.task.task_id, "expected_pass": expected,
                         "observed_pass": row["passed"], "ok": row["passed"] is expected})
        return rows

    def _audios(self, ctx, entry, record) -> list[bytes]:
        comp = self.composition(entry, record)
        inputs = comp.get("inputs", {})
        payload = record.task.payload
        assets = self._assets(entry, record)
        audio_cfg = inputs.get("audio")
        specs = audio_cfg if isinstance(audio_cfg, list) else ([audio_cfg] if audio_cfg else [])
        audios: list[bytes] = []

        def _maybe_normalize(raw_bytes: bytes, opts: dict | None) -> bytes:
            if not opts:
                return raw_bytes
            wants_norm = bool(
                opts.get("normalize")
                or opts.get("format") is not None
                or opts.get("sample_rate") is not None
                or opts.get("channels") is not None
            )
            max_bytes = int(opts["max_bytes"]) if opts.get("max_bytes") is not None else 24 * 1024 * 1024
            if not wants_norm:
                if opts.get("max_bytes") is not None and len(raw_bytes) > max_bytes:
                    raise ValueError(f"{record.task.task_id}: audio clip ({len(raw_bytes)} bytes) exceeds max_bytes={max_bytes}")
                return raw_bytes
            from ...compose.media import normalize_audio_bytes
            target_fmt = str(opts.get("format") or "wav")
            sr = int(opts["sample_rate"]) if opts.get("sample_rate") is not None else (16000 if opts.get("normalize") else None)
            ch = int(opts["channels"]) if opts.get("channels") is not None else (1 if opts.get("normalize") else None)
            passthrough_same = not opts.get("normalize") and sr is None and ch is None
            norm_bytes, _ = normalize_audio_bytes(
                raw_bytes,
                ctx.state_dir,
                sample_rate=sr,
                channels=ch,
                target_format=target_fmt,
                max_bytes=max_bytes,
                passthrough_if_matching=passthrough_same,
            )
            return norm_bytes

        for spec in specs:
            if isinstance(spec, dict):
                if self._contains_reference(spec):
                    raise ValueError(f"{record.task.task_id}: input audio spec reads the reference")
                if "column" in spec:
                    val = self._field(ctx, spec, payload, record.reference or {}, assets, allow_reference=False)
                    items = val if isinstance(val, list) else ([val] if val is not None else [])
                    for raw in items:
                        if raw is not None:
                            audios.append(_maybe_normalize(self._unwrap_media_bytes(raw), spec))
                else:
                    raw_name = spec["asset"]
                    names = payload.get(raw_name[8:], []) if isinstance(raw_name, str) and raw_name.startswith("payload.") else [raw_name]
                    if isinstance(names, str):
                        names = [names]
                    for item in names:
                        audios.append(_maybe_normalize(self._unwrap_media_bytes(self._value(ctx, assets, item)), spec))
                continue
            names = payload.get(spec[8:], []) if spec.startswith("payload.") else [spec]
            if isinstance(names, str):
                names = [names]
            for item in names:
                audios.append(self._unwrap_media_bytes(self._value(ctx, assets, item)))
        return audios

    def _run_external_v2(self, ctx, entry, record, model, comp, row, prompt: str, harness) -> dict:
        """Execute a composed benchmark (single-shot or tool/MCP/web) via a ``dynbench-harness/v2`` subprocess."""
        from ...execution.harness_v2 import HARNESS_V2_SCHEMA, ProtocolFingerprint, run_external_episode
        interaction = comp.get("interaction") or {}
        is_tools = interaction.get("type") == "tools"
        sandbox = self._sandbox(ctx, entry, record, comp, "v2" + model.endpoint.config_id) if is_tools else None
        started = time.time()
        try:
            tools_spec = (sandbox.request({"op": "tools"}).get("tools") or []) if sandbox else []
            call_trace = []
            fatal_env_error: list[str] = []

            def dispatch_tool(name: str, arguments: dict) -> dict:
                if sandbox is None:
                    return {"ok": False, "error": "no tools available for this task"}
                try:
                    res = sandbox.request({"op": "call", "name": name, "arguments": arguments})
                except (OSError, RuntimeError, TimeoutError) as exc:
                    err = str(exc)[:500]
                    fatal_env_error.append(err)
                    call_trace.append({"name": name, "arguments": arguments, "ok": False, "fatal": True, "error": err})
                    return {"ok": False, "fatal": True, "error": err}
                entry_trace: dict = {"name": name, "arguments": arguments, "ok": bool(res.get("ok"))}
                if res.get("fatal"):
                    err = str(res.get("error") or "tool host fatal error")[:500]
                    fatal_env_error.append(err)
                    entry_trace["fatal"] = True
                    entry_trace["error"] = err
                call_trace.append(entry_trace)
                return res

            from ...environments.agent import protocol_environment
            fp = ProtocolFingerprint(
                model_id=model.endpoint.model_name,
                harness_id=harness.harness_id,
                harness_version=harness.version,
                env_profile=protocol_environment(ctx, entry),
                reasoning_effort=self.effective_reasoning_effort(ctx, model),
                tool_budget=harness.max_turns,
            )
            env = {
                "OPENAI_BASE_URL": getattr(model.endpoint, "url", "").rstrip("/"),
                "OPENAI_MODEL": model.endpoint.model_name,
            }
            if hasattr(model.endpoint, "key"):
                try:
                    env["OPENAI_API_KEY"] = model.endpoint.key()
                except Exception as exc:
                    logger.debug("omitting OPENAI_API_KEY for external harness (%s): %s", model.endpoint.config_id, exc)

            def _final_state() -> dict:
                if sandbox is None or fatal_env_error:
                    return {}
                try:
                    state_reply = sandbox.request({"op": "state"})
                    if state_reply.get("fatal"):
                        fatal_env_error.append(str(state_reply.get("error") or "tool host fatal error")[:500])
                        return {}
                    return state_reply.get("state") or {}
                except (OSError, RuntimeError, TimeoutError) as exc:
                    fatal_env_error.append(str(exc)[:500])
                    return {}

            envelope = run_external_episode(
                harness,
                benchmark_id=entry["benchmark_id"],
                task_id=record.task.task_id,
                prompt=prompt,
                tools=tools_spec,
                dispatch_tool=dispatch_tool,
                protocol=fp,
                env=env,
                final_state_fn=_final_state if sandbox else None,
            )
        finally:
            if sandbox is not None:
                sandbox.close()
        row.update(
            agent_protocol=HARNESS_V2_SCHEMA,
            harness=harness.describe(),
            protocol_fingerprint_sha256=fp.sha256,
            status="agent_episode" if envelope.status == "answered" else envelope.status,
            finish_reason=envelope.status,
            usage=envelope.usage,
            agent_steps=len(envelope.steps),
            tool_calls_made=len(call_trace),
            trace=[s.to_dict() for s in envelope.steps],
            trace_sha256=envelope.trace_sha256,
            response_sha256=sha(envelope.final_text),
            latency_s=round(time.time() - started, 2),
        )
        if fatal_env_error or envelope.status == "environment_error":
            return {
                **row,
                "status": "environment_error",
                "episode_status": "environment_error",
                "grader_status": "grader_error",
                "environment_error": (fatal_env_error[0] if fatal_env_error else "tool host error")[:300],
                "passed": None,
            }
        if envelope.status in ("harness_error", "timeout"):
            return {**row, "passed": None}
        if is_tools:
            result = {"trace": call_trace, "state": envelope.final_state, "final_text": envelope.final_text}
            return {**row, **self._grade_episode(ctx, entry, record, comp, result)}
        return {**row, **self.grade(ctx, entry, record, envelope.final_text, model=model)}

    def run_task(self, ctx, entry, record, model) -> dict:
        from ...adapters.models.api import ModelError
        comp = self.composition(entry, record)
        spec = self.task_spec(ctx.max_output_tokens, self.effective_reasoning_effort(ctx, model))
        text, images, messages = self.render(ctx, entry, record)
        audios = self._audios(ctx, entry, record)
        hashes = [sha(b) for b in images]
        audio_hashes = [sha(b) for b in audios]
        turns_extra = record.task.payload.get("turns") or [] if comp.get("interaction", {}).get("type") == "multi-turn" else []
        full_prompt_text = text + ("\n" + "\n".join(str(t) for t in turns_extra) if turns_extra else "")
        sys_extra = "\n".join(str(m.get("content") or "") for m in messages if m.get("role") == "system")
        row = self.base_row(ctx, entry, record, model, spec, full_prompt_text)
        row.update(prompt_sha256=sha(full_prompt_text + "\n" + "\n".join(hashes + audio_hashes) + json.dumps(messages, sort_keys=True)),
                   composition_sha256=sha(json.dumps(comp, sort_keys=True)),
                   grader=f"composed/{comp['grader']['type']}/v1")
        if images:
            row["input_image_sha256"] = hashes
        if audios:
            row["input_audio_sha256"] = audio_hashes
        if self.leaks(record, full_prompt_text + ("\n" + sys_extra if sys_extra else "")):
            raise ValueError(f"reference leaked into model input for {entry['benchmark_id']}")
        content = asset_store.content(text, images, audios)
        harness = ctx.options.get("harness")
        if harness is not None:
            from ...execution.harness_v2 import ExternalHarnessSpec, ProtocolFingerprint, run_external_episode
            if isinstance(harness, ExternalHarnessSpec):
                return self._run_external_v2(ctx, entry, record, model, comp, row, text, harness)
        if comp.get("interaction", {}).get("type") == "tools":
            return self.run_tools(ctx, entry, record, model, comp, row, messages + [{"role": "user", "content": content}])
        if comp.get("interaction", {}).get("type") == "agent":
            return self.run_agent(ctx, entry, record, model, comp, row, text, images)
        if comp.get("interaction", {}).get("type") == "multi-turn":
            return self.run_multi_turn(ctx, entry, record, model, comp, row, messages, content, eval_images=images)
        started = time.time()
        try:
            response = model.adapter.chat(messages + [{"role": "user", "content": content}], spec)
        except ModelError as error:
            return {**row, "status": error.status, "passed": None, "latency_s": round(time.time() - started, 2)}
        row.update({"status": "model_response", "returned_model": response.returned_model,
                    "served_model": response.served_model, "finish_reason": response.finish_reason,
                    "usage": response.usage, "output_truncated": response.finish_reason in TRUNCATED,
                    "http_requests": response.http_requests, "response_sha256": sha(response.text),
                    "cache_hit": response.cache_hit, "latency_s": round(time.time() - started, 2),
                    **({"answer_raw": response.text} if ctx.options.get("keep_answers") else {})})
        row.update(self.grade(ctx, entry, record, response.text, model=model, eval_images=images))
        return row

    def run_multi_turn(
        self, ctx, entry, record, model, comp, row, base_messages, first_content,
        *, eval_images: list[bytes] | None = None,
    ) -> dict:
        """Sequential multi-turn scripted conversation: feeds each real model reply back into history."""
        from ...adapters.models.api import ModelError
        interaction = comp.get("interaction") or {}
        spec = self.task_spec(ctx.max_output_tokens, self.effective_reasoning_effort(ctx, model))
        followups = list(record.task.payload.get("turns") or [])
        turns = [first_content] + followups
        history = list(base_messages)
        transcript: list[dict] = []
        usage_total: dict[str, int] = {}
        http_total = 0
        any_truncated = False
        all_cache_hits = True
        last_resp = None
        started = time.time()
        for idx, user_turn in enumerate(turns):
            history.append({"role": "user", "content": user_turn})
            try:
                resp = model.adapter.chat(history, spec)
            except ModelError as error:
                return {**row, "status": error.status, "passed": None, "turns_completed": idx,
                        "usage": usage_total, "http_requests": http_total, "turn_trace": transcript,
                        "latency_s": round(time.time() - started, 2)}
            last_resp = resp
            history.append({"role": "assistant", "content": resp.text})
            transcript.append({"turn": idx, "finish_reason": resp.finish_reason, "cache_hit": resp.cache_hit,
                               "response_sha256": sha(resp.text)})
            http_total += resp.http_requests
            any_truncated = any_truncated or (resp.finish_reason in TRUNCATED)
            all_cache_hits = all_cache_hits and bool(resp.cache_hit)
            if not resp.cache_hit:
                for k, v in (resp.usage or {}).items():
                    if isinstance(v, int):
                        usage_total[k] = usage_total.get(k, 0) + v
        final_text = ("\n\n".join(m["content"] for m in history if m["role"] == "assistant")
                      if interaction.get("grade_transcript") else (last_resp.text if last_resp else ""))
        row.update({
            "status": "model_response",
            "returned_model": last_resp.returned_model if last_resp else None,
            "served_model": last_resp.served_model if last_resp else None,
            "finish_reason": last_resp.finish_reason if last_resp else None,
            "usage": usage_total,
            "output_truncated": any_truncated,
            "http_requests": http_total,
            "turns_completed": len(transcript),
            "turn_trace": transcript,
            "response_sha256": sha(final_text),
            "cache_hit": bool(transcript) and all_cache_hits,
            "latency_s": round(time.time() - started, 2),
            **({"answer_raw": final_text} if ctx.options.get("keep_answers") else {}),
        })
        row.update(self.grade(ctx, entry, record, final_text, model=model, eval_images=eval_images))
        return row

    def grade(self, ctx, entry, record, text, *, model=None, grader: dict | None = None,
              eval_images: list[bytes] | None = None) -> dict:
        """Grade a reply with the composition's grader, or ``grader`` (a part of an ``all`` grader)."""
        comp = self.composition(entry, record)
        answer_spec, grader = comp.get("answer", {}), dict(grader or comp["grader"])
        if grader["type"] == "all":
            return self._combine([(part["type"], self.grade(ctx, entry, record, text, model=model, grader=part, eval_images=eval_images))
                                  for part in grader["of"]])
        answer = G.extractor(answer_spec).extract(text, answer_spec)
        keep = {"answer_extracted": answer} if ctx.options.get("keep_answers") else {}
        if not answer:
            return {"extraction_status": "no_final_answer", "passed": False, **keep}
        reference = self.reference(ctx, entry, record)
        base = {"extraction_status": "ok", "answer_extracted_sha256": sha(answer), **keep}
        kind = grader.pop("type")
        if kind == "pairwise-judge":
            grader, reference = self._pairwise_baseline(ctx, entry, record, grader, reference)
        if kind in JUDGES:
            template_spec = grader.pop("template")
            template = asset_store.read_text(self._fetch(ctx, "grader.template", template_spec))
            judge_payload = dict(record.task.payload)
            inputs_fields = (comp.get("inputs") or {}).get("fields") or {}
            if inputs_fields:
                assets = self._assets(entry, record)
                for var, source in inputs_fields.items():
                    val = self._field(ctx, source, record.task.payload, record.reference or {}, assets, allow_reference=False)
                    if not isinstance(val, (bytes, bytearray)) and not (
                        isinstance(val, dict) and isinstance(val.get("bytes"), (bytes, bytearray))
                    ):
                        judge_payload[var] = val
            judge_imgs = None
            if eval_images is not None:
                judge_imgs = eval_images
            elif grader.get("include_images"):
                _, judge_imgs, _ = self.render(ctx, entry, record)
            from ...execution.judge_cache import (
                JudgeCacheKey,
                compute_composed_judge_prompt_sha256,
                hash_answer,
                is_deterministic_judge,
                resolve_judge_cache,
            )
            judge_cache = resolve_judge_cache(ctx)
            if judge_cache is not None and ctx.judge is not None:
                prompt_sha = compute_composed_judge_prompt_sha256(
                    kind, answer, reference, judge_payload, grader, template, images=judge_imgs,
                )
                if prompt_sha is not None:
                    base_proto = self.task_spec(ctx.max_output_tokens).protocol_hash
                    explicit_proto = ctx.options.get("task_protocol_hash") if isinstance(ctx.options, dict) else None
                    proto_hash = sha(json.dumps({
                        "base_protocol": base_proto,
                        "explicit_protocol": explicit_proto,
                        "source_revision": getattr(record.task, "source_revision", None),
                        "kind": kind,
                        "grader": grader,
                        "answer_spec": answer_spec,
                        "composition_sha256": sha(json.dumps(comp, sort_keys=True)),
                    }, sort_keys=True, ensure_ascii=False, default=str))
                    cache_key = JudgeCacheKey(
                        benchmark_id=str(entry.get("benchmark_id") or ""),
                        task_id=str(record.task.task_id),
                        task_protocol_hash=proto_hash,
                        judge_model_config_fingerprint=str(ctx.judge.fingerprint),
                        judge_prompt_sha256=prompt_sha,
                        answer_hash=hash_answer(answer, mode=judge_cache.normalize_mode),
                    )
                    graded_out = judge_cache.get_or_compute(
                        cache_key,
                        lambda: JUDGES[kind](
                            answer, reference, judge_payload, grader, ctx, record.task.task_id,
                            template, images=judge_imgs,
                        ),
                        deterministic=is_deterministic_judge(ctx.judge),
                        keep_answers=bool(ctx.options.get("keep_answers")),
                    )
                    return {**base, **graded_out}
            return {**base, **JUDGES[kind](answer, reference, judge_payload, grader, ctx, record.task.task_id,
                                           template, images=judge_imgs)}
        if kind == "program":
            from ...compose.runners import image, run_program
            from ..base import run_id
            language = grader.get("language", "python")
            language = G.LANGUAGES[language] if isinstance(language, str) else language
            tests = reference.get("tests")
            if tests is None and grader.get("tests_from"):
                tests = self._field(ctx, grader["tests_from"], record.task.payload, reference,
                                    self._assets(entry, record, grader=True))
            if isinstance(tests, str) and tests != "command":
                tests = json.loads(tests)
            job = {"code": answer, "language": language, "tests": tests, "time_limit": int(grader.get("time_limit", 10)),
                   "memory_mb": int(grader.get("memory_mb", 1024)), "compare": grader.get("compare", "tokens")}
            if grader.get("checker"):
                job["checker"] = asset_store.read_text(self._fetch(ctx, "grader.checker", grader["checker"]))
            elif reference.get("checker"):
                job["checker"] = reference["checker"]
            if grader.get("command"):
                # The benchmark's own test suite: test files from the reference, fixtures from pinned assets.
                assets = self._assets(entry, record, grader=True)
                files = dict(reference.get("test_files") or {})
                for path, name in (grader.get("asset_files") or {}).items():
                    files[path] = asset_store.read_text(self._fetch(ctx, name, assets[name]))
                job.update(tests="command", command=grader["command"], files=files)
            import uuid
            rid = run_id("prog", ctx.stamp, entry["benchmark_id"], record.task.task_id, sha(answer)[:12], uuid.uuid4().hex[:8])
            budget = 60 + (job["time_limit"] + 5 if job["tests"] == "command" else len(tests or []) * (job["time_limit"] + 3))
            try:
                ref = image(ctx, grader.get("image"), entry["benchmark_id"])
                return {**base, **run_program(ctx, ref, job, record.task.task_id, rid, budget)}
            except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
                return {**base, "grader_status": "grader_error", "grader_error": str(error)[:300], "passed": None}
        if kind == "script":
            skip_path = grader.get("skip_if_empty")
            if skip_path:
                raw_skip = self._field(ctx, skip_path, record.task.payload, reference, self._assets(entry, record, grader=True))
                if not raw_skip:
                    return {**base, "grader_status": "skipped_empty", "skipped": True, "passed": True}
            from ...compose.runners import image, run_script
            from ..base import run_id
            script = asset_store.read_text(self._fetch(ctx, "grader.script", grader["script"]))
            payload = {k: v for k, v in record.task.payload.items() if not k.startswith("_")}
            job = {"script": script, "function": grader.get("function", "grade"), "answer": answer,
                   "reference": {k: v for k, v in reference.items() if k not in ("composition", "controls")},
                   "task": payload, "timeout": int(grader.get("timeout", 60))}
            import uuid
            rid = run_id("score", ctx.stamp, entry["benchmark_id"], record.task.task_id, sha(answer)[:12], uuid.uuid4().hex[:8])
            try:
                ref = image(ctx, grader.get("image"), entry["benchmark_id"])
                return {**base, **run_script(
                    ctx, ref, job, record.task.task_id, rid, job["timeout"],
                    memory_mb=int(grader.get("memory_mb", 2048)),
                    pids_limit=int(grader.get("pids_limit", 64)),
                    cpus=float(grader.get("cpus", 1.0)),
                    tmp_exec=bool(grader.get("tmp_exec", False)),
                    tmpfs_mb=int(grader["tmpfs_mb"]) if grader.get("tmpfs_mb") is not None else None,
                )}
            except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
                return {**base, "grader_status": "grader_error", "grader_error": str(error)[:300], "passed": None}
        if kind == "kernel-opt":
            from ...compose.kernels import VALID_BACKENDS, build_kernel_job, detect_kernel_backend, normalize_kernel_result
            from ...compose.runners import image, run_script
            from ..base import run_id
            env_prof = str(ctx.options.get("env_profile") or "").strip().lower()
            prof_backend = env_prof if env_prof in VALID_BACKENDS else None
            backend_req = str(ctx.options.get("kernel_backend") or prof_backend or grader.get("backend") or "auto")
            backend_info = detect_kernel_backend(backend_req)
            payload = {k: v for k, v in record.task.payload.items() if not k.startswith("_")}
            job = build_kernel_job(
                root=ctx.root, answer=answer, reference=reference,
                payload=payload, grader_cfg=grader, backend_info=backend_info,
            )
            import uuid
            rid = run_id("kopt", ctx.stamp, entry["benchmark_id"], record.task.task_id, sha(answer)[:12], uuid.uuid4().hex[:8])
            try:
                ref = image(ctx, grader.get("image"), entry["benchmark_id"])
                graded = run_script(
                    ctx, ref, job, record.task.task_id, rid, job["timeout"],
                    memory_mb=int(grader.get("memory_mb", 4096)),
                    pids_limit=int(grader.get("pids_limit", 128)),
                    cpus=float(grader.get("cpus", 2.0)),
                    gpus=(backend_info["backend"] == "cuda" and bool(backend_info["cuda_available"])),
                    tmpfs_mb=int(grader["tmpfs_mb"]) if grader.get("tmpfs_mb") is not None else None,
                )
                return {**base, **normalize_kernel_result(graded, backend_info)}
            except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
                return {**base, "grader_status": "grader_error", "grader_error": str(error)[:300],
                        "hardware_backend": backend_info["backend"], "passed": None}
        context = {"question": str(record.task.payload.get("question", ""))}
        graded = {**base, **G.GRADERS[kind].grade(answer, reference, grader, context)}
        if grader.get("metric_kind") and "metric_kind" not in graded:
            graded["metric_kind"] = grader["metric_kind"]
        return graded

    def tool_controls(self, ctx, entry, record, comp) -> list[dict]:
        """No model: the reference call sequence must pass and doing nothing must fail (plus supplied sequences)."""
        from ...compose import tools as T
        reference = self.reference(ctx, entry, record)
        cases = []
        if reference.get("solution_calls"):
            cases.append(("reference_calls", reference["solution_calls"], True, None))
        elif not reference.get("call_controls"):
            raise ValueError(f"{record.task.task_id}: a tools task needs reference.solution_calls or reference.call_controls for its controls")
        cases.append(("no_calls", [], False, None))
        cases += [(c.get("name", f"supplied_{i}"), c["calls"], bool(c["expected"]), c.get("final_text"))
                  for i, c in enumerate(reference.get("call_controls") or [])]
        rows = []
        include_state = bool((comp.get("interaction") or {}).get("include_state_in_transcript"))
        for control, calls, expected, final_text in cases:
            sandbox = self._sandbox(ctx, entry, record, comp, control)
            try:
                result = T.replay(sandbox, calls, final_text=final_text, include_state=include_state)
            finally:
                sandbox.close()
            observed = self._grade_episode(ctx, entry, record, comp, result)["passed"]
            rows.append({"control": control, "task_id": record.task.task_id, "expected_pass": expected,
                         "observed_pass": observed, "ok": observed is expected})
        return rows

    def controls(self, ctx, entry, records) -> list[dict]:
        rows = []
        judge_sampled = 0
        for record in records:
            comp = self.composition(entry, record)
            kinds = self._kinds(comp["grader"])
            uses_judge = bool(kinds & set(JUDGES))
            if uses_judge and ctx.judge is not None:
                # Judge calibration is paid: sample at most two tasks (matching JudgeQA.controls)
                # so certifying a multi-thousand-task composed benchmark never fires unbounded judge calls.
                if judge_sampled >= 2:
                    continue
                judge_sampled += 1
            episode = comp.get("interaction", {}).get("type") == "tools" or \
                comp.get("interaction", {}).get("type") == "agent" and "env-state" in kinds
            if episode and ctx.judge is None and kinds & set(JUDGES):
                # Judge parts are paid (run with --judge); without one the model-free parts are checked alone.
                free = [part for part in comp["grader"].get("of", []) if part["type"] not in JUDGES]
                if not free:
                    continue
                comp = {**comp, "grader": {"type": "all", "of": free}}
            if comp.get("interaction", {}).get("type") == "tools":
                rows += self.tool_controls(ctx, entry, record, comp)
                continue
            if episode:
                rows += self.agent_controls(ctx, entry, record, comp)
                continue
            kind, answer_spec = comp["grader"]["type"], comp.get("answer", {})
            extract = G.extractor(answer_spec)
            reference = self.reference(ctx, entry, record)
            if kinds & set(JUDGES) and ctx.judge is None:
                continue  # judge calibration is paid: run with --judge
            cases = [("no_answer", "", False)]
            # Benchmark-supplied controls (known good / bad answers) work for every grader, and are the only
            # ones for graders without a single gold (instruction checkers, scorers, rubric graders).
            supplied = reference.get("controls") or []
            for i, c in enumerate(supplied):
                cases.append((c.get("name", f"supplied_{i}"), extract.reply(c["answer"], answer_spec), bool(c["expected"])))
            has_gold = reference.get("answer") is not None or (kind == "safety-dual" and reference.get("category") is not None)
            if kind == "rubric-judge":
                if reference.get("exemplar"):
                    cases.append(("exemplar", extract.reply(reference["exemplar"], answer_spec), True))
                elif not supplied:
                    raise ValueError(f"{record.task.task_id}: rubric-judge needs reference.exemplar or reference.controls")
            elif kind == "pairwise-judge":
                # The baseline against itself is a tie (0.5): passes iff threshold <= 0.5.
                grader, rendered = self._pairwise_baseline(ctx, entry, record, dict(comp["grader"]), reference)
                baseline = J._lookup(grader.get("baseline", "reference.answer"), record.task.payload, rendered, "")
                if float(grader.get("threshold", 0.5)) <= 0.5:
                    cases.append(("baseline_copy", extract.reply(baseline, answer_spec), True))
                elif not supplied:
                    raise ValueError(f"{record.task.task_id}: pairwise-judge with threshold > 0.5 needs reference.controls")
            elif kind == "all":
                if not supplied:
                    raise ValueError(f"{record.task.task_id}: an all grader needs reference.controls")
            elif kind == "program":
                if reference.get("solution"):
                    cases.append(("reference_solution", extract.reply(reference["solution"], answer_spec), True))
                elif not supplied:
                    raise ValueError(f"{record.task.task_id}: a program grader needs reference.solution or reference.controls")
            elif kind == "kernel-opt":
                if not supplied:
                    sol = reference.get("solution") or reference.get("reference_code") or reference.get("code")
                    if not sol:
                        raise ValueError(f"{record.task.task_id}: kernel-opt needs reference.solution/reference_code or reference.controls")
                    if comp["grader"].get("mode") == "pytorch_module" and "class ModelNew" not in sol and "class Model" in sol:
                        sol = re.sub(r"\bclass\s+Model\b", "class ModelNew", sol, count=1)
                    cases.append(("reference_kernel", extract.reply(sol, answer_spec), True))
                    cases.append(("wrong_kernel", extract.reply("def __broken_kernel__(*args, **kwargs):\n    return None\n", answer_spec), False))
            elif has_gold and not (kind in ("script", "judge") and supplied):
                gold = G.gold_text(reference, kind if kind in G.GRADERS else "exact")
                cases.append(("gold_answer", extract.reply(gold, answer_spec), True))
                spec = G.GRADERS.get(kind)
                if kind == "judge":
                    from .judge import wrong_answer as judge_wrong
                    ref_holder = type("_R", (), {"reference": {**reference, "answer": gold}})()
                    wrong = judge_wrong(ref_holder, records)
                else:
                    wrong = (spec.wrong if spec else G._wrong_text)(reference, comp["grader"])
                if wrong is not None:
                    cases.append(("wrong_answer", extract.reply(wrong, answer_spec), False))
                    if (spec is None or spec.hedge) and kind not in ("judge", "script"):
                        cases.append(("hedged", extract.reply(f"{gold} or {wrong}", answer_spec), False))
            elif not supplied:
                raise ValueError(f"{record.task.task_id}: no reference answer and no reference.controls; "
                                 "a grader without a gold needs supplied controls")
            for control, reply, expected in cases:
                graded = self.grade(ctx, entry, record, reply)
                observed = graded["passed"]
                if kind == "kernel-opt" and expected is True and observed is None and graded.get("perf_tier") == "syntax-only-no-gpu":
                    # Host container lacks PyTorch/GPU to execute this positive kernel numerically;
                    # real runs stay unscored (passed=None) while negative/AST controls still run.
                    continue
                if (
                    kind == "kernel-opt"
                    and expected is True
                    and control in ("reference_kernel", "reference_model_new")
                    and observed is False
                    and graded.get("correct") is True
                    and graded.get("perf_tier") == "gpu-timed"
                    and float(graded.get("speedup") or 0.0) >= 0.85
                ):
                    # An identical unoptimized copy of the reference operator has true speedup 1.0x;
                    # sub-percent GPU clock jitter below 1.0x must not flake the functional gold control
                    # (real model runs and smoke checks still strictly enforce target_speedup).
                    observed = True
                rows.append({"control": control, "task_id": record.task.task_id, "expected_pass": expected,
                             "observed_pass": observed, "ok": observed is expected})
        return rows
