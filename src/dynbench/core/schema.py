"""JSON Schema contracts plus dependency-free structural validation for local IO.

Use a full JSON Schema implementation for third-party schemas. This validator
implements the keywords emitted below; unsupported keywords fail explicitly.
"""
from __future__ import annotations

from dataclasses import fields, is_dataclass, MISSING
from types import UnionType
from typing import get_args, get_origin, get_type_hints, Union

from . import contracts, models


ENTITIES = {name: getattr(contracts, name) for name in
            ("BenchmarkSource", "BenchmarkVersion", "EnvironmentSpec", "GraderSpec", "PanelSpec", "Asset", "AgentInput", "AgentResult",
             "Problem", "ModelSnapshot", "EvalRun", "Attempt", "CollectionSnapshot", "EvolutionEvent", "Submission")}
ENTITIES.update({name: getattr(contracts, name) for name in ("GenericInput", "GenericTask", "RoleBindings")})
ENTITIES.update({name: getattr(models, name) for name in ("ProblemRevision", "TaskInput", "TaskSpec", "ModelResponse", "ScoreRecord")})


def type_schema(annotation) -> dict:
    origin, args = get_origin(annotation), get_args(annotation)
    if origin in {Union, UnionType}:
        return {"anyOf": [type_schema(a) for a in args]}
    if origin in {list, tuple}:
        return {"type": "array", "items": type_schema(args[0]) if args else {}}
    if origin is dict or annotation is dict:
        return {"type": "object"}
    if is_dataclass(annotation):
        return entity_schema(annotation)
    mapping = {str: "string", int: "integer", float: "number", bool: "boolean", type(None): "null"}
    return {"type": mapping[annotation]} if annotation in mapping else {}


def entity_schema(entity) -> dict:
    hints = get_type_hints(entity)
    return {"type": "object", "properties": {f.name: type_schema(hints[f.name]) for f in fields(entity)},
            "required": [f.name for f in fields(entity) if f.default is MISSING and f.default_factory is MISSING],
            "additionalProperties": False}


def schema(name: str) -> dict:
    if name not in ENTITIES:
        raise ValueError("Unknown schema entity")
    result = {"$schema": "https://json-schema.org/draft/2020-12/schema", "title": name, **entity_schema(ENTITIES[name])}
    if name in {"EvalRun", "Attempt", "CollectionSnapshot", "EvolutionEvent", "Submission"}:
        result["additionalProperties"] = True  # Versioned artifact metadata is extensible.
    return result


def validate(data, spec: dict) -> None:
    known = {"$schema", "title", "description", "type", "properties", "required", "additionalProperties", "items", "anyOf"}
    if set(spec) - known:
        raise ValueError("Unsupported schema keyword; use a full JSON Schema validator")
    if "anyOf" in spec:
        for choice in spec["anyOf"]:
            try:
                validate(data, choice)
                return
            except ValueError:
                pass
        raise ValueError("Value does not match any declared type")
    kind = spec.get("type")
    checks = {"string": lambda x: isinstance(x, str), "integer": lambda x: type(x) is int,
              "number": lambda x: type(x) in {float, int}, "boolean": lambda x: type(x) is bool,
              "object": lambda x: isinstance(x, dict), "array": lambda x: isinstance(x, (list, tuple)), "null": lambda x: x is None}
    if kind and (kind not in checks or not checks[kind](data)):
        raise ValueError("Schema type mismatch")
    if kind == "object":
        properties = spec.get("properties", {})
        if set(spec.get("required", [])) - data.keys():
            raise ValueError("Missing required schema fields")
        if spec.get("additionalProperties") is False and data.keys() - properties.keys():
            raise ValueError("Unexpected schema fields")
        for key in data.keys() & properties.keys():
            validate(data[key], properties[key])
    if kind == "array":
        for value in data:
            validate(value, spec.get("items", {}))


def validate_entity(name: str, data: dict) -> dict:
    validate(data, schema(name))
    if name in {"BenchmarkSource", "BenchmarkVersion", "PanelSpec", "EnvironmentSpec", "GraderSpec", "ProblemRevision"}:
        ENTITIES[name](**data)
    return {"entity": name, "valid": True}
