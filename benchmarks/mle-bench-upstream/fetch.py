"""On-demand upstream fetcher for mle-bench-upstream (openai/mle-bench@507f92e1, MIT).

Invoked by ``dynbench data pull --select mle-bench-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/mle-bench-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id mle-bench-upstream [--limit N]

Downloads official Kaggle competition archives directly from Kaggle API (requiring
``~/.kaggle/kaggle.json`` or ``KAGGLE_USERNAME``/``KAGGLE_KEY``) and pinned competition
descriptions/leaderboards directly from ``openai/mle-bench@507f92e1138bb6e40dac5c6ee7a6758e6424bf97``.
Verifies exact SHA-256 and upstream ``checksums.yaml`` MD5 digests, reproduces the exact
official ``prepare.py`` 90/10 ``train_test_split(random_state=0)`` in pure Python stdlib
(bit-for-bit MD5 verified on private test answers), stages ONLY public competition files under
gitignored ``<out>/public/<slug>/``, and materializes ``<out>/tasks.jsonl``.
"""
from __future__ import annotations

import argparse
import base64
import csv
import gzip
import hashlib
import io
import json
import math
import os
import re
import statistics
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections import Counter
from pathlib import Path
from typing import Any

UPSTREAM_REPO = "openai/mle-bench"
UPSTREAM_REVISION = "507f92e1138bb6e40dac5c6ee7a6758e6424bf97"
RAW_GH_BASE = f"https://raw.githubusercontent.com/{UPSTREAM_REPO}/{UPSTREAM_REVISION}/mlebench/competitions"
MEDIA_GH_BASE = f"https://media.githubusercontent.com/media/{UPSTREAM_REPO}/{UPSTREAM_REVISION}/mlebench/competitions"

COMPETITIONS: tuple[dict[str, Any], ...] = (
    {
        "slug": "nomad2018-predict-transparent-conductors",
        "name": "Nomad2018 Predicting Transparent Conductors",
        "domain": "tabular-regression",
        "metric_name": "mean-column-wise-rmsle",
        "id_column": "id",
        "target_columns": ["formation_energy_ev_natom", "bandgap_energy_ev"],
        "is_lower_better": True,
        "pass_criterion": "above_median",
        "kaggle_zip_sha256": "f0707e29bee9f5c0f4079396926d27ceec69a3aaefd632bcf1c16a6d6014021f",
        "kaggle_zip_md5": "faf192f27aa208d8da5ab99d41bd9e39",
        "private_test_md5": "fc17cf7adf422874ce65f2b1b1265d98",
        "description_sha256": "d70aa4ad5bd3c2d460b750ae26b7f3572271dcab50499f4c8de66f7d6c45e1ad",
        "leaderboard_sha256": "e076672052acbaf323557cce20ab40cdde6310b66cf680c90982a29d8cb28ab5",
        "extra_note": (
            "`/workspace/data/extra.tar.gz` contains 3D atomic geometry files "
            "(`train/<id>/geometry.xyz` and `test/<id>/geometry.xyz`) matching the re-indexed IDs."
        ),
    },
    {
        "slug": "spooky-author-identification",
        "name": "Spooky Author Identification",
        "domain": "nlp-classification",
        "metric_name": "multi-class-log-loss",
        "id_column": "id",
        "target_columns": ["EAP", "HPL", "MWS"],
        "is_lower_better": True,
        "pass_criterion": "above_median",
        "kaggle_zip_sha256": "95a2f8a0c9b37a9cbe37a2847b0b353f5d722322958cf5d0a588951d463be88e",
        "kaggle_zip_md5": "8f12d4f1f138f3867e881293b9bc54ee",
        "private_test_md5": "fb1381c6c9a7e9efd236c625807a0c8a",
        "description_sha256": "35d7de46d74377f997bdc7f5859e36ca3311fb4ae2e37ab63491a9d7c72661bd",
        "leaderboard_sha256": "1087afc671c8eddcca7f8dc792a4d55877213ce86ac9d1f8c7b280edd0eb2514",
        "extra_note": "No auxiliary files are needed beyond `/workspace/data/train.csv`, `test.csv`, and `sample_submission.csv`.",
    },
)


