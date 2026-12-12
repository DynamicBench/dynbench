"""Deterministic multimodal media preprocessors for ``composed`` benchmarks.

Turns pinned video, audio, and PDF assets into model-ready bytes using explicit,
content-addressed recipes whose parameters are hashed into ``composition_sha256``:

- ``extract_video_frames``: deterministic ``ffmpeg`` frame sampling (``num_frames`` or ``fps``,
  ``max_dim``) -> ``list[bytes]`` (JPEG/PNG) cached under ``<state>/media/video/<digest>/``.
- ``normalize_audio``: optional ``ffmpeg`` mono PCM/FLAC normalization plus byte-size guard.
- ``render_pdf_pages``: deterministic ``pdftoppm`` page-to-image rendering for visual PDFs/charts.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable, Sequence

from ..core.io import file_digest as _file_sha256

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MEDIA_LOCKS_GUARD = threading.Lock()
_MEDIA_LOCKS: dict[str, threading.Lock] = {}
_FRAME_MEM_LOCK = threading.Lock()
_FRAME_MEM_CACHE: OrderedDict[tuple[str, str], tuple[int, tuple[bytes, ...]]] = OrderedDict()
_FRAME_MEM_BYTES = 0
_FRAME_MEM_MAX_ENTRIES = 32
_FRAME_MEM_MAX_BYTES = 64 * 1024 * 1024


def clear_media_memory_cache() -> None:
    """Clear the bounded in-process frame cache (primarily for testing and benchmarking)."""
    global _FRAME_MEM_BYTES
    with _FRAME_MEM_LOCK:
        _FRAME_MEM_CACHE.clear()
        _FRAME_MEM_BYTES = 0


def _media_lock(lock_key: str) -> threading.Lock:
    with _MEDIA_LOCKS_GUARD:
        lock = _MEDIA_LOCKS.get(lock_key)
        if lock is None:
            lock = threading.Lock()
            _MEDIA_LOCKS[lock_key] = lock
        return lock


def _resolve_src_sha256(path: Path, src_sha256: str | None) -> str:
    if src_sha256 is not None:
        norm = str(src_sha256).strip().lower()
        if _SHA256_RE.fullmatch(norm):
            return norm
    return _file_sha256(path)


def _mem_cache_get(mem_key: tuple[str, str]) -> list[bytes] | None:
    with _FRAME_MEM_LOCK:
        entry = _FRAME_MEM_CACHE.get(mem_key)
        if entry is None:
            return None
        _FRAME_MEM_CACHE.move_to_end(mem_key)
        return list(entry[1])


def _mem_cache_put(mem_key: tuple[str, str], frames: list[bytes]) -> None:
    global _FRAME_MEM_BYTES
    size = sum(len(b) for b in frames)
    if size > _FRAME_MEM_MAX_BYTES:
        return
    frozen = tuple(frames)
    with _FRAME_MEM_LOCK:
        old = _FRAME_MEM_CACHE.pop(mem_key, None)
        if old is not None:
            _FRAME_MEM_BYTES -= old[0]
        while _FRAME_MEM_CACHE and (
            len(_FRAME_MEM_CACHE) >= _FRAME_MEM_MAX_ENTRIES
            or _FRAME_MEM_BYTES + size > _FRAME_MEM_MAX_BYTES
        ):
            _, (evicted_size, _) = _FRAME_MEM_CACHE.popitem(last=False)
            _FRAME_MEM_BYTES -= evicted_size
        _FRAME_MEM_CACHE[mem_key] = (size, frozen)
        _FRAME_MEM_BYTES += size


class MediaError(OSError):
    """Raised when media preprocessing fails or a required host binary (e.g. ffmpeg) is absent."""


def recipe_digest(spec: dict) -> str:
    """Stable SHA-256 of a media preprocessing recipe for protocol/composition fingerprinting."""
    raw = json.dumps(spec, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _probe_duration(video_path: Path, ffprobe: str) -> float | None:
    done = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)],
        capture_output=True, text=True, timeout=30, check=False,
    )
    if done.returncode != 0:
        return None
    try:
        val = float(done.stdout.strip())
        return val if val > 0 else None
    except ValueError:
        return None


def _cached_frame_dir(cache_dir: Path, key: str, populate: Callable[[Path], list[Path]]) -> list[bytes]:
    """Return cached image bytes from ``cache_dir``, atomically populating via ``populate(tmp_dir)`` on miss.

    Uses per-key single-flight locking so concurrent workers sharing a video/PDF asset run
    ``ffmpeg``/``pdftoppm`` once instead of duplicating work, plus a bounded in-memory LRU cache
    so multi-question tasks referencing the same video skip repeated disk reads.
    """
    mem_key = (str(cache_dir.resolve()), key)
    cached = _mem_cache_get(mem_key)
    if cached is not None:
        return cached
    marker = cache_dir / ".done.json"
    if marker.is_file():
        names = json.loads(marker.read_text(encoding="utf-8"))
        frames = [(cache_dir / n).read_bytes() for n in names]
        _mem_cache_put(mem_key, frames)
        return frames
    with _media_lock(f"frame:{mem_key[0]}"):
        cached = _mem_cache_get(mem_key)
        if cached is not None:
            return cached
        if marker.is_file():
            names = json.loads(marker.read_text(encoding="utf-8"))
            frames = [(cache_dir / n).read_bytes() for n in names]
            _mem_cache_put(mem_key, frames)
            return frames
        cache_dir.parent.mkdir(parents=True, exist_ok=True)
        tmp_dir = Path(tempfile.mkdtemp(prefix=f".{key}-", dir=cache_dir.parent))
        try:
            files = populate(tmp_dir)
            names = [f.name for f in files]
            (tmp_dir / ".done.json").write_text(json.dumps(names), encoding="utf-8")
            try:
                os.replace(tmp_dir, cache_dir)
            except OSError:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                if not marker.is_file():
                    raise
                names = json.loads(marker.read_text(encoding="utf-8"))
            frames = [(cache_dir / n).read_bytes() for n in names]
            _mem_cache_put(mem_key, frames)
            return frames
        except Exception:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise


def _run_ffmpeg_audio(
    ffmpeg: str,
    src_path: Path,
    out_path: Path,
    key: str,
    *,
    sample_rate: int | None,
    channels: int | None,
    target_format: str,
    max_bytes: int,
) -> None:
    """Normalize ``src_path`` via ffmpeg into a temp file and atomically swap into ``out_path``."""
    fd: int | None = None
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=f".out-{key}-", suffix=f".{target_format}", dir=out_path.parent)
        tmp_path = Path(tmp_name)
        os.close(fd)
        fd = None
        cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(src_path)]
        if sample_rate is not None:
            cmd += ["-ar", str(int(sample_rate))]
        if channels is not None:
            cmd += ["-ac", str(int(channels))]
        cmd.append(str(tmp_path))
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=180, check=False)
        if done.returncode != 0:
            raise MediaError(f"ffmpeg audio normalization failed: {done.stderr.strip()[-300:]}")
        size = tmp_path.stat().st_size
        if size > max_bytes:
            raise MediaError(f"normalized audio ({size} bytes) exceeds max_bytes={max_bytes}")
        os.replace(tmp_path, out_path)
        tmp_path = None
    finally:
        if fd is not None:
            os.close(fd)
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def extract_video_frames(
    video_path: Path,
    state_dir: Path,
    *,
    num_frames: int = 8,
    fps: float | None = None,
    max_dim: int = 768,
    image_format: str = "jpg",
    src_sha256: str | None = None,
) -> list[bytes]:
    """Deterministically sample frames from a video asset and cache them content-addressed."""
    if image_format not in ("jpg", "png"):
        raise ValueError(f"unsupported video frame format: {image_format!r}")
    if num_frames < 1 or num_frames > 128:
        raise ValueError("num_frames must be between 1 and 128")
    if max_dim < 64 or max_dim > 4096:
        raise ValueError("max_dim must be between 64 and 4096")
    if fps is not None and (not math.isfinite(float(fps)) or float(fps) <= 0):
        raise ValueError("fps must be a positive finite number")

    video_path = Path(video_path)
    src_hash = _resolve_src_sha256(video_path, src_sha256)
    key = recipe_digest({
        "op": "video_frames/v1",
        "src_sha256": src_hash,
        "num_frames": num_frames,
        "fps": fps,
        "max_dim": max_dim,
        "format": image_format,
    })[:24]
    cache_dir = Path(state_dir) / "media" / "video" / key

    def _populate(tmp_dir: Path) -> list[Path]:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise MediaError("ffmpeg is required for video frame extraction but was not found on PATH")
        ffprobe = shutil.which("ffprobe")
        if fps is None:
            duration = _probe_duration(video_path, ffprobe) if ffprobe else None
            eff_fps = max(1e-4, num_frames / duration) if duration else 1.0
        else:
            eff_fps = float(fps)
        vf = f"fps={eff_fps:.6f},scale='min({max_dim},iw)':'min({max_dim},ih)':force_original_aspect_ratio=decrease"
        # Skip decoding audio/subtitle/data streams (-an -sn -dn); produces bit-for-bit identical video frames.
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-an", "-sn", "-dn", "-i", str(video_path),
               "-vf", vf, "-frames:v", str(num_frames), str(tmp_dir / f"frame_%04d.{image_format}")]
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)
        if done.returncode != 0:
            raise MediaError(f"ffmpeg frame extraction failed: {done.stderr.strip()[-300:]}")
        frames = sorted(tmp_dir.glob(f"frame_*.{image_format}"))
        if not frames:
            raise MediaError(f"ffmpeg extracted 0 frames from {video_path.name}")
        return frames

    return _cached_frame_dir(cache_dir, key, _populate)


def extract_video_frames_batch(
    requests: Sequence[dict],
    state_dir: Path,
    *,
    max_workers: int = 4,
) -> list[list[bytes]]:
    """Extract frames for multiple video requests in parallel with automatic deduplication.

    Each request dict has ``video_path`` and optional ``num_frames``, ``fps``, ``max_dim``,
    ``image_format``, and ``src_sha256``. Returns frame lists in the exact input order.
    """
    if not requests:
        return []
    workers = max(1, min(int(max_workers), 8, len(requests)))

    def _run_one(req: dict) -> list[bytes]:
        return extract_video_frames(
            Path(req["video_path"]),
            state_dir,
            num_frames=int(req.get("num_frames", 8)),
            fps=req.get("fps"),
            max_dim=int(req.get("max_dim", 768)),
            image_format=str(req.get("image_format", "jpg")),
            src_sha256=req.get("src_sha256"),
        )

    if workers == 1:
        return [_run_one(r) for r in requests]

    # Deduplicate identical (path, recipe) work items before launching threads.
    unique_keys: list[tuple] = []
    key_to_req: dict[tuple, dict] = {}
    req_keys: list[tuple] = []
    for req in requests:
        k = (
            str(Path(req["video_path"]).resolve()),
            req.get("src_sha256"),
            int(req.get("num_frames", 8)),
            req.get("fps"),
            int(req.get("max_dim", 768)),
            str(req.get("image_format", "jpg")),
        )
        req_keys.append(k)
        if k not in key_to_req:
            unique_keys.append(k)
            key_to_req[k] = req

    eff_workers = min(workers, len(unique_keys))
    if eff_workers <= 1:
        results = {k: _run_one(key_to_req[k]) for k in unique_keys}
    else:
        results: dict[tuple, list[bytes]] = {}
        with ThreadPoolExecutor(max_workers=eff_workers) as pool:
            futs = {pool.submit(_run_one, key_to_req[k]): k for k in unique_keys}
            for fut in as_completed(futs):
                results[futs[fut]] = fut.result()
    return [list(results[k]) for k in req_keys]


def normalize_audio(
    audio_path: Path,
    state_dir: Path,
    *,
    sample_rate: int = 16000,
    channels: int = 1,
    target_format: str = "wav",
    max_bytes: int = 24 * 1024 * 1024,
    passthrough_if_no_ffmpeg: bool = True,
    src_sha256: str | None = None,
) -> tuple[bytes, str]:
    """Normalize an audio asset via ffmpeg (or validate raw bytes) with a strict size guard."""
    if target_format not in ("wav", "mp3", "flac"):
        raise ValueError(f"unsupported audio target_format: {target_format!r}")
    if max_bytes < 1:
        raise ValueError("max_bytes must be positive")
    audio_path = Path(audio_path)
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        if passthrough_if_no_ffmpeg:
            size = audio_path.stat().st_size
            if size > max_bytes:
                raise MediaError(f"audio {audio_path.name} ({size} bytes) exceeds max_bytes={max_bytes}")
            ext = audio_path.suffix.lstrip(".").lower() or target_format
            return audio_path.read_bytes(), ext
        raise MediaError("ffmpeg is required for audio normalization but was not found on PATH")

    src_hash = _resolve_src_sha256(audio_path, src_sha256)
    key = recipe_digest({
        "op": "audio_norm/v1",
        "src_sha256": src_hash,
        "sample_rate": sample_rate,
        "channels": channels,
        "format": target_format,
    })[:24]
    cache_dir = Path(state_dir) / "media" / "audio"
    cache_dir.mkdir(parents=True, exist_ok=True)
    out_path = cache_dir / f"{key}.{target_format}"
    if not out_path.is_file():
        _run_ffmpeg_audio(
            ffmpeg, audio_path, out_path, key,
            sample_rate=sample_rate, channels=channels,
            target_format=target_format, max_bytes=max_bytes,
        )
    size = out_path.stat().st_size
    if size > max_bytes:
        raise MediaError(f"normalized audio ({size} bytes) exceeds max_bytes={max_bytes}")
    return out_path.read_bytes(), target_format


def normalize_audio_bytes(
    data: bytes,
    state_dir: Path,
    *,
    sample_rate: int | None = 16000,
    channels: int | None = 1,
    target_format: str = "wav",
    max_bytes: int = 24 * 1024 * 1024,
    passthrough_if_no_ffmpeg: bool = True,
    passthrough_if_matching: bool = False,
) -> tuple[bytes, str]:
    """Normalize in-memory audio bytes (e.g. from Parquet structs) via ffmpeg with content-addressed caching."""
    from .assets import audio_format

    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ValueError("audio data must be non-empty bytes")
    raw = bytes(data)
    if target_format not in ("wav", "mp3", "flac"):
        raise ValueError(f"unsupported audio target_format: {target_format!r}")
    if max_bytes < 1:
        raise ValueError("max_bytes must be positive")
    if sample_rate is not None and not (8000 <= int(sample_rate) <= 48000):
        raise ValueError("sample_rate must be between 8000 and 48000")
    if channels is not None and not (1 <= int(channels) <= 2):
        raise ValueError("channels must be 1 or 2")

    detected = audio_format(raw)
    if passthrough_if_matching and detected == target_format and len(raw) <= max_bytes:
        return raw, detected

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        if passthrough_if_no_ffmpeg:
            if len(raw) > max_bytes:
                raise MediaError(f"audio ({len(raw)} bytes) exceeds max_bytes={max_bytes}")
            return raw, detected
        raise MediaError("ffmpeg is required for audio normalization but was not found on PATH")

    src_hash = hashlib.sha256(raw).hexdigest()
    key = recipe_digest({
        "op": "audio_norm_bytes/v1",
        "src_sha256": src_hash,
        "sample_rate": int(sample_rate) if sample_rate is not None else None,
        "channels": int(channels) if channels is not None else None,
        "format": target_format,
    })[:24]
    cache_dir = Path(state_dir) / "media" / "audio"
    cache_dir.mkdir(parents=True, exist_ok=True)
    out_path = cache_dir / f"{key}.{target_format}"
    if not out_path.is_file():
        in_fd: int | None = None
        in_path: Path | None = None
        try:
            in_fd, in_name = tempfile.mkstemp(prefix=f".in-{key}-", suffix=f".{detected}", dir=cache_dir)
            in_path = Path(in_name)
            handle = os.fdopen(in_fd, "wb")
            in_fd = None
            with handle:
                handle.write(raw)
            _run_ffmpeg_audio(
                ffmpeg, in_path, out_path, key,
                sample_rate=sample_rate, channels=channels,
                target_format=target_format, max_bytes=max_bytes,
            )
        finally:
            if in_fd is not None:
                os.close(in_fd)
            if in_path is not None:
                in_path.unlink(missing_ok=True)
    size = out_path.stat().st_size
    if size > max_bytes:
        raise MediaError(f"normalized audio ({size} bytes) exceeds max_bytes={max_bytes}")
    return out_path.read_bytes(), target_format


def render_pdf_pages(
    pdf_path: Path,
    state_dir: Path,
    *,
    dpi: int = 150,
    max_pages: int = 16,
    src_sha256: str | None = None,
) -> list[bytes]:
    """Render PDF pages to PNG images deterministically via pdftoppm."""
    if max_pages < 1 or max_pages > 128:
        raise ValueError("max_pages must be between 1 and 128")
    if dpi < 36 or dpi > 600:
        raise ValueError("dpi must be between 36 and 600")
    pdf_path = Path(pdf_path)
    src_hash = _resolve_src_sha256(pdf_path, src_sha256)
    key = recipe_digest({"op": "pdf_pages/v1", "src_sha256": src_hash, "dpi": dpi, "max_pages": max_pages})[:24]
    cache_dir = Path(state_dir) / "media" / "pdf" / key

    def _populate(tmp_dir: Path) -> list[Path]:
        pdftoppm = shutil.which("pdftoppm")
        if not pdftoppm:
            raise MediaError("pdftoppm (poppler) is required for PDF page rendering but was not found on PATH")
        cmd = [pdftoppm, "-png", "-r", str(dpi), "-f", "1", "-l", str(max_pages), str(pdf_path), str(tmp_dir / "page")]
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=180, check=False)
        if done.returncode != 0:
            raise MediaError(f"pdftoppm failed: {done.stderr.strip()[-300:]}")
        def _page_num(p: Path) -> int:
            try:
                return int(p.stem.rsplit("-", 1)[-1])
            except ValueError:
                return 0
        pages = sorted(tmp_dir.glob("page-*.png"), key=_page_num)
        if not pages:
            raise MediaError(f"pdftoppm produced 0 pages for {pdf_path.name}")
        return pages

    return _cached_frame_dir(cache_dir, key, _populate)
