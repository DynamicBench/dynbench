"""Unit, security, concurrency, and equivalence tests for content-addressed checker compile cache."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from dynbench.compose.compile_cache import (
    CheckerCompileCache,
    CheckerCompileError,
    checker_cache_key,
    default_checker_cache_dir,
)
from dynbench.compose.graders import CheckerCompileCache as GradersCacheExport

# Minimal testlib-style C++ special judge (exit 0=_ok, 1=_wa, 2=_pe):
# Checks that candidate output contains two integers summing to the integer in input file.
SAMPLE_CPP_CHECKER = r"""
#include <fstream>
#include <iostream>
#include <string>

int main(int argc, char** argv) {
    if (argc < 4) return 3;
    std::ifstream fin(argv[1]);
    std::ifstream fout(argv[2]);
    std::ifstream fans(argv[3]);
    long long target = 0;
    if (!(fin >> target)) return 3;
    long long a = 0, b = 0;
    if (!(fout >> a >> b)) return 2; // presentation / parse error
    std::string extra;
    if (fout >> extra) return 2;
    return (a + b == target) ? 0 : 1;
}
"""


def _host_cpp_compiler() -> str | None:
    for cand in ("g++", "clang++", "c++"):
        if shutil.which(cand):
            return cand
    return None


def test_checker_cache_key_determinism_and_invalidation():
    k1 = checker_cache_key(SAMPLE_CPP_CHECKER, "g++ 14.2.0", ("-O1", "-std=c++17"))
    k2 = checker_cache_key(SAMPLE_CPP_CHECKER, "g++ 14.2.0", ["-O1", "-std=c++17"])
    assert k1 == k2 and len(k1) == 64

    # Any change to source, compiler version, flags, target, or extra_deps changes the key.
    assert checker_cache_key(SAMPLE_CPP_CHECKER + "\n// diff", "g++ 14.2.0", ("-O1", "-std=c++17")) != k1
    assert checker_cache_key(SAMPLE_CPP_CHECKER, "g++ 13.2.0", ("-O1", "-std=c++17")) != k1
    assert checker_cache_key(SAMPLE_CPP_CHECKER, "g++ 14.2.0", ("-O2", "-std=c++17")) != k1
    assert checker_cache_key(SAMPLE_CPP_CHECKER, "g++ 14.2.0", ("-O1", "-std=c++17"), target="docker:abc") != k1
    assert (
        checker_cache_key(
            SAMPLE_CPP_CHECKER, "g++ 14.2.0", ("-O1", "-std=c++17"), extra_deps={"testlib.h": "aaa"}
        )
        != checker_cache_key(
            SAMPLE_CPP_CHECKER, "g++ 14.2.0", ("-O1", "-std=c++17"), extra_deps={"testlib.h": "bbb"}
        )
    )
    assert GradersCacheExport is CheckerCompileCache


def test_real_cpp_compile_cache_hit_speedup_readonly_and_verdict_equivalence(tmp_path: Path):
    compiler = _host_cpp_compiler()
    if compiler is None:
        pytest.skip("no host C++ compiler available")

    cache = CheckerCompileCache(default_checker_cache_dir(tmp_path))

    # Cold compile.
    t_cold0 = time.monotonic()
    cold = cache.get_or_compile(SAMPLE_CPP_CHECKER, flags=("-O1", "-std=c++17"), compiler=compiler)
    cold_wall = time.monotonic() - t_cold0
    assert cold.cache_hit is False
    assert cold.binary_path.is_file()
    assert cold.meta_path.is_file()

    # Enforce strict read-only permissions (0555 binary, 0444 metadata).
    bin_mode = stat.S_IMODE(cold.binary_path.stat().st_mode)
    meta_mode = stat.S_IMODE(cold.meta_path.stat().st_mode)
    assert bin_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH) == 0
    assert bin_mode & stat.S_IXUSR != 0
    assert meta_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH) == 0
    if os.geteuid() != 0:
        with pytest.raises(PermissionError):
            open(cold.binary_path, "wb")

    # Warm hit: instant lookup, zero recompilation.
    t_warm0 = time.monotonic()
    warm = cache.get_or_compile(SAMPLE_CPP_CHECKER, flags=("-O1", "-std=c++17"), compiler=compiler)
    warm_wall = time.monotonic() - t_warm0
    assert warm.cache_hit is True
    assert warm.compile_seconds == 0.0
    assert warm.binary_path == cold.binary_path
    assert warm.binary_sha256 == cold.binary_sha256
    assert warm_wall < cold_wall
    assert cache.stats() == {"hits": 1, "misses": 1, "compiles": 1, "corrupt_recompiles": 0}

    # Equivalence proof: compile a fresh reference binary outside the cache and verify identical verdicts.
    ref_src = tmp_path / "ref_checker.cpp"
    ref_bin = tmp_path / "ref_checker"
    ref_src.write_text(SAMPLE_CPP_CHECKER, encoding="utf-8")
    subprocess.run([compiler, "-O1", "-std=c++17", "-o", str(ref_bin), str(ref_src)], check=True)

    cases = [
        ("10\n", "4 6\n", "5 5\n", 0),      # valid alternative answer -> _ok (0)
        ("10\n", "4 7\n", "5 5\n", 1),      # wrong sum -> _wa (1)
        ("10\n", "not_nums\n", "5 5\n", 2), # malformed -> _pe (2)
        ("10\n", "4 6 extra\n", "5 5\n", 2),
    ]
    for idx, (inp, out, ans, expected_rc) in enumerate(cases):
        in_p = tmp_path / f"in_{idx}.txt"
        out_p = tmp_path / f"out_{idx}.txt"
        ans_p = tmp_path / f"ans_{idx}.txt"
        in_p.write_text(inp, encoding="utf-8")
        out_p.write_text(out, encoding="utf-8")
        ans_p.write_text(ans, encoding="utf-8")
        r_ref = subprocess.run([str(ref_bin), str(in_p), str(out_p), str(ans_p)], check=False)
        r_cached = subprocess.run([str(warm.binary_path), str(in_p), str(out_p), str(ans_p)], check=False)
        assert r_ref.returncode == r_cached.returncode == expected_rc


def test_compile_cache_detects_corruption_and_symlink_tampering(tmp_path: Path):
    calls = {"n": 0}

    def fake_compile(src: Path, out: Path) -> None:
        calls["n"] += 1
        out.write_bytes(b"\x7fELF-fake-binary-v1")

    cache = CheckerCompileCache(tmp_path / "cache")
    first = cache.get_or_compile(
        SAMPLE_CPP_CHECKER,
        flags=("-O1",),
        compiler_version="g++ 14.2.0",
        compile_fn=fake_compile,
    )
    assert calls["n"] == 1
    assert first.cache_hit is False

    # Corrupt cached binary bytes -> integrity check detects mismatch and recompiles cleanly.
    os.chmod(first.binary_path, 0o644)
    first.binary_path.write_bytes(b"TAMPERED")
    rebuilt = cache.get_or_compile(
        SAMPLE_CPP_CHECKER,
        flags=("-O1",),
        compiler_version="g++ 14.2.0",
        compile_fn=fake_compile,
    )
    assert calls["n"] == 2
    assert rebuilt.cache_hit is False
    assert rebuilt.binary_sha256 == first.binary_sha256
    assert cache.stats()["corrupt_recompiles"] == 1

    # Symlink replacement attack -> rejected and atomically replaced with a real file.
    decoy = tmp_path / "decoy"
    decoy.write_bytes(b"decoy")
    os.chmod(rebuilt.binary_path, 0o644)
    rebuilt.binary_path.unlink()
    rebuilt.binary_path.symlink_to(decoy)
    rebuilt2 = cache.get_or_compile(
        SAMPLE_CPP_CHECKER,
        flags=("-O1",),
        compiler_version="g++ 14.2.0",
        compile_fn=fake_compile,
    )
    assert calls["n"] == 3
    assert not rebuilt2.binary_path.is_symlink()
    assert rebuilt2.binary_path.read_bytes() == b"\x7fELF-fake-binary-v1"


def test_compile_cache_concurrent_same_key_compiles_once(tmp_path: Path):
    compile_count = {"n": 0}

    def slow_compile(src: Path, out: Path) -> None:
        compile_count["n"] += 1
        time.sleep(0.08)
        out.write_bytes(b"compiled-elf-payload")

    cache = CheckerCompileCache(tmp_path / "cache")

    def worker(_):
        return cache.get_or_compile(
            SAMPLE_CPP_CHECKER,
            flags=("-O1", "-std=c++17"),
            compiler_version="g++ 14.2.0",
            compile_fn=slow_compile,
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(worker, range(8)))

    assert compile_count["n"] == 1
    assert sum(1 for r in results if not r.cache_hit) == 1
    assert sum(1 for r in results if r.cache_hit) == 7
    assert len({r.binary_sha256 for r in results}) == 1


def test_docker_compile_and_single_binary_ro_mount_contract(tmp_path: Path):
    commands: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        commands.append(list(cmd))
        if cmd[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="sha256:" + "e" * 64 + "\n", stderr="")
        if "--version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="g++ (Debian 14.2.0) 14.2.0\n", stderr="")
        if cmd[:2] == ["docker", "run"]:
            # Find /out mount and write compiled binary.
            for idx, arg in enumerate(cmd):
                if arg == "-v" and cmd[idx + 1].endswith(":/out:rw"):
                    out_dir = Path(cmd[idx + 1].split(":", 1)[0])
                    (out_dir / "checker").write_bytes(b"\x7fELF-container-checker")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    img = "dynbench/aethercode@sha256:" + "f" * 64
    cache = CheckerCompileCache(tmp_path / "cache", run_fn=fake_run)
    entry = cache.get_or_compile_in_docker(SAMPLE_CPP_CHECKER, docker_image=img)
    assert entry.cache_hit is False
    assert entry.binary_path.read_bytes() == b"\x7fELF-container-checker"

    # Second call is a pure cache hit: zero extra docker run commands!
    before_calls = len(commands)
    entry2 = cache.get_or_compile_in_docker(SAMPLE_CPP_CHECKER, docker_image=img)
    assert entry2.cache_hit is True
    assert len(commands) == before_calls

    # Verify hardened Docker compile flags.
    compile_cmd = [c for c in commands if "/src/checker.cpp" in c][0]
    assert "--network" in compile_cmd and "none" in compile_cmd
    assert "--read-only" in compile_cmd
    assert "--cap-drop=ALL" in compile_cmd
    assert any(a.endswith(":/src:ro") for a in compile_cmd)

    # Single-binary read-only mount rejects traversal and mounts :ro.
    assert entry.docker_ro_mount() == (str(entry.binary_path), "/opt/cached_checker/checker", "ro")
    assert entry.docker_ro_volume_arg() == ["-v", f"{entry.binary_path}:/opt/cached_checker/checker:ro"]
    with pytest.raises(ValueError):
        entry.docker_ro_mount("../escape")


def test_compile_cache_error_propagates_cleanly_without_partial_entry(tmp_path: Path):
    def fail_compile(src: Path, out: Path) -> None:
        raise CheckerCompileError("syntax error at line 1")

    cache = CheckerCompileCache(tmp_path / "cache")
    with pytest.raises(CheckerCompileError, match="syntax error"):
        cache.get_or_compile("invalid c++", flags=("-O1",), compiler_version="g++ 14.2.0", compile_fn=fail_compile)
    assert [p for p in (tmp_path / "cache" / "bins").rglob("*") if p.is_file()] == []


def test_compile_cache_rejects_unsafe_source_filename(tmp_path: Path):
    cache = CheckerCompileCache(tmp_path / "cache")
    for bad in ("", ".", "..", "../escape.cpp", "sub/checker.cpp", "/abs/checker.cpp", "a\\b.cpp", "bad\x00.cpp"):
        with pytest.raises(ValueError, match="safe basename"):
            cache.get_or_compile(
                SAMPLE_CPP_CHECKER,
                flags=("-O1",),
                compiler_version="g++ 14.2.0",
                compile_fn=lambda src, out: out.write_bytes(b"ok"),
                source_filename=bad,
            )
