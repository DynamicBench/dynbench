"""Observers for upstream benchmark homes: Hugging Face datasets, git remotes, single HTTPS files, local folders.

Each observer turns one upstream location into a ``BenchmarkVersion`` whose
``components`` follow ``version_diff``'s vocabulary, so a README-only commit is
``metadata_only`` and a changed data file is ``task_data_changed``. None of
them sends credentials; gated or private sources are out of scope.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from ..adapters.models.api import NoRedirect
from ..core.contracts import BenchmarkSource, BenchmarkVersion
from ..core.io import digest

HF_DATASET = re.compile(r"hf://datasets/([A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*)")
GIT_REMOTE = re.compile(r"git\+(https://[A-Za-z0-9.-]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?")
COMMIT = re.compile(r"[0-9a-f]{40}")
# Files that describe a dataset rather than hold its tasks.
HF_METADATA_FILES = {"README.md", ".gitattributes"}
MAX_API_BYTES = 16 * 1024 * 1024
MAX_FILE_BYTES = 64 * 1024 * 1024


def _https(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.fragment:
        raise ValueError("Observers only read credential-free HTTPS URLs")


def _get(url: str, limit: int, headers: dict | None = None, opener=None):
    """GET ``url``; returns (body, response headers), or (None, {}) on 304."""
    _https(url)
    opener = opener or urllib.request.build_opener(NoRedirect)
    try:
        from ..core.env import hf_auth
        with opener.open(hf_auth(urllib.request.Request(url, headers=headers or {})), timeout=60) as response:
            body = response.read(limit + 1)
            info = dict(response.headers.items()) if response.headers else {}
    except urllib.error.HTTPError as error:
        code = error.code
        error.close()
        if code == 304:
            return None, {}
        raise ValueError(f"Source HTTP error {code}") from None
    if len(body) > limit:
        raise ValueError("Source response exceeds size limit")
    return body, info


class HFDatasetObserver:
    """``hf://datasets/<owner>/<name>``: revision is the dataset commit; each file is pinned by LFS sha256 or git blob."""

    api = "https://huggingface.co/api/datasets/{}?blobs=true"

    def __init__(self, opener=None, *, allow_gated: bool = False):
        self.opener = opener
        self.allow_gated = allow_gated

    def observe(self, source: BenchmarkSource, previous: dict | None) -> tuple[BenchmarkVersion | None, dict]:
        match = HF_DATASET.fullmatch(source.location)
        if not match:
            raise ValueError("Hugging Face sources look like hf://datasets/<owner>/<name>")
        body, _ = _get(self.api.format(match.group(1)), MAX_API_BYTES, {"Accept": "application/json"}, self.opener)
        info = json.loads(body)
        if info.get("private"):
            raise ValueError("Private datasets need a reviewed credentialed observer")
        gated_ok = (self.allow_gated or os.environ.get("DYNBENCH_ALLOW_GATED_OBSERVER") == "1") and bool(
            os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")
        )
        if info.get("gated") and not gated_ok:
            raise ValueError("Gated or private datasets need a reviewed credentialed observer")
        if not COMMIT.fullmatch(info.get("sha") or ""):
            raise ValueError("Hugging Face response has no commit")
        files, metadata = {}, {}
        for sibling in info.get("siblings") or []:
            name = sibling["rfilename"]
            lfs = sibling.get("lfs") or {}
            pin = lfs.get("sha256") or ("git-blob:" + sibling["blobId"] if sibling.get("blobId") else None)
            if not pin:
                raise ValueError("Request the API with blobs=true")
            (metadata if name in HF_METADATA_FILES else files)[name] = pin
        if not files:
            raise ValueError("Dataset has no data files")
        card = info.get("cardData") or {}
        license = card.get("license") or "unknown"
        license = ",".join(license) if isinstance(license, list) else str(license)
        version = BenchmarkVersion(
            source.benchmark_id, info["sha"],
            {"dataset": match.group(1), "files": files},
            {"data": digest(files), "license": license, "readme": metadata.get("README.md"),
             "metadata": metadata.get(".gitattributes")})
        return version, {"upstream_last_modified": info.get("lastModified")}


class GitRemoteObserver:
    """``git+https://host/owner/repo``: revision is the remote ``HEAD`` commit (``git ls-remote``; nothing is cloned)."""

    def __init__(self, run=subprocess.run):
        self.run = run

    def observe(self, source: BenchmarkSource, previous: dict | None) -> tuple[BenchmarkVersion | None, dict]:
        match = GIT_REMOTE.fullmatch(source.location)
        if not match:
            raise ValueError("Git sources look like git+https://<host>/<owner>/<repo>")
        url = match.group(1)
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/false"}
        try:
            done = self.run(["git", "ls-remote", "--exit-code", url, "HEAD"], capture_output=True, text=True,
                            timeout=120, env=env, check=False)
        except subprocess.TimeoutExpired:
            raise ValueError("git ls-remote timed out") from None
        if done.returncode != 0:
            raise ValueError("git ls-remote failed")
        commit = done.stdout.split()[0] if done.stdout.split() else ""
        if not COMMIT.fullmatch(commit):
            raise ValueError("git ls-remote returned no commit")
        return BenchmarkVersion(source.benchmark_id, commit, {"repository": url, "ref": "HEAD"}, {"data": commit}), {}


class HTTPSFileObserver:
    """One HTTPS file: revision is the first 16 hex of its sha256; ETag avoids re-downloading."""

    def __init__(self, opener=None):
        self.opener = opener

    def observe(self, source: BenchmarkSource, previous: dict | None) -> tuple[BenchmarkVersion | None, dict]:
        headers = {}
        if previous and previous.get("etag") and previous.get("latest_observed_version"):
            headers["If-None-Match"] = previous["etag"]
        body, info = _get(source.location, MAX_FILE_BYTES, headers, self.opener)
        if body is None:
            return None, {"etag": previous["etag"], "not_modified": True}
        sha256 = hashlib.sha256(body).hexdigest()
        version = BenchmarkVersion(source.benchmark_id, sha256[:16], {"url": source.location, "sha256": sha256},
                                   {"data": sha256})
        return version, {"etag": info.get("ETag")}


class DirectoryObserver:
    """Tasks kept in this repository (ported tasks): revision is a digest of every file under the folder."""

    def observe(self, source: BenchmarkSource, previous: dict | None) -> tuple[BenchmarkVersion | None, dict]:
        if urlsplit(source.location).scheme:
            raise ValueError("Directory sources are local folders")
        folder = Path(source.location)
        files = {path.relative_to(folder).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                 for path in sorted(folder.rglob("*")) if path.is_file()}
        if not files:
            raise ValueError("Directory source is empty")
        return BenchmarkVersion(source.benchmark_id, digest(files)[:16], {"files": files}, {"data": digest(files)}), {}


def default_observers() -> dict:
    from .service import ManifestObserver
    return {"manifest": ManifestObserver(), "hf-dataset": HFDatasetObserver(), "git-remote": GitRemoteObserver(),
            "https-file": HTTPSFileObserver(), "directory": DirectoryObserver()}
