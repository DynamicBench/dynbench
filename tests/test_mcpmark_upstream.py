"""Unit tests for mcpmark-upstream ZIP 0x5455 (UT) mtime handling and max_turns config."""
from __future__ import annotations

import calendar
import hashlib
import importlib.util
import json
import struct
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV_PATH = ROOT / "benchmarks" / "mcpmark-upstream" / "env.py"
ENTRY_PATH = ROOT / "configs" / "benchmarks" / "entries" / "mcpmark-upstream.json"


def _load_env_module():
    spec = importlib.util.spec_from_file_location("mcpmark_upstream_env", ENV_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _build_ut_extra(mtime: int, *, flags: int = 0x07, prefix: bytes = b"") -> bytes:
    """Build a ZIP extra buffer containing an optional prefix TLV followed by 0x5455 (UT)."""
    ut_data = struct.pack("<BI", flags, mtime)
    if flags & 0x02:
        ut_data += struct.pack("<I", mtime)
    if flags & 0x04:
        ut_data += struct.pack("<I", mtime)
    return prefix + struct.pack("<HH", 0x5455, len(ut_data)) + ut_data


def test_zip_extract_restores_exact_ut_timestamp_without_tz_shift(tmp_path: Path):
    env = _load_env_module()
    zip_path = tmp_path / "workspace.zip"
    dest_dir = tmp_path / "extracted"

    # sg.jpg from upstream file_property.zip:
    # DOS local time is 2025-07-09 23:40:02 CST (UTC+8), while UT epoch is 1752075602 (UTC).
    dos_dt = (2025, 7, 9, 23, 40, 2)
    expected_ut = 1752075602
    assert calendar.timegm(dos_dt + (0, 0, 0)) == expected_ut + 28800

    # Also test a second member with a preceding TLV record (0x7875 UX) before 0x5455 (UT).
    ux_tlv = struct.pack("<HH", 0x7875, 4) + b"\x01\x01\x00\x00"
    bridge_dos = (2025, 8, 6, 16, 24, 56)
    bridge_ut = 1754468696

    with zipfile.ZipFile(zip_path, "w") as zf:
        sg_info = zipfile.ZipInfo("file_property/sg.jpg", date_time=dos_dt)
        sg_info.extra = _build_ut_extra(expected_ut, flags=0x07)
        zf.writestr(sg_info, b"jpeg-sg")

        bridge_info = zipfile.ZipInfo("file_property/bridge.jpg", date_time=bridge_dos)
        bridge_info.extra = _build_ut_extra(bridge_ut, flags=0x01, prefix=ux_tlv)
        zf.writestr(bridge_info, b"jpeg-bridge")

    env._extract_workspace_zip(zip_path, dest_dir)

    sg_extracted = dest_dir / "sg.jpg"
    bridge_extracted = dest_dir / "bridge.jpg"
    assert sg_extracted.is_file()
    assert bridge_extracted.is_file()
    assert int(sg_extracted.stat().st_mtime) == expected_ut
    assert int(bridge_extracted.stat().st_mtime) == bridge_ut


def test_zip_extract_falls_back_to_dos_time_when_ut_absent_or_malformed(tmp_path: Path):
    env = _load_env_module()
    zip_path = tmp_path / "fallback.zip"
    dest_dir = tmp_path / "extracted"

    dos_dt = (2025, 7, 9, 23, 40, 2)
    expected_dos_utc = float(calendar.timegm(dos_dt + (0, 0, 0)))

    with zipfile.ZipFile(zip_path, "w") as zf:
        plain = zipfile.ZipInfo("ws/plain.txt", date_time=dos_dt)
        plain.extra = b""
        zf.writestr(plain, b"plain")

        no_mtime_flag = zipfile.ZipInfo("ws/atime_only.txt", date_time=dos_dt)
        # flags=0x02 (atime only, mtime bit 0x01 unset)
        no_mtime_flag.extra = struct.pack("<HHBI", 0x5455, 5, 0x02, 1700000000)
        zf.writestr(no_mtime_flag, b"atime")

        short_ut = zipfile.ZipInfo("ws/short_ut.txt", date_time=dos_dt)
        # Valid TLV framing, but data_size=3 (< 5) so no 4-byte mtime present.
        short_ut.extra = struct.pack("<HH", 0x5455, 3) + b"\x07\x01\x02"
        zf.writestr(short_ut, b"short")

    env._extract_workspace_zip(zip_path, dest_dir)

    for name in ("plain.txt", "atime_only.txt", "short_ut.txt"):
        p = dest_dir / name
        assert p.is_file()
        assert p.stat().st_mtime == expected_dos_utc

    # Malformed TLV claiming more bytes than remain in extra must fall back safely.
    truncated_info = zipfile.ZipInfo("ws/truncated.txt", date_time=dos_dt)
    truncated_info.extra = struct.pack("<HH", 0x5455, 13) + b"\x07\x01\x02"
    assert env._zip_member_mtime(truncated_info) == expected_dos_utc


def test_mcpmark_upstream_entry_max_turns_and_env_sha256():
    entry = json.loads(ENTRY_PATH.read_text(encoding="utf-8"))
    interaction = entry["catalog"]["composition"]["interaction"]
    assert interaction["max_turns"] == 200

    actual_sha = hashlib.sha256(ENV_PATH.read_bytes()).hexdigest()
    assert interaction["environment"]["sha256"] == actual_sha
