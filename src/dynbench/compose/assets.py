"""Assets: files a composed task needs, pinned by sha256 and fetched on first use.

An asset spec is ``{"source": <uri>, "sha256": <hex>}`` plus optional ``member`` (a file inside a zip / tar archive)
and ``format`` (``text`` / ``bytes`` / ``jsonl`` / ``json`` / ``csv`` / ``parquet``, guessed from the name).
Sources:

- ``hf://datasets/<owner>/<name>@<revision>/<path>``: a pinned Hugging Face file (``HF_TOKEN`` for gated ones);
- ``https://...``: any HTTPS file;
- ``git+https://<host>/<repo>@<commit>#<path>``: one file of a pinned commit (shallow fetch of that commit);
- ``file:<path>``: a file in the repository (for small fixtures; still hash-checked).

Files land in ``<state>/assets/<sha256>`` (content-addressed: two tasks sharing a file download it once). Data
downloads go through ``DYNBENCH_DATA_PROXY`` when set; model calls never do, so the proxy a host needs for Hugging
Face can no longer break the model endpoint. Downloads are streamed with a size cap (``DYNBENCH_ASSET_MAX_MB``,
default 4096) and checked before they are moved into place.
"""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import urllib.parse
import urllib.request
import zipfile
from collections import OrderedDict
from pathlib import Path

from ..core.io import file_digest as _file_sha256

_PARQUET_CACHE_LOCK = threading.Lock()
_PARQUET_RG_CACHE: OrderedDict[tuple, object] = OrderedDict()
_PARQUET_RG_MAX_ENTRIES = 2
_PARQUET_RG_MAX_BYTES = 128 * 1024 * 1024


def clear_parquet_cache() -> None:
    """Clear the bounded in-process Parquet row-group LRU cache (for tests/benchmarks)."""
    with _PARQUET_CACHE_LOCK:
        _PARQUET_RG_CACHE.clear()

HF = re.compile(r"hf://datasets/(?P<repo>[^@]+?)@(?P<rev>[0-9a-fA-F]{7,64}|[\w.-]+)/(?P<path>.+)")
GIT = re.compile(r"git\+(?P<url>https://[^@#]+)@(?P<commit>[0-9a-fA-F]{7,40})#(?P<path>.+)")
KAGGLE_COMP = re.compile(r"kaggle://competitions/(?P<slug>[A-Za-z0-9._-]+)/(?P<file>.+)")
KAGGLE_DS = re.compile(r"kaggle://datasets/(?P<owner>[A-Za-z0-9._-]+)/(?P<name>[A-Za-z0-9._-]+)/(?P<file>.+)")
SHA256 = re.compile(r"[0-9a-f]{64}")


class AssetError(ValueError):
    """An asset spec is malformed, unreachable or does not match its pin."""


class AssetDownloadError(AssetError, OSError):
    """Transient network/git download failure (caught as OSError by runner for --resume retry)."""


def _validate_archive_member(name: str, field: str, member) -> None:
    if not isinstance(member, str) or not member or member.startswith("/") or "\\" in member or "\x00" in member:
        raise AssetError(f"asset {name}: unsafe {field} path {member!r}")
    rel = Path(member)
    if rel.is_absolute() or ".." in rel.parts:
        raise AssetError(f"asset {name}: unsafe {field} path {member!r}")


