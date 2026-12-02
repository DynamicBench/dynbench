from __future__ import annotations

import base64
import hashlib
import json
import re
import stat
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath
from zipfile import BadZipFile, ZipFile

from ..core.io import file_digest, read_json

MAX_ARCHIVE = 32 * 1024 * 1024
MAX_ENTRY = 64 * 1024 * 1024
MAX_UNCOMPRESSED = 256 * 1024 * 1024


def load_catalog(path: Path, selected: list[str] | None = None) -> dict:
    catalog = read_json(path)
    if catalog.get("schema_version") != 1 or catalog.get("benchmark_id") != "mmlu_pro":
        raise ValueError("Unsupported evidence catalog")
    if catalog.get("repository") != "https://github.com/TIGER-AI-Lab/MMLU-Pro":
        raise ValueError("This importer only downloads from the approved MMLU-Pro repository")
    if not re.fullmatch(r"[a-f0-9]{40}", catalog.get("repository_commit", "")):
        raise ValueError("A pinned repository commit is required")
    entries = catalog["artifacts"]
    ids = [entry["artifact_id"] for entry in entries]
    if len(ids) != len(set(ids)) or not entries:
        raise ValueError("Catalog must contain unique artifact IDs")
    for entry in entries:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,100}", entry["artifact_id"]):
            raise ValueError("Invalid evidence artifact ID")
        path_parts = PurePosixPath(entry["path"])
        if path_parts.is_absolute() or ".." in path_parts.parts or "\\" in entry["path"] or not entry["path"].startswith("eval_results/"):
            raise ValueError("Invalid evidence path")
        if not re.fullmatch(r"[a-f0-9]{64}", entry["sha256"]) or not re.fullmatch(r"[a-f0-9]{40}", entry["git_blob_sha1"]):
            raise ValueError("Evidence content hashes are required")
        if not isinstance(entry["size"], int) or not 0 < entry["size"] <= MAX_ARCHIVE:
            raise ValueError("Evidence archive exceeds size limit")
    if selected:
        if len(selected) != len(set(selected)) or set(selected) - set(ids):
            raise ValueError("Unknown or duplicate selected artifact IDs")
        catalog = {**catalog, "artifacts": [entry for entry in entries if entry["artifact_id"] in selected]}
    return catalog


def verify_archive(path: Path, artifact: dict) -> None:
    if path.stat().st_size != artifact["size"] or file_digest(path) != artifact["sha256"]:
        raise ValueError(f"Evidence size/SHA256 mismatch: {artifact['artifact_id']}")
    body = path.read_bytes()
    git_hash = hashlib.sha1(b"blob " + str(len(body)).encode() + b"\0" + body).hexdigest()
    if git_hash != artifact["git_blob_sha1"]:
        raise ValueError("Evidence Git blob hash mismatch")


def _download(url: str, limit: int) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "dynbench-evidence-import/0.1"})
    with urllib.request.urlopen(request, timeout=60) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Evidence download exceeds size limit")
    return data


def fetch_archives(catalog: dict, destination: Path) -> list[dict]:
    destination.mkdir(parents=True, exist_ok=True)
    results = []
    for artifact in catalog["artifacts"]:
        path = destination / f"{artifact['artifact_id']}.zip"
        cached = path.exists()
        if not cached:
            # GitHub's content-addressed blob API avoids mutable main URLs.
            url = ("https://api.github.com/repos/TIGER-AI-Lab/MMLU-Pro/git/blobs/" + artifact["git_blob_sha1"])
            try:
                result = json.loads(_download(url, MAX_ARCHIVE * 2))
                if result.get("sha") != artifact["git_blob_sha1"] or result.get("encoding") != "base64":
                    raise ValueError("Unexpected GitHub blob response")
                body = base64.b64decode(result["content"], validate=False)
                temporary = path.with_suffix(".download")
                temporary.write_bytes(body)
                verify_archive(temporary, artifact)
                temporary.replace(path)
            except (urllib.error.URLError, TimeoutError):
                raise ValueError("Public evidence download failed; configure a trusted CA or place the hash-verified ZIP in --archive-dir") from None
        verify_archive(path, artifact)
        results.append({"artifact_id": artifact["artifact_id"], "archive": str(path), "cached": cached,
                        "sha256": artifact["sha256"]})
    return results


def read_result_rows(path: Path) -> tuple[list[tuple[str, int, dict]], dict]:
    rows = []
    ignored = []
    total_size = 0
    try:
        with ZipFile(path) as archive:
            entries = archive.infolist()
            if len(entries) > 1000:
                raise ValueError("Too many ZIP entries")
            if len({entry.filename for entry in entries}) != len(entries):
                raise ValueError("Duplicate ZIP member names")
            for entry in entries:
                name = PurePosixPath(entry.filename)
                if name.is_absolute() or ".." in name.parts or "\\" in entry.filename:
                    raise ValueError("Unsafe ZIP member path")
                if stat.S_ISLNK(entry.external_attr >> 16):
                    raise ValueError("ZIP symlinks are forbidden")
                total_size += entry.file_size
                if entry.file_size > MAX_ENTRY or total_size > MAX_UNCOMPRESSED:
                    raise ValueError("ZIP uncompressed size limit exceeded")
                if entry.is_dir() or "__MACOSX" in name.parts or name.name.startswith("._") or name.name == ".DS_Store":
                    ignored.append(entry.filename)
                    continue
                if name.name.endswith("_summary.json") or name.name == "summary.json" or name.suffix != ".json":
                    ignored.append(entry.filename)
                    continue
                data = json.loads(archive.read(entry))
                if not isinstance(data, list):
                    raise ValueError("Result JSON must be a list of per-question records")
                for index, row in enumerate(data):
                    if not isinstance(row, dict):
                        raise ValueError("Invalid per-question result record")
                    rows.append((entry.filename, index, row))
                    if len(rows) > 30000:
                        raise ValueError("Too many question records in archive")
    except (BadZipFile, UnicodeError, json.JSONDecodeError):
        raise ValueError("Invalid result ZIP/JSON") from None
    if not rows:
        raise ValueError("Archive contains no per-question results")
    return rows, {"rows": len(rows), "ignored_members": ignored, "uncompressed_bytes": total_size}
