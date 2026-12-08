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
import os
import shutil
import subprocess
import tempfile
from pathlib import Path


class MediaError(OSError):
    """Raised when media preprocessing fails or a required host binary (e.g. ffmpeg) is absent."""


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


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


def extract_video_frames(
    video_path: Path,
    state_dir: Path,
    *,
    num_frames: int = 8,
    fps: float | None = None,
    max_dim: int = 768,
    image_format: str = "jpg",
) -> list[bytes]:
    """Deterministically sample frames from a video asset and cache them content-addressed."""
    if image_format not in ("jpg", "png"):
        raise ValueError(f"unsupported video frame format: {image_format!r}")
    if num_frames < 1 or num_frames > 128:
        raise ValueError("num_frames must be between 1 and 128")
    if max_dim < 64 or max_dim > 4096:
        raise ValueError("max_dim must be between 64 and 4096")
    if fps is not None:
        import math
        if not math.isfinite(float(fps)) or float(fps) <= 0:
            raise ValueError("fps must be a positive finite number")

    video_path = Path(video_path)
    src_hash = _file_sha256(video_path)
    key = recipe_digest({
        "op": "video_frames/v1",
        "src_sha256": src_hash,
        "num_frames": num_frames,
        "fps": fps,
        "max_dim": max_dim,
        "format": image_format,
    })[:24]
    cache_dir = Path(state_dir) / "media" / "video" / key
    marker = cache_dir / ".done.json"
    if marker.is_file():
        names = json.loads(marker.read_text(encoding="utf-8"))
        return [(cache_dir / n).read_bytes() for n in names]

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
    cache_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=f".{key}-", dir=cache_dir.parent))
    try:
        pattern = str(tmp_dir / f"frame_%04d.{image_format}")
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(video_path),
               "-vf", vf, "-frames:v", str(num_frames), pattern]
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)
        if done.returncode != 0:
            raise MediaError(f"ffmpeg frame extraction failed: {done.stderr.strip()[-300:]}")
        frames = sorted(tmp_dir.glob(f"frame_*.{image_format}"))
        if not frames:
            raise MediaError(f"ffmpeg extracted 0 frames from {video_path.name}")
        names = [f.name for f in frames]
        (tmp_dir / ".done.json").write_text(json.dumps(names), encoding="utf-8")
        try:
            os.replace(tmp_dir, cache_dir)
        except OSError:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            if not marker.is_file():
                raise
            names = json.loads(marker.read_text(encoding="utf-8"))
        return [(cache_dir / n).read_bytes() for n in names]
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


def normalize_audio(
    audio_path: Path,
    state_dir: Path,
    *,
    sample_rate: int = 16000,
    channels: int = 1,
    target_format: str = "wav",
    max_bytes: int = 24 * 1024 * 1024,
    passthrough_if_no_ffmpeg: bool = True,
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

    src_hash = _file_sha256(audio_path)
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
        fd: int | None = None
        tmp_path: Path | None = None
        try:
            fd, tmp_name = tempfile.mkstemp(prefix=f".{key}-", suffix=f".{target_format}", dir=cache_dir)
            tmp_path = Path(tmp_name)
            os.close(fd)
            fd = None
            cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(audio_path),
                   "-ar", str(sample_rate), "-ac", str(channels), str(tmp_path)]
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
        out_fd: int | None = None
        in_path: Path | None = None
        tmp_path: Path | None = None
        try:
            in_fd, in_name = tempfile.mkstemp(prefix=f".in-{key}-", suffix=f".{detected}", dir=cache_dir)
            in_path = Path(in_name)
            handle = os.fdopen(in_fd, "wb")
            in_fd = None
            with handle:
                handle.write(raw)
            out_fd, out_name = tempfile.mkstemp(prefix=f".out-{key}-", suffix=f".{target_format}", dir=cache_dir)
            tmp_path = Path(out_name)
            os.close(out_fd)
            out_fd = None
            cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(in_path)]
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
            if in_fd is not None:
                os.close(in_fd)
            if out_fd is not None:
                os.close(out_fd)
            if in_path is not None:
                in_path.unlink(missing_ok=True)
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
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
) -> list[bytes]:
    """Render PDF pages to PNG images deterministically via pdftoppm."""
    if max_pages < 1 or max_pages > 128:
        raise ValueError("max_pages must be between 1 and 128")
    if dpi < 36 or dpi > 600:
        raise ValueError("dpi must be between 36 and 600")
    pdf_path = Path(pdf_path)
    src_hash = _file_sha256(pdf_path)
    key = recipe_digest({"op": "pdf_pages/v1", "src_sha256": src_hash, "dpi": dpi, "max_pages": max_pages})[:24]
    cache_dir = Path(state_dir) / "media" / "pdf" / key
    marker = cache_dir / ".done.json"
    if marker.is_file():
        names = json.loads(marker.read_text(encoding="utf-8"))
        return [(cache_dir / n).read_bytes() for n in names]

    pdftoppm = shutil.which("pdftoppm")
    if not pdftoppm:
        raise MediaError("pdftoppm (poppler) is required for PDF page rendering but was not found on PATH")
    cache_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=f".{key}-", dir=cache_dir.parent))
    try:
        prefix = str(tmp_dir / "page")
        cmd = [pdftoppm, "-png", "-r", str(dpi), "-f", "1", "-l", str(max_pages), str(pdf_path), prefix]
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
        names = [p.name for p in pages]
        (tmp_dir / ".done.json").write_text(json.dumps(names), encoding="utf-8")
        try:
            os.replace(tmp_dir, cache_dir)
        except OSError:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            if not marker.is_file():
                raise
            names = json.loads(marker.read_text(encoding="utf-8"))
        return [(cache_dir / n).read_bytes() for n in names]
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