def _validate_kaggle_source(name: str, source: str) -> tuple[str, tuple[str, ...]]:
    """Validate a ``kaggle://`` URI strictly to prevent API path traversal or query injection."""
    def _ok_seg(seg: str) -> bool:
        return bool(seg) and seg not in (".", "..") and ".." not in seg and seg[0].isalnum()

    if match := KAGGLE_COMP.fullmatch(source):
        slug, fpath = match["slug"], match["file"]
        if not _ok_seg(slug):
            raise AssetError(f"asset {name}: unsafe kaggle competition slug {slug!r}")
        kind, parts = "competitions", (slug, fpath)
    elif match := KAGGLE_DS.fullmatch(source):
        owner, ds, fpath = match["owner"], match["name"], match["file"]
        if not (_ok_seg(owner) and _ok_seg(ds)):
            raise AssetError(f"asset {name}: unsafe kaggle dataset identifier {owner!r}/{ds!r}")
        kind, parts = "datasets", (owner, ds, fpath)
    else:
        raise AssetError(f"asset {name}: invalid kaggle:// source {source!r}")

    _validate_archive_member(name, "kaggle file", fpath)
    if any(ch in fpath for ch in ("?", "#")) or any(ord(ch) < 32 for ch in fpath) or fpath.endswith("/"):
        raise AssetError(f"asset {name}: unsafe kaggle file path {fpath!r}")
    if any(seg in ("", ".", "..") for seg in fpath.split("/")):
        raise AssetError(f"asset {name}: unsafe kaggle file path {fpath!r}")
    return kind, parts


def check_spec(name: str, spec: dict) -> None:
    """Reject an asset that is not pinned; called by ``bench validate`` before anything is downloaded."""
    if not isinstance(spec, dict) or not isinstance(spec.get("source"), str):
        raise AssetError(f"asset {name}: needs a source")
    if not SHA256.fullmatch(str(spec.get("sha256", ""))):
        raise AssetError(f"asset {name}: needs the sha256 of the file (64 lowercase hex)")
    source = spec["source"]
    if source.startswith("kaggle://"):
        _validate_kaggle_source(name, source)
    elif not (HF.fullmatch(source) or GIT.fullmatch(source) or source.startswith(("https://", "file:"))):
        raise AssetError(f"asset {name}: unsupported source {source!r} (hf://, https://, git+https://...@commit#path, kaggle://, file:)")
    if spec.get("zip_member") is not None and spec.get("tar_member") is not None:
        raise AssetError(f"asset {name}: specify at most one of zip_member or tar_member")
    for field in ("zip_member", "tar_member"):
        if field in spec and spec[field] is not None:
            _validate_archive_member(name, field, spec[field])
            if not (HF.fullmatch(source) or source.startswith("https://")):
                raise AssetError(f"asset {name}: {field} is only supported for hf:// and https:// sources")


def _limit() -> int:
    return int(float(os.environ.get("DYNBENCH_ASSET_MAX_MB", "4096")) * 1024 * 1024)