class _NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    """Strip Authorization on cross-host redirects and block HTTPS downgrades."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_p = urllib.parse.urlparse(req.full_url)
        new_p = urllib.parse.urlparse(urllib.parse.urljoin(req.full_url, newurl))
        if old_p.scheme == "https" and new_p.scheme != "https":
            raise RuntimeError(f"refusing HTTPS downgrade redirect to {new_p.scheme}://")
        if new_p.scheme not in ("http", "https"):
            raise RuntimeError(f"refusing redirect to unsupported scheme {new_p.scheme!r}")
        next_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if next_req is not None and (new_p.netloc or "").lower() != (old_p.netloc or "").lower():
            next_req.remove_header("Authorization")
            next_req.remove_header("authorization")
        return next_req


class NumpyMT19937:
    """Pure-Python exact implementation of ``numpy.random.RandomState(seed).permutation(n)``.

    Matches ``sklearn.model_selection.train_test_split(..., test_size=0.1, random_state=0)``
    bit-for-bit without requiring numpy or scikit-learn in the host fetch environment.
    """

    def __init__(self, seed: int) -> None:
        self.mt = [0] * 624
        self.mt[0] = seed & 0xFFFFFFFF
        for i in range(1, 624):
            self.mt[i] = (1812433253 * (self.mt[i - 1] ^ (self.mt[i - 1] >> 30)) + i) & 0xFFFFFFFF
        self.index = 624

    def _twist(self) -> None:
        for i in range(624):
            y = (self.mt[i] & 0x80000000) + (self.mt[(i + 1) % 624] & 0x7FFFFFFF)
            self.mt[i] = self.mt[(i + 397) % 624] ^ (y >> 1)
            if y & 1:
                self.mt[i] ^= 0x9908B0DF
        self.index = 0

    def uint32(self) -> int:
        if self.index >= 624:
            self._twist()
        y = self.mt[self.index]
        self.index += 1
        y ^= y >> 11
        y ^= (y << 7) & 0x9D2C5680
        y ^= (y << 15) & 0xEFC60000
        y ^= y >> 18
        return y & 0xFFFFFFFF

    def bounded_uint32(self, mx: int) -> int:
        if mx == 0:
            return 0
        mask = mx
        mask |= mask >> 1
        mask |= mask >> 2
        mask |= mask >> 4
        mask |= mask >> 8
        mask |= mask >> 16
        while True:
            val = self.uint32() & mask
            if val <= mx:
                return val

    def permutation(self, n: int) -> list[int]:
        arr = list(range(n))
        for i in range(n - 1, 0, -1):
            j = self.bounded_uint32(i)
            arr[i], arr[j] = arr[j], arr[i]
        return arr


def sklearn_train_test_indices(n: int, *, test_size: float = 0.1, random_state: int = 0) -> tuple[list[int], list[int]]:
    """Reproduce ``sklearn.model_selection.train_test_split(range(n), test_size=0.1, random_state=0)``."""
    n_test = math.ceil(test_size * n)
    perm = NumpyMT19937(random_state).permutation(n)
    return perm[n_test:], perm[:n_test]


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _md5_bytes(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _kaggle_credentials(env: dict[str, str]) -> tuple[str, str]:
    user = (env.get("KAGGLE_USERNAME") or "").strip()
    key = (env.get("KAGGLE_KEY") or "").strip()
    if user and key:
        return user, key
    kpath = Path.home() / ".kaggle" / "kaggle.json"
    if kpath.is_file():
        data = json.loads(kpath.read_text(encoding="utf-8"))
        u = str(data.get("username", "")).strip()
        k = str(data.get("key", "")).strip()
        if u and k:
            return u, k
    raise RuntimeError("Kaggle credentials required (KAGGLE_USERNAME/KAGGLE_KEY or ~/.kaggle/kaggle.json)")


def _make_opener(proxy: str | None) -> urllib.request.OpenerDirector:
    handlers: list[urllib.request.BaseHandler] = [_NoDowngradeRedirect()]
    if proxy:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener(*handlers)


def _download_pinned(
    url: str,
    dest: Path,
    expected_sha256: str,
    *,
    expected_md5: str | None = None,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    search_dirs: tuple[Path, ...] = (),
) -> Path:
    for cand in (dest, *(d / dest.name for d in search_dirs)):
        if cand.is_file() and _sha256_file(cand) == expected_sha256:
            if cand != dest:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(cand.read_bytes())
            return dest

    dest.parent.mkdir(parents=True, exist_ok=True)
    opener = _make_opener(proxy)
    req_headers = {"User-Agent": "DynBench/1.0", **(headers or {})}
    last_err: Exception | None = None
    for attempt in range(4):
        fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
        tmp = Path(tmp_name)
        try:
            req = urllib.request.Request(url, headers=req_headers)
            h_sha = hashlib.sha256()
            h_md5 = hashlib.md5()
            with opener.open(req, timeout=180) as resp, os.fdopen(fd, "wb") as out:
                while chunk := resp.read(1 << 20):
                    h_sha.update(chunk)
                    h_md5.update(chunk)
                    out.write(chunk)
            got_sha = h_sha.hexdigest()
            got_md5 = h_md5.hexdigest()
            if got_sha != expected_sha256:
                raise RuntimeError(f"SHA-256 mismatch for {dest.name}: expected {expected_sha256}, got {got_sha}")
            if expected_md5 and got_md5 != expected_md5:
                raise RuntimeError(f"MD5 mismatch for {dest.name}: expected {expected_md5}, got {got_md5}")
            os.replace(tmp, dest)
            return dest
        except (urllib.error.URLError, OSError) as exc:
            last_err = exc
            if tmp.exists():
                tmp.unlink(missing_ok=True)
            if attempt < 3:
                time.sleep(2 ** attempt)
        except Exception:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
            raise
    raise RuntimeError(f"failed to download {dest.name} after retries: {last_err}")


def _compute_leaderboard_thresholds(leaderboard_csv: str) -> dict[str, Any]:
    """Exact port of ``mlebench/grade_helpers.py:Grader.rank_score`` threshold rules."""
    rows = list(csv.DictReader(io.StringIO(leaderboard_csv)))
    scores = [float(r["score"]) for r in rows]
    if not scores:
        raise RuntimeError("empty leaderboard.csv")
    n = len(scores)
    is_lower_better = bool(scores[0] < scores[-1])

    def at(pos: int) -> float:
        return float(scores[pos - 1])

    if 1 <= n < 100:
        gold = at(max(1, int(n * 0.1)))
        silver = at(max(1, int(n * 0.2)))
        bronze = at(max(1, int(n * 0.4)))
    elif 100 <= n < 250:
        gold = at(10)
        silver = at(max(1, int(n * 0.2)))
        bronze = at(max(1, int(n * 0.4)))
    elif 250 <= n < 1000:
        gold = at(10 + int(n * 0.002))
        silver = at(50)
        bronze = at(100)
    else:
        gold = at(10 + int(n * 0.002))
        silver = at(max(1, int(n * 0.05)))
        bronze = at(max(1, int(n * 0.1)))

    return {
        "leaderboard_teams": n,
        "is_lower_better": is_lower_better,
        "gold_threshold": gold,
        "silver_threshold": silver,
        "bronze_threshold": bronze,
        "median_threshold": float(statistics.median(scores)),
    }


def _build_deterministic_targz(members: list[tuple[str, bytes]]) -> bytes:
    """Create a bit-for-bit reproducible gzipped tar archive (mtime=0, uid=0, gid=0)."""
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w") as tf:
            for arcname, payload in sorted(members, key=lambda x: x[0]):
                ti = tarfile.TarInfo(name=arcname)
                ti.size = len(payload)
                ti.mtime = 0
                ti.uid = 0
                ti.gid = 0
                ti.uname = "root"
                ti.gname = "root"
                ti.mode = 0o644
                tf.addfile(ti, io.BytesIO(payload))
    return buf.getvalue()


def _train_nomad2018_baseline(train_rows: list[dict[str, str]], test_rows: list[dict[str, str]]) -> str:
    """Genuine non-tautological pure-Python RBF-kernel model trained ONLY on ``public/train.csv``."""
    fcols = (
        "number_of_total_atoms",
        "percent_atom_al",
        "percent_atom_ga",
        "percent_atom_in",
        "lattice_vector_1_ang",
        "lattice_vector_2_ang",
        "lattice_vector_3_ang",
        "lattice_angle_alpha_degree",
        "lattice_angle_beta_degree",
        "lattice_angle_gamma_degree",
    )

    def feat(r: dict[str, str]) -> list[float]:
        v = [float(r[c]) for c in fcols]
        vol = v[4] * v[5] * v[6]
        v.append(vol)
        v.append(vol / max(v[0], 1.0))
        return v

    x_tr = [feat(r) for r in train_rows]
    x_te = [feat(r) for r in test_rows]
    sg_tr = [int(float(r["spacegroup"])) for r in train_rows]
    sg_te = [int(float(r["spacegroup"])) for r in test_rows]
    d = len(x_tr[0])
    mu = [sum(x[j] for x in x_tr) / len(x_tr) for j in range(d)]
    sd = [max(1e-8, math.sqrt(sum((x[j] - mu[j]) ** 2 for x in x_tr) / len(x_tr))) for j in range(d)]
    x_tr_s = [[(x[j] - mu[j]) / sd[j] for j in range(d)] for x in x_tr]
    x_te_s = [[(x[j] - mu[j]) / sd[j] for j in range(d)] for x in x_te]
    y0 = [math.log1p(float(r["formation_energy_ev_natom"])) for r in train_rows]
    y1 = [math.log1p(float(r["bandgap_energy_ev"])) for r in train_rows]

    bw = 0.3
    inv_2bw2 = 1.0 / (2.0 * bw * bw)
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["id", "formation_energy_ev_natom", "bandgap_energy_ev"])
    for idx, xt in enumerate(x_te_s):
        sgt = sg_te[idx]
        wsum = p0 = p1 = 0.0
        for j, x in enumerate(x_tr_s):
            d2 = sum((xt[k] - x[k]) ** 2 for k in range(d)) + (0.0 if sg_tr[j] == sgt else 4.0)
            w = math.exp(-d2 * inv_2bw2)
            wsum += w
            p0 += w * y0[j]
            p1 += w * y1[j]
        pr0 = max(0.0, math.expm1(p0 / max(wsum, 1e-12)))
        pr1 = max(0.0, math.expm1(p1 / max(wsum, 1e-12)))
        writer.writerow([test_rows[idx]["id"], f"{pr0:.6f}", f"{pr1:.6f}"])
    return out.getvalue()


def _train_spooky_baseline(train_rows: list[dict[str, str]], test_rows: list[dict[str, str]]) -> str:
    """Genuine non-tautological pure-Python word+char NB blend trained ONLY on ``public/train.csv``."""
    classes = ("EAP", "HPL", "MWS")
    tok_re = re.compile(r"[A-Za-z']+|[,.;:!?]")

    def word_feats(text: str) -> list[str]:
        w = tok_re.findall(text.lower())
        return w + [w[i] + "_" + w[i + 1] for i in range(len(w) - 1)]

    def char_feats(text: str) -> list[str]:
        t = " " + text.lower() + " "
        res: list[str] = []
        for n in (3, 4):
            for i in range(len(t) - n + 1):
                res.append(t[i : i + n])
        return res

    def fit_predict(feat_fn, alpha: float, temp: float) -> list[list[float]]:
        cc: Counter[str] = Counter()
        fc: dict[str, Counter[str]] = {c: Counter() for c in classes}
        tf: dict[str, int] = {c: 0 for c in classes}
        vocab: set[str] = set()
        for r in train_rows:
            c = r["author"]
            cc[c] += 1
            fs = feat_fn(r["text"])
            fc[c].update(fs)
            tf[c] += len(fs)
            vocab.update(fs)
        v_size = len(vocab)
        n_total = sum(cc.values())
        probs: list[list[float]] = []
        for r in test_rows:
            fs = feat_fn(r["text"])
            logs: list[float] = []
            for c in classes:
                s = math.log(cc[c] / n_total)
                denom = math.log(tf[c] + alpha * v_size)
                fdict = fc[c]
                for f in fs:
                    if f in vocab:
                        s += math.log(fdict[f] + alpha) - denom
                logs.append(s * temp)
            mx = max(logs)
            exps = [math.exp(x - mx) for x in logs]
            z = sum(exps)
            probs.append([e / z for e in exps])
        return probs

    pw = fit_predict(word_feats, alpha=0.25, temp=0.42)
    pc = fit_predict(char_feats, alpha=0.25, temp=0.14)
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["id", *classes])
    for idx, r in enumerate(test_rows):
        b = [0.7 * pw[idx][k] + 0.3 * pc[idx][k] for k in range(3)]
        s = sum(b)
        b = [v / s for v in b]
        # Format with 8 decimal places and adjust last entry to sum strictly to 1.0
        p0 = round(b[0], 8)
        p1 = round(b[1], 8)
        p2 = round(max(0.0, 1.0 - p0 - p1), 8)
        writer.writerow([r["id"], f"{p0:.8f}", f"{p1:.8f}", f"{p2:.8f}"])
    return out.getvalue()


def _prepare_nomad2018(zip_path: Path, expected_private_md5: str) -> dict[str, Any]:
    with zipfile.ZipFile(zip_path, "r") as zf:
        with zipfile.ZipFile(io.BytesIO(zf.read("train.csv.zip")), "r") as inner_csv:
            raw_train_csv = inner_csv.read("train.csv").decode("utf-8")
        train_xyz_raw = zf.read("train.zip")

    all_rows = list(csv.DictReader(io.StringIO(raw_train_csv)))
    cols = list(all_rows[0].keys())
    feat_cols = [c for c in cols if c not in ("formation_energy_ev_natom", "bandgap_energy_ev")]
    tr_idx, te_idx = sklearn_train_test_indices(len(all_rows), test_size=0.1, random_state=0)

    old_train_to_new: dict[int, int] = {}
    pub_train_rows: list[dict[str, str]] = []
    for new_id, idx in enumerate(tr_idx, start=1):
        r = dict(all_rows[idx])
        old_train_to_new[int(r["id"])] = new_id
        r["id"] = str(new_id)
        pub_train_rows.append(r)

    old_test_to_new: dict[int, int] = {}
    pub_test_rows: list[dict[str, str]] = []
    priv_test_rows: list[dict[str, str]] = []
    for new_id, idx in enumerate(te_idx, start=1):
        r = dict(all_rows[idx])
        old_test_to_new[int(r["id"])] = new_id
        r["id"] = str(new_id)
        priv_test_rows.append(r)
        pub_test_rows.append({c: r[c] for c in feat_cols})

    def dump_csv(fieldnames: list[str], rows: list[dict[str, str]]) -> str:
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=fieldnames, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
        return buf.getvalue()

    public_train_csv = dump_csv(cols, pub_train_rows)
    public_test_csv = dump_csv(feat_cols, pub_test_rows)
    private_test_csv = dump_csv(cols, priv_test_rows)
    if expected_private_md5 and _md5_bytes(private_test_csv.encode("utf-8")) != expected_private_md5:
        raise RuntimeError(
            f"nomad2018 private/test.csv MD5 mismatch: got {_md5_bytes(private_test_csv.encode('utf-8'))}, "
            f"expected {expected_private_md5}"
        )

    sample_buf = io.StringIO()
    sw = csv.writer(sample_buf, lineterminator="\n")
    sw.writerow(["id", "formation_energy_ev_natom", "bandgap_energy_ev"])
    for r in pub_test_rows:
        sw.writerow([r["id"], "0.1779", "1.8892"])
    sample_sub_csv = sample_buf.getvalue()

    # Extract 3D atomic geometry files matching upstream prepare.py re-indexed IDs (public only)
    geom_members_map: dict[str, bytes] = {}
    with zipfile.ZipFile(io.BytesIO(train_xyz_raw), "r") as zxyz:
        for info in zxyz.infolist():
            parts = info.filename.strip("/").split("/")
            if len(parts) != 3 or parts[0] != "train" or not parts[1].isdigit() or parts[2] != "geometry.xyz":
                continue
            old_id = int(parts[1])
            data = zxyz.read(info.filename)
            if old_id in old_train_to_new:
                geom_members_map[f"train/{old_train_to_new[old_id]}/geometry.xyz"] = data
            elif old_id in old_test_to_new:
                geom_members_map[f"test/{old_test_to_new[old_id]}/geometry.xyz"] = data
    geom_members = sorted(geom_members_map.items())
    if len(geom_members) != len(all_rows):
        raise RuntimeError(f"nomad2018 expected {len(all_rows)} geometry.xyz files, got {len(geom_members)}")
    extra_targz = _build_deterministic_targz(geom_members)

    # Positive & negative controls
    pos_csv = _train_nomad2018_baseline(pub_train_rows, pub_test_rows)
    nan_rows = [
        {"id": r["id"], "formation_energy_ev_natom": "NaN" if i == 0 else "0.1", "bandgap_energy_ev": "1.5"}
        for i, r in enumerate(pub_test_rows)
    ]
    neg_rows = [
        {"id": r["id"], "formation_energy_ev_natom": "-0.5" if i == 0 else "0.1", "bandgap_energy_ev": "1.5"}
        for i, r in enumerate(pub_test_rows)
    ]
    trunc_csv = "\n".join(sample_sub_csv.splitlines()[:6]) + "\n"
    controls = [
        {"name": "trained_rbf_kernel_baseline", "answer": pos_csv, "expected": True},
        {"name": "sample_submission_baseline", "answer": sample_sub_csv, "expected": False},
        {"name": "malformed_nan_predictions", "answer": dump_csv(["id", "formation_energy_ev_natom", "bandgap_energy_ev"], nan_rows), "expected": False},
        {"name": "malformed_truncated_rows", "answer": trunc_csv, "expected": False},
        {"name": "malformed_negative_rmsle", "answer": dump_csv(["id", "formation_energy_ev_natom", "bandgap_energy_ev"], neg_rows), "expected": False},
        {"name": "corrupt_non_csv", "answer": "not a csv \x00 binary garbage", "expected": False},
    ]

    return {
        "public_train_csv": public_train_csv,
        "public_test_csv": public_test_csv,
        "sample_submission_csv": sample_sub_csv,
        "private_test_csv": private_test_csv,
        "extra_targz": extra_targz,
        "n_train": len(pub_train_rows),
        "n_test": len(pub_test_rows),
        "controls": controls,
    }


def _prepare_spooky(zip_path: Path, expected_private_md5: str) -> dict[str, Any]:
    with zipfile.ZipFile(zip_path, "r") as zf:
        with zipfile.ZipFile(io.BytesIO(zf.read("train.zip")), "r") as inner_csv:
            raw_train_csv = inner_csv.read("train.csv").decode("utf-8")

    all_rows = list(csv.DictReader(io.StringIO(raw_train_csv)))
    tr_idx, te_idx = sklearn_train_test_indices(len(all_rows), test_size=0.1, random_state=0)
    classes = ["EAP", "HPL", "MWS"]

    pub_train_rows = [dict(all_rows[i]) for i in tr_idx]
    pub_test_rows = [{"id": all_rows[i]["id"], "text": all_rows[i]["text"]} for i in te_idx]

    def dump_csv(fieldnames: list[str], rows: list[dict[str, Any]]) -> str:
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=fieldnames, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
        return buf.getvalue()

    public_train_csv = dump_csv(["id", "text", "author"], pub_train_rows)
    public_test_csv = dump_csv(["id", "text"], pub_test_rows)

    priv_buf = io.StringIO()
    pw = csv.writer(priv_buf, lineterminator="\n")
    pw.writerow(["id", *classes])
    for i in te_idx:
        auth = all_rows[i]["author"]
        pw.writerow([all_rows[i]["id"], *(1 if auth == c else 0 for c in classes)])
    private_test_csv = priv_buf.getvalue()
    if expected_private_md5 and _md5_bytes(private_test_csv.encode("utf-8")) != expected_private_md5:
        raise RuntimeError(
            f"spooky-author private/test.csv MD5 mismatch: got {_md5_bytes(private_test_csv.encode('utf-8'))}, "
            f"expected {expected_private_md5}"
        )

    sample_buf = io.StringIO()
    sw = csv.writer(sample_buf, lineterminator="\n")
    sw.writerow(["id", *classes])
    for r in pub_test_rows:
        sw.writerow([r["id"], "0.403493538995863", "0.287808366106543", "0.308698094897594"])
    sample_sub_csv = sample_buf.getvalue()

    extra_targz = _build_deterministic_targz([
        ("README.txt", b"No auxiliary binary files for spooky-author-identification; use train.csv and test.csv.\n"),
    ])

    pos_csv = _train_spooky_baseline(pub_train_rows, pub_test_rows)
    nan_rows = [
        {"id": r["id"], "EAP": "NaN" if i == 0 else "0.4", "HPL": "0.3", "MWS": "0.3"}
        for i, r in enumerate(pub_test_rows)
    ]
    bad_sum_rows = [
        {"id": r["id"], "EAP": "0.9" if i == 0 else "0.4", "HPL": "0.9", "MWS": "0.7"}
        for i, r in enumerate(pub_test_rows)
    ]
    trunc_csv = "\n".join(sample_sub_csv.splitlines()[:6]) + "\n"
    controls = [
        {"name": "trained_word_char_nb_baseline", "answer": pos_csv, "expected": True},
        {"name": "sample_submission_baseline", "answer": sample_sub_csv, "expected": False},
        {"name": "malformed_nan_predictions", "answer": dump_csv(["id", *classes], nan_rows), "expected": False},
        {"name": "malformed_truncated_rows", "answer": trunc_csv, "expected": False},
        {"name": "malformed_prob_sum_invalid", "answer": dump_csv(["id", *classes], bad_sum_rows), "expected": False},
        {"name": "corrupt_non_csv", "answer": "not a csv \x00 binary garbage", "expected": False},
    ]

    return {
        "public_train_csv": public_train_csv,
        "public_test_csv": public_test_csv,
        "sample_submission_csv": sample_sub_csv,
        "private_test_csv": private_test_csv,
        "extra_targz": extra_targz,
        "n_train": len(pub_train_rows),
        "n_test": len(pub_test_rows),
        "controls": controls,
    }


def _relative_file_source(path: Path, repo_root: Path) -> str:
    resolved = path.resolve()
    root_resolved = repo_root.resolve()
    if resolved.is_relative_to(root_resolved):
        return "file:" + resolved.relative_to(root_resolved).as_posix()
    return "file:" + resolved.as_posix()


def materialize(
    raw_dir: Path,
    out_dir: Path,
    *,
    benchmark_id: str = "mle-bench-upstream",
    env: dict[str, str],
    proxy: str | None = None,
    limit: int | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    repo_root = (repo_root or Path(__file__).resolve().parents[2]).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_dir.mkdir(parents=True, exist_ok=True)

    user, key = _kaggle_credentials(env)
    kaggle_tok = base64.b64encode(f"{user}:{key}".encode("utf-8")).decode("ascii")
    kaggle_headers = {"Authorization": f"Basic {kaggle_tok}"}

    search_dirs: list[Path] = [
        raw_dir,
        repo_root / "data" / "benchmarks" / benchmark_id / "raw",
    ]
    data_override = env.get("DYNBENCH_DATA_DIR")
    if data_override:
        search_dirs.append(Path(data_override).expanduser() / benchmark_id / "raw")

    selected = list(COMPETITIONS[:limit] if limit is not None else COMPETITIONS)
    rows: list[dict[str, Any]] = []
    competitions_meta: dict[str, Any] = {}

    for spec in selected:
        slug = spec["slug"]
        zip_path = _download_pinned(
            f"https://www.kaggle.com/api/v1/competitions/data/download-all/{slug}",
            raw_dir / f"{slug}.zip",
            spec["kaggle_zip_sha256"],
            expected_md5=spec["kaggle_zip_md5"],
            headers=kaggle_headers,
            proxy=proxy,
            search_dirs=tuple(search_dirs),
        )
        desc_url = f"{RAW_GH_BASE}/{slug}/description.md"
        desc_path = _download_pinned(
            desc_url,
            raw_dir / f"{slug}.description.md",
            spec["description_sha256"],
            proxy=proxy,
            search_dirs=tuple(search_dirs),
        )
        lb_url = f"{MEDIA_GH_BASE}/{slug}/leaderboard.csv"
        lb_path = _download_pinned(
            lb_url,
            raw_dir / f"{slug}.leaderboard.csv",
            spec["leaderboard_sha256"],
            proxy=proxy,
            search_dirs=tuple(search_dirs),
        )

        desc_text = desc_path.read_text(encoding="utf-8")
        lb_info = _compute_leaderboard_thresholds(lb_path.read_text(encoding="utf-8"))

        if slug == "nomad2018-predict-transparent-conductors":
            prepared = _prepare_nomad2018(zip_path, spec["private_test_md5"])
        elif slug == "spooky-author-identification":
            prepared = _prepare_spooky(zip_path, spec["private_test_md5"])
        else:
            raise ValueError(f"unsupported competition slug: {slug!r}")

        # Persist public competition files under gitignored <repo_root>/data/benchmarks/<id>/public/<slug>/
        # so file: asset paths stay identical across temp staging dirs and CI gate temp state_dirs.
        pub_dir = repo_root / "data" / "benchmarks" / benchmark_id / "public" / slug
        pub_dir.mkdir(parents=True, exist_ok=True)
        pub_files: dict[str, tuple[Path, bytes]] = {
            "train_csv": (pub_dir / "train.csv", prepared["public_train_csv"].encode("utf-8")),
            "test_csv": (pub_dir / "test.csv", prepared["public_test_csv"].encode("utf-8")),
            "sample_submission_csv": (pub_dir / "sample_submission.csv", prepared["sample_submission_csv"].encode("utf-8")),
            "extra_tar_gz": (pub_dir / "extra.tar.gz", prepared["extra_targz"]),
        }
        payload_assets: dict[str, dict[str, str]] = {
            "description_md": {
                "source": desc_url,
                "sha256": spec["description_sha256"],
                "format": "text",
            },
        }
        for asset_name, (fpath, content_bytes) in pub_files.items():
            fpath.write_bytes(content_bytes)
            payload_assets[asset_name] = {
                "source": _relative_file_source(fpath, repo_root),
                "sha256": _sha256_bytes(content_bytes),
            }

        target_cols = list(spec["target_columns"])
        task_id = f"mle-bench:{slug}"
        rows.append({
            "task_id": task_id,
            "payload": {
                "competition": slug,
                "competition_name": spec["name"],
                "domain": spec["domain"],
                "metric_name": spec["metric_name"],
                "id_column": spec["id_column"],
                "target_columns": ", ".join(target_cols),
                "n_train": prepared["n_train"],
                "n_test": prepared["n_test"],
                "median_threshold": lb_info["median_threshold"],
                "bronze_threshold": lb_info["bronze_threshold"],
                "extra_note": spec["extra_note"],
                "description": desc_text,
                "_assets": payload_assets,
            },
            "reference": {
                "competition_id": slug,
                "metric_name": spec["metric_name"],
                "id_column": spec["id_column"],
                "target_columns": target_cols,
                "pass_criterion": spec["pass_criterion"],
                "private_test_csv": prepared["private_test_csv"],
                **lb_info,
                "controls": prepared["controls"],
            },
        })
        competitions_meta[slug] = {
            "n_train": prepared["n_train"],
            "n_test": prepared["n_test"],
            "median_threshold": lb_info["median_threshold"],
            "bronze_threshold": lb_info["bronze_threshold"],
        }

    target = out_dir / "tasks.jsonl"
    fd, tmp_name = tempfile.mkstemp(prefix=".tasks.jsonl.", suffix=".tmp", dir=str(out_dir))
    tmp = Path(tmp_name)
    h = hashlib.sha256()
    try:
        with os.fdopen(fd, "wb") as fh:
            for row in rows:
                line = (json.dumps(row, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
                h.update(line)
                fh.write(line)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)

    return {
        "rows": len(rows),
        "competitions": competitions_meta,
        "tasks_path": str(target),
        "tasks_sha256": h.hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fetch and materialize mle-bench-upstream (official Kaggle + openai/mle-bench splits)"
    )
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="mle-bench-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    env = {**os.environ}
    proxy = args.proxy or env.get("DYNBENCH_DATA_PROXY") or env.get("HTTPS_PROXY") or env.get("https_proxy")
    summary = materialize(
        args.raw_dir,
        args.out,
        benchmark_id=args.benchmark_id,
        env=env,
        proxy=proxy,
        limit=args.limit,
    )
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