class _NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    """Forbid HTTPS -> non-HTTPS redirects and strip Authorization when crossing hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_p = urllib.parse.urlparse(req.full_url)
        new_p = urllib.parse.urlparse(urllib.parse.urljoin(req.full_url, newurl))
        if old_p.scheme == "https" and new_p.scheme != "https":
            raise AssetError(f"refusing HTTPS downgrade redirect to {new_p.scheme}://")
        if new_p.scheme not in ("http", "https"):
            raise AssetError(f"refusing redirect to unsupported scheme {new_p.scheme!r}")
        next_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if next_req is not None and new_p.netloc.lower() != old_p.netloc.lower():
            next_req.remove_header("Authorization")
        return next_req


def _opener():
    proxy = os.environ.get("DYNBENCH_DATA_PROXY")
    handlers = [
        urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {}),
        _NoDowngradeRedirect(),
    ]
    return urllib.request.build_opener(*handlers)


def _stream(url: str, target: Path) -> str:
    """Download ``url`` to ``target``; returns the sha256. Never sends HF_TOKEN anywhere but huggingface.co."""
    from ..core.env import hf_auth
    request = hf_auth(urllib.request.Request(url, headers={"User-Agent": "dynbench-assets"}))
    digest, total, limit = hashlib.sha256(), 0, _limit()
    with _opener().open(request, timeout=300) as response, target.open("wb") as out:
        while chunk := response.read(1 << 20):
            total += len(chunk)
            if total > limit:
                raise AssetError(f"{url} is larger than DYNBENCH_ASSET_MAX_MB")
            digest.update(chunk)
            out.write(chunk)
    return digest.hexdigest()


class _RangeHTTPFile:
    """Minimal seekable read-only file over HTTP Range requests (for remote ZIP64 single-member extraction)."""

    def __init__(self, url: str, *, chunk_size: int = 256 * 1024) -> None:
        from ..core.env import hf_auth
        self._url = url
        self._initial_scheme = urllib.parse.urlparse(url).scheme.lower()
        self._chunk = chunk_size
        self._pos = 0
        self._bytes_fetched = 0
        self._limit = _limit()
        self._cache: dict[int, bytes] = {}
        self._opener = _opener()
        # Probe total length via a 1-byte Range GET (works across HF CDN redirects where HEAD may omit length).
        req = hf_auth(urllib.request.Request(url, headers={"User-Agent": "dynbench-assets", "Range": "bytes=0-0"}))
        with self._opener.open(req, timeout=60) as resp:
            if getattr(resp, "status", None) != 206:
                raise AssetError(f"{url}: server returned HTTP {getattr(resp, 'status', None)} instead of 206 Partial Content")
            probe_body = resp.read(2)
            self._bytes_fetched += len(probe_body)
            cr = resp.headers.get("Content-Range") or ""
            m = re.match(r"bytes\s+\d+-\d+/(\d+)", cr)
            if not m:
                raise AssetError(f"{url}: server did not honor HTTP Range requests (Content-Range={cr!r})")
            self._size = int(m.group(1))
            # Resolve redirect target so subsequent Range calls hit the final CDN URL directly without re-auth leaks.
            resolved = resp.geturl()
            resolved_scheme = urllib.parse.urlparse(resolved).scheme.lower()
            if self._initial_scheme == "https" and resolved_scheme != "https":
                raise AssetError(f"{url}: refusing HTTPS downgrade redirect to {resolved_scheme}://")
            self._resolved_url = resolved

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            self._pos = max(0, offset)
        elif whence == io.SEEK_CUR:
            self._pos = max(0, self._pos + offset)
        elif whence == io.SEEK_END:
            self._pos = max(0, self._size + offset)
        else:
            raise ValueError(f"unsupported whence {whence}")
        return self._pos

    def _fetch_range(self, start: int, end: int) -> bytes:
        from ..core.env import hf_auth
        expected = end - start + 1
        if expected <= 0:
            return b""
        if self._bytes_fetched + expected > self._limit:
            raise AssetError(f"{self._url}: cumulative range fetch exceeds DYNBENCH_ASSET_MAX_MB")
        url = self._resolved_url
        req = urllib.request.Request(url, headers={"User-Agent": "dynbench-assets", "Range": f"bytes={start}-{end}"})
        if "huggingface.co" in urllib.parse.urlparse(url).netloc.lower():
            req = hf_auth(req)
        with self._opener.open(req, timeout=120) as resp:
            if getattr(resp, "status", None) != 206:
                raise AssetError(f"{url}: server returned HTTP {getattr(resp, 'status', None)} instead of 206 Partial Content")
            data = resp.read(expected + 1)
        if len(data) > expected:
            raise AssetError(f"{url}: range response exceeded requested length ({len(data)} > {expected})")
        self._bytes_fetched += len(data)
        return data

    def read(self, size: int = -1) -> bytes:
        if self._pos >= self._size:
            return b""
        if size is None or size < 0:
            size = self._size - self._pos
        end = min(self._size - 1, self._pos + size - 1)
        # Small reads (EOCD / central directory) benefit from aligned chunk caching; large contiguous reads fetch once.
        if (end - self._pos + 1) > self._chunk * 2:
            data = self._fetch_range(self._pos, end)
            self._pos += len(data)
            return data
        out = bytearray()
        cur = self._pos
        while cur <= end:
            blk = cur // self._chunk
            if blk not in self._cache:
                b_start = blk * self._chunk
                b_end = min(self._size - 1, b_start + self._chunk - 1)
                self._cache[blk] = self._fetch_range(b_start, b_end)
            buf = self._cache[blk]
            off = cur - blk * self._chunk
            take = min(len(buf) - off, end - cur + 1)
            if take <= 0:
                break
            out.extend(buf[off:off + take])
            cur += take
        self._pos = cur
        return bytes(out)


def _fetch_remote_zip_member(url: str, member: str, target: Path) -> str:
    """Extract a single ``member`` from a remote ZIP/ZIP64 archive via HTTP Range requests (no full download)."""
    _validate_archive_member("zip_member", "zip_member", member)
    limit = _limit()
    with zipfile.ZipFile(_RangeHTTPFile(url)) as zf:
        info = zf.getinfo(member)
        if info.is_dir():
            raise AssetError(f"remote zip member {member!r} is a directory")
        if info.compress_size > limit or info.file_size > limit:
            raise AssetError(f"remote zip member {member!r} ({info.file_size} B) exceeds DYNBENCH_ASSET_MAX_MB")
        digest = hashlib.sha256()
        total = 0
        with zf.open(info, "r") as src, target.open("wb") as out:
            while chunk := src.read(1 << 20):
                total += len(chunk)
                if total > limit:
                    raise AssetError(f"remote zip member {member!r} exceeds DYNBENCH_ASSET_MAX_MB")
                digest.update(chunk)
                out.write(chunk)
    return digest.hexdigest()


def _strip_dot_slash(path: str) -> str:
    while path.startswith("./"):
        path = path[2:]
    return path


def _fetch_remote_tar_member(url: str, member: str, target: Path) -> str:
    """Extract a single regular file ``member`` from an uncompressed remote USTAR tar archive via HTTP Range seeks."""
    _validate_archive_member("tar_member", "tar_member", member)
    want = _strip_dot_slash(member)
    limit = _limit()
    rf = _RangeHTTPFile(url, chunk_size=64 * 1024)
    off = 0
    max_headers = 4096
    for _ in range(max_headers):
        if off + 512 > rf._size:
            break
        rf.seek(off)
        hdr = rf.read(512)
        if len(hdr) < 512 or hdr == b"\x00" * 512:
            break
        try:
            info = tarfile.TarInfo.frombuf(hdr, encoding="utf-8", errors="surrogateescape")
        except tarfile.TarError as exc:
            raise AssetError(f"invalid remote tar header at offset {off}: {exc}") from None
        if info.size < 0:
            raise AssetError(f"invalid negative remote tar member size ({info.size}) at offset {off}")
        data_off = off + 512
        blocks = (info.size + 511) // 512
        next_off = data_off + blocks * 512
        if next_off <= off:
            raise AssetError(f"non-advancing remote tar offset at {off}")
        if _strip_dot_slash(info.name) == want:
            if not info.isfile():
                raise AssetError(f"remote tar member {member!r} is not a regular file")
            if info.size > limit:
                raise AssetError(f"remote tar member {member!r} ({info.size} B) exceeds DYNBENCH_ASSET_MAX_MB")
            if data_off + info.size > rf._size:
                raise AssetError(f"remote tar member {member!r} spans past end of archive part")
            digest = hashlib.sha256()
            remaining = info.size
            pos = data_off
            with target.open("wb") as out:
                while remaining > 0:
                    step = min(remaining, 2 * 1024 * 1024)
                    chunk = rf._fetch_range(pos, pos + step - 1)
                    if not chunk:
                        raise AssetError(f"unexpected EOF while streaming remote tar member {member!r}")
                    digest.update(chunk)
                    out.write(chunk)
                    pos += len(chunk)
                    remaining -= len(chunk)
            return digest.hexdigest()
        off = next_off
    raise AssetError(f"remote tar member {member!r} not found in archive header scan")


def _kaggle_credentials() -> tuple[str, str]:
    user = os.environ.get("KAGGLE_USERNAME", "").strip()
    key = os.environ.get("KAGGLE_KEY", "").strip()
    if user and key:
        return user, key
    kpath = Path.home() / ".kaggle" / "kaggle.json"
    if kpath.is_file():
        try:
            data = json.loads(kpath.read_text(encoding="utf-8"))
            u, k = str(data.get("username", "")).strip(), str(data.get("key", "")).strip()
            if u and k:
                return u, k
        except (ValueError, OSError):
            pass
    raise AssetError("kaggle:// asset requires KAGGLE_USERNAME/KAGGLE_KEY env vars or ~/.kaggle/kaggle.json")


def _stream_kaggle(source: str, target: Path) -> str:
    """Download a Kaggle competition or dataset file on demand. Authorization is stripped on cross-host redirects."""
    kind, parts = _validate_kaggle_source("kaggle", source)
    if kind == "competitions":
        slug, fpath = parts
        url = (f"https://www.kaggle.com/api/v1/competitions/data/download/"
               f"{urllib.parse.quote(slug, safe='')}/{urllib.parse.quote(fpath, safe='/')}")
    else:
        owner, ds, fpath = parts
        url = (f"https://www.kaggle.com/api/v1/datasets/download/"
               f"{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(ds, safe='')}/"
               f"{urllib.parse.quote(fpath, safe='/')}")
    user, key = _kaggle_credentials()
    tok = base64.b64encode(f"{user}:{key}".encode("utf-8")).decode("ascii")
    req = urllib.request.Request(url, headers={"User-Agent": "dynbench-assets", "Authorization": f"Basic {tok}"})
    digest, total, limit = hashlib.sha256(), 0, _limit()
    with _opener().open(req, timeout=300) as response, target.open("wb") as out:
        while chunk := response.read(1 << 20):
            total += len(chunk)
            if total > limit:
                raise AssetError(f"{source} is larger than DYNBENCH_ASSET_MAX_MB")
            digest.update(chunk)
            out.write(chunk)
    return digest.hexdigest()


def _git_file(url: str, commit: str, path: str, target: Path) -> str:
    with tempfile.TemporaryDirectory(prefix="dynbench-git-") as tmp:
        env = {**os.environ}
        proxy = os.environ.get("DYNBENCH_DATA_PROXY")
        if proxy:
            env.update(HTTPS_PROXY=proxy, HTTP_PROXY=proxy)
        # Prefer blobless partial fetch (--filter=blob:none) so huge repos fetch one file quickly;
        # fall back to plain shallow fetch if a remote server does not support partial clone.
        for args in (["init", "-q"], ["remote", "add", "origin", url]):
            done = subprocess.run(["git", "-C", tmp, *args], capture_output=True, text=True, env=env, timeout=1800)
            if done.returncode != 0:
                raise AssetDownloadError(f"git {args[0]} {url}@{commit}: {done.stderr.strip()[-200:]}")
        fetched = subprocess.run(
            ["git", "-C", tmp, "fetch", "-q", "--depth", "1", "--filter=blob:none", "origin", commit],
            capture_output=True, text=True, env=env, timeout=1800,
        )
        if fetched.returncode != 0:
            fetched = subprocess.run(
                ["git", "-C", tmp, "fetch", "-q", "--depth", "1", "origin", commit],
                capture_output=True, text=True, env=env, timeout=1800,
            )
            if fetched.returncode != 0:
                raise AssetDownloadError(f"git fetch {url}@{commit}: {fetched.stderr.strip()[-200:]}")
        checked = subprocess.run(
            ["git", "-C", tmp, "-c", "filter.lfs.smudge=", "-c", "filter.lfs.process=", "-c", "filter.lfs.required=false",
             "checkout", "-q", "FETCH_HEAD", "--", path],
            capture_output=True, text=True, env=env, timeout=1800,
        )
        if checked.returncode != 0:
            raise AssetDownloadError(f"git checkout {url}@{commit}: {checked.stderr.strip()[-200:]}")
        tmp_root = Path(tmp).resolve()
        src = (tmp_root / path).resolve()
        if not src.is_relative_to(tmp_root) or not src.is_file():
            raise AssetError(f"unsafe or missing git asset path: {path!r}")
        if src.stat().st_size > _limit():
            raise AssetError(f"git asset {path!r} is larger than DYNBENCH_ASSET_MAX_MB")
        with src.open("rb") as fh:
            raw_head = fh.read(128)
        if raw_head.startswith(b"version https://git-lfs.github.com/spec/v1"):
            raise AssetError(
                f"git asset {path!r} is a Git LFS pointer, not the real file; pin the raw HTTPS LFS URL instead"
            )
        shutil.copyfile(src, target)
    return hashlib.sha256(target.read_bytes()).hexdigest()


def fetch(root: Path, state_dir: Path, name: str, spec: dict) -> Path:
    """The local file of an asset (``member`` of an archive when given), downloading it the first time."""
    from ..core.resources import asset_cache_dir
    check_spec(name, spec)
    store = asset_cache_dir(root, state_dir)
    store.mkdir(parents=True, exist_ok=True)
    path = store / spec["sha256"]
    legacy = state_dir / "assets" / spec["sha256"]
    if not path.exists() and legacy != path and legacy.is_file():
        if _file_sha256(legacy) == spec["sha256"]:
            path = legacy
            store = legacy.parent
    if not path.exists():
        source = spec["source"]
        fd, tmp_name = tempfile.mkstemp(prefix=".download-", dir=store)
        os.close(fd)
        temp = Path(tmp_name)
        try:
            if source.startswith("file:"):
                root_resolved = root.resolve()
                local_src = (root_resolved / source[5:]).resolve()
                if not local_src.is_relative_to(root_resolved) or not local_src.is_file():
                    raise AssetError(f"asset {name}: unsafe or missing file path {source!r}")
                shutil.copyfile(local_src, temp)
                got = hashlib.sha256(temp.read_bytes()).hexdigest()
            elif match := GIT.fullmatch(source):
                got = _git_file(match["url"], match["commit"], match["path"], temp)
            elif KAGGLE_COMP.fullmatch(source) or KAGGLE_DS.fullmatch(source):
                for attempt in range(4):
                    try:
                        got = _stream_kaggle(source, temp)
                        break
                    except OSError as error:
                        if attempt == 3:
                            raise AssetDownloadError(f"asset {name}: download failed ({type(error).__name__})") from None
                        import time
                        time.sleep(2 ** attempt)
            else:
                if match := HF.fullmatch(source):
                    source = (f"https://huggingface.co/datasets/{match['repo']}/resolve/{match['rev']}/"
                              f"{urllib.parse.quote(match['path'])}")
                zip_member = spec.get("zip_member")
                tar_member = spec.get("tar_member")
                for attempt in range(4):  # hosts and proxies reset connections now and then
                    try:
                        if zip_member:
                            got = _fetch_remote_zip_member(source, zip_member, temp)
                        elif tar_member:
                            got = _fetch_remote_tar_member(source, tar_member, temp)
                        else:
                            got = _stream(source, temp)
                        break
                    except OSError as error:
                        if attempt == 3:
                            raise AssetDownloadError(f"asset {name}: download failed ({type(error).__name__})") from None
                        import time
                        time.sleep(2 ** attempt)
            if got != spec["sha256"]:
                raise AssetError(f"asset {name}: sha256 {got[:12]} does not match the pin {spec['sha256'][:12]}")
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
    elif _file_sha256(path) != spec["sha256"]:
        raise AssetError(f"asset {name}: cached file changed on disk")
    if spec.get("member"):
        return _member(path, spec["member"], store)
    return path


def _member(archive: Path, member: str, store: Path) -> Path:
    import os
    import tempfile
    members_root = (store / f"{archive.name}.members").resolve()
    out = (members_root / member).resolve()
    if not out.is_relative_to(members_root) or out == members_root:
        raise AssetError(f"unsafe archive member path: {member!r}")
    if not out.exists():
        out.parent.mkdir(parents=True, exist_ok=True)
        if zipfile.is_zipfile(archive):
            with zipfile.ZipFile(archive) as z:
                data = z.read(member)
        else:
            with tarfile.open(archive) as t:
                handle = t.extractfile(member)
                if handle is None:
                    raise AssetError(f"{member} is not a file in {archive.name}")
                data = handle.read()
        fd, tmp_name = tempfile.mkstemp(prefix=".member-", dir=out.parent)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp_name, out)
        except Exception:
            Path(tmp_name).unlink(missing_ok=True)
            raise
    return out


def _format(spec: dict, path: Path) -> str:
    if spec.get("format"):
        return spec["format"]
    name = (spec.get("member") or spec.get("zip_member") or spec.get("tar_member") or spec["source"]).lower()
    for ending, kind in ((".jsonl", "jsonl"), (".json", "json"), (".csv", "csv"), (".tsv", "tsv"),
                         (".parquet", "parquet"), (".txt", "text"), (".md", "text")):
        if name.endswith(ending):
            return kind
    return "bytes"


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def is_parquet(spec: dict, path: Path) -> bool:
    return _format(spec, path) == "parquet"


def parquet_row(path: Path, spec: dict, row_index: int) -> dict:
    """Read a single row from a Parquet file with bounded row-group LRU caching.

    For normal row groups (``total_byte_size <= 128 MiB``), caches up to 2 decoded Arrow tables
    keyed by ``(path, mtime_ns, size, rg, columns)`` so scanning N tasks in the same shard runs
    in O(1) per row instead of O(N^2) via repeated ``batch_size=1`` rescans. For giant row
    groups (> 128 MiB), falls back to ``batch_size=1`` streaming to stay immune to PyArrow's
    32-bit 2 GiB string-array offset limit.
    """
    import pyarrow.parquet as pq

    if row_index < 0:
        raise IndexError(f"row index {row_index} out of range for {path.name}")
    columns = spec.get("columns")
    col_key = tuple(columns) if columns is not None else None
    st = path.stat()
    pf = pq.ParquetFile(path)
    if spec.get("row_groups") is not None:
        rgs = [int(i) for i in spec["row_groups"] if 0 <= int(i) < pf.num_row_groups]
    else:
        rgs = list(range(pf.num_row_groups))

    seen = 0
    for rg in rgs:
        rg_meta = pf.metadata.row_group(rg)
        rg_rows = rg_meta.num_rows
        if row_index < seen + rg_rows:
            offset = row_index - seen
            if rg_meta.total_byte_size <= _PARQUET_RG_MAX_BYTES:
                cache_key = (str(path.resolve()), st.st_mtime_ns, st.st_size, rg, col_key)
                with _PARQUET_CACHE_LOCK:
                    tbl = _PARQUET_RG_CACHE.get(cache_key)
                    if tbl is not None:
                        _PARQUET_RG_CACHE.move_to_end(cache_key)
                if tbl is None:
                    tbl = pf.read_row_group(rg, columns=columns)
                    with _PARQUET_CACHE_LOCK:
                        _PARQUET_RG_CACHE[cache_key] = tbl
                        _PARQUET_RG_CACHE.move_to_end(cache_key)
                        while len(_PARQUET_RG_CACHE) > _PARQUET_RG_MAX_ENTRIES:
                            _PARQUET_RG_CACHE.popitem(last=False)
                return tbl.slice(offset, 1).to_pylist()[0]
            for idx, batch in enumerate(pf.iter_batches(batch_size=1, columns=columns, row_groups=[rg])):
                if idx == offset:
                    return batch.to_pylist()[0]
            break
        seen += rg_rows
    raise IndexError(f"row index {row_index} out of range for {path.name} (len={seen})")


def rows(path: Path, spec: dict) -> list[dict]:
    """Rows of a tabular asset (jsonl / json list or dict / csv / tsv / parquet)."""
    kind = _format(spec, path)
    if kind == "jsonl":
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if kind == "hf-rows":
        data = json.loads(path.read_text(encoding="utf-8"))
        raw_rows = data.get("rows") if isinstance(data, dict) else data
        if not isinstance(raw_rows, list):
            return []
        return [item["row"] if isinstance(item, dict) and isinstance(item.get("row"), dict) else item for item in raw_rows]
    if kind == "json":
        raw_text = path.read_text(encoding="utf-8")
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError:
            # Many upstream datasets store newline-delimited JSON in a .json file.
            data = [json.loads(line) for line in raw_text.splitlines() if line.strip()]
        if isinstance(data, list):
            return data
        if spec.get("key"):
            cur = data
            for part in str(spec["key"]).split("."):
                cur = cur.get(part) if isinstance(cur, dict) else None
            data = cur
        elif isinstance(data, dict) and isinstance(data.get("rows"), list) and data["rows"] and isinstance(data["rows"][0], dict) and isinstance(data["rows"][0].get("row"), dict):
            data = [item["row"] for item in data["rows"] if isinstance(item, dict) and isinstance(item.get("row"), dict)]
        elif isinstance(data, dict) and isinstance(data.get("data"), list) and not spec.get("dict_values"):
            data = data["data"]
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            if spec.get("dict_values"):
                return [{"_key": k, **(v if isinstance(v, dict) else {"value": v})} for k, v in data.items()]
            return [data]
        return []
    if kind == "csv":
        import sys
        csv.field_size_limit(min(sys.maxsize, 64 * 1024 * 1024))
        return list(csv.DictReader(io.StringIO(path.read_text(encoding="utf-8"))))
    if kind == "tsv":
        import sys
        csv.field_size_limit(min(sys.maxsize, 64 * 1024 * 1024))
        return list(csv.DictReader(io.StringIO(path.read_text(encoding="utf-8")), delimiter="\t"))
    if kind == "parquet":
        import pyarrow.parquet as pq
        columns = spec.get("columns")
        pf = pq.ParquetFile(path)
        if spec.get("row_groups") is not None:
            rgs = [int(i) for i in spec["row_groups"] if 0 <= int(i) < pf.num_row_groups]
            if not rgs:
                return []
        else:
            rgs = None
        out: list[dict] = []
        # Stream with batch_size=1 so multi-row shards whose combined uncompressed string
        # columns exceed PyArrow's 2 GiB 32-bit string offset limit never raise ArrowNotImplementedError.
        for batch in pf.iter_batches(batch_size=1, columns=columns, row_groups=rgs):
            out.extend(batch.to_pylist())
        return out
    raise AssetError(f"{path.name}: not a tabular asset ({kind})")


def value(path: Path, spec: dict):
    """The asset as the value a template or grader uses: text for text files, bytes otherwise."""
    kind = _format(spec, path)
    if kind == "text":
        return read_text(path)
    if kind in ("jsonl", "json", "hf-rows", "csv", "tsv", "parquet"):
        return rows(path, spec)
    return path.read_bytes()


MEDIA = {b"\x89PNG": "image/png", b"\xff\xd8\xff": "image/jpeg", b"GIF8": "image/gif"}


def image_media(data: bytes) -> str:
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return next((m for magic, m in MEDIA.items() if data.startswith(magic)), "image/png")


def audio_format(data: bytes) -> str:
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        return "wav"
    if data.startswith(b"fLaC"):
        return "flac"
    if data.startswith(b"OggS"):
        return "ogg"
    if data.startswith(b"ID3") or (len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0):
        return "mp3"
    if len(data) >= 8 and data[4:8] == b"ftyp":
        return "m4a"
    return "wav"


def content(text: str, images: list[bytes], audios: list[bytes] | None = None):
    """A user message's content: the text alone, or the text then image data-URL and audio input parts."""
    audios = audios or []
    if not images and not audios:
        return text
    parts = [{"type": "text", "text": text}]
    parts += [
        {"type": "image_url", "image_url": {"url": f"data:{image_media(b)};base64," + base64.b64encode(b).decode()}}
        for b in images
    ]
    parts += [
        {"type": "input_audio", "input_audio": {"data": base64.b64encode(b).decode(), "format": audio_format(b)}}
        for b in audios
    ]
    return parts
