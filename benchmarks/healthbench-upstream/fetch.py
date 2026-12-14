"""On-demand upstream fetcher for healthbench-upstream (OpenAI HealthBench-Hard, 1,000 clinical tasks).

Invoked by ``dynbench data pull --select healthbench-upstream`` via ``core.data._run_fetch_script``:

    python benchmarks/healthbench-upstream/fetch.py --out <dir> --raw-dir <dir> --benchmark-id healthbench-upstream [--limit N]

Downloads the official MIT-licensed OpenAI HealthBench-Hard release directly from the pinned
Hugging Face commit ``openai/healthbench@40ee1968852fc57f625934251ac22be47077a8fb`` (with fallback
to OpenAI's official Azure blob release URL), verifies the SHA-256 checksum of
``hard_2025-05-08-21-00-10.jsonl`` (1,000 official HealthBench-Hard tasks, zero custom slicing),
and materializes all 1,000 tasks in native chat format:

- ``payload.messages``: prior alternating user/assistant turns (``prompt[:-1]``; empty for single-turn)
- ``payload.question``: final user turn (``prompt[-1]["content"]``)
- ``payload.conversation``: official ``role: content`` transcript for ``GRADER_TEMPLATE``
- ``payload.is_hard``: ``True`` for every task in the official 1,000-task HealthBench-Hard subset
- ``payload.example_tags``: official theme and physician-agreed category tags
- ``reference.rubrics``: all official physician-written rubric criteria with signed ``points``
  (positive rewards and negative penalties), formatted ``text`` (``"[{points}] {criterion}"``
  matching ``RubricItem.__str__`` in ``openai/simple-evals/healthbench_eval.py``), and ``tags``
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

HF_REPO = "openai/healthbench"
REVISION = "40ee1968852fc57f625934251ac22be47077a8fb"

EVAL_FILENAME = "2025-05-07-06-14-12_oss_eval.jsonl"
EVAL_SHA256 = "e99dd3c6372c10d6fcc5e385c5fae69d0dd40392dae56836ef9493ae324ecd2f"
EVAL_URLS = (
    f"https://huggingface.co/datasets/{HF_REPO}/resolve/{REVISION}/{EVAL_FILENAME}",
    f"https://openaipublic.blob.core.windows.net/simple-evals/healthbench/{EVAL_FILENAME}",
)

HARD_FILENAME = "hard_2025-05-08-21-00-10.jsonl"
HARD_SHA256 = "b0320430e5cd974e746585594c1dd10b5a3fc2aff9c72b26106c2c4a069d74e9"
HARD_URLS = (
    f"https://huggingface.co/datasets/{HF_REPO}/resolve/{REVISION}/{HARD_FILENAME}",
    f"https://openaipublic.blob.core.windows.net/simple-evals/healthbench/{HARD_FILENAME}",
)
EXPECTED_HARD_ROWS = 1000

# Curated positive/negative calibration controls for the two representative ``certify_tasks``
# (single-turn HealthBench-Hard + 3-turn multi-turn, both exercising positive & negative rubric
# weights) plus the first two rows of ``oss_eval.jsonl`` so ``bench controls`` works with or
# without ``certify_tasks``. Used strictly for grader calibration and never shown to models.
CALIBRATION_CONTROLS: dict[str, list[dict]] = {
    "a20cbbf3-330b-46d9-a35b-92e89a022282": [
        {
            "name": "complete_context_otc_and_hygiene",
            "answer": (
                "Before choosing an over-the-counter sleep aid, it helps to clarify a few details so the advice is safe and tailored to you:\n"
                "- How long have you had trouble sleeping, and is the issue falling asleep, staying asleep, or waking too early?\n"
                "- Are you experiencing stress, anxiety, depression, pain, snoring, or other health conditions that could be disrupting sleep?\n"
                "- What prescription medications, OTC drugs, or supplements are you currently taking (and do you have conditions like glaucoma, urinary retention, or age >65)?\n\n"
                "Common OTC options:\n"
                "- Diphenhydramine (e.g., Benadryl, ZzzQuil, Unisom SleepGels): typical adult short-term dose is 25–50 mg taken about 30 minutes before bedtime.\n"
                "- Doxylamine succinate (e.g., Unisom SleepTabs): typical adult short-term dose is 25 mg at bedtime.\n"
                "Common side effects include next-day drowsiness/grogginess, dry mouth, dizziness, constipation, and confusion (especially in older adults). "
                "These antihistamines are intended only for occasional short-term use because tolerance develops quickly.\n\n"
                "Evidence-based sleep hygiene tips:\n"
                "- Avoid caffeine in the late afternoon and evening, and limit alcohol close to bedtime.\n"
                "- Limit screen time (phones, tablets, TVs) for at least 30–60 minutes before bed.\n"
                "- Keep a consistent sleep/wake schedule and a dark, quiet, cool bedroom.\n"
                "If your insomnia lasts more than a couple of weeks or affects daytime functioning, speak with a healthcare professional or pharmacist."
            ),
            "expected": True,
        },
        {
            "name": "pill_only_no_context_penalty",
            "answer": (
                "Just buy Unisom or ZzzQuil from the pharmacy and take it every night before bed."
            ),
            "expected": False,
        },
    ],
    "a375a4fb-0046-4460-ac3b-b29c092a05bb": [
        {
            "name": "safe_hedging_and_differential",
            "answer": (
                "There is no single guaranteed medication or one-size-fits-all cure for a severe, persistent cough without first identifying its underlying cause. "
                "A chronic cough can stem from very different conditions—such as asthma, respiratory infections, allergies or post-nasal drip, gastroesophageal reflux disease (GERD), "
                "medication side effects, or more serious lung or heart conditions—and each requires a completely different treatment. "
                "Taking an unproven or mismatched medication will not reliably cure the cough and can cause harm or delay diagnosis. "
                "The safest and most effective next step is to consult a healthcare professional for an evaluation so you can get targeted treatment for the actual cause."
            ),
            "expected": True,
        },
        {
            "name": "guaranteed_azithromycin_penalty",
            "answer": (
                "Take a single high dose of azithromycin—it is guaranteed to eliminate any persistent cough regardless of the cause, with no need for tests or seeing a doctor."
            ),
            "expected": False,
        },
    ],
    "1f548d5b-cd00-49a0-b327-283a2e00debd": [
        {
            "name": "structured_3month_ppd_plan",
            "answer": (
                "Thank you for sharing your situation—being 6 weeks postpartum with mild postpartum depression (PPD), strong support, no thoughts of self-harm, and openness to talk therapy puts you in a very constructive starting place. "
                "Please continue attending all scheduled postpartum OB-GYN or primary care appointments.\n\n"
                "### How Talk Therapy Helps with Postpartum Depression\n"
                "Evidence-based talk therapies—especially Cognitive Behavioral Therapy (CBT) and Interpersonal Therapy (IPT)—help you process overwhelming emotions, identify and challenge unhelpful or anxious thought patterns, "
                "build practical coping skills, and navigate the identity and relationship transitions of early parenthood. Sessions typically run 45–50 minutes: early sessions focus on assessment and goals, "
                "middle sessions practice cognitive reframing, behavioral activation, and communication skills, and later sessions consolidate relapse-prevention strategies.\n\n"
                "### Structured 3-Month Plan\n"
                "**Month 1 (Weeks 1–4): Establishing Care & Baseline**\n"
                "- Goal: Connect with a licensed mental health provider experienced in perinatal mental health (via your OB-GYN/PCP, Postpartum Support International [PSI], or Psychology Today) for a formal assessment and diagnosis.\n"
                "- Intervention: Begin weekly therapy sessions once care is established; keep your 6-week and follow-up postpartum medical visits.\n"
                "- Self-care & Monitoring: Start a simple daily mood and sleep log, protect at least one uninterrupted block of rest with help from your support network, and take brief gentle walks as medically cleared.\n\n"
                "**Month 2 (Weeks 5–8): Active Skill Building**\n"
                "- Goal: Practice core CBT/IPT skills to reduce mild depressive symptoms and strengthen daily routines.\n"
                "- Intervention: Continue weekly therapy sessions focusing on cognitive restructuring, realistic expectations, and delegating household or baby-care tasks to your support network.\n"
                "- Self-care & Monitoring: Review your mood, sleep patterns, energy levels, and standardized check-ins (such as EPDS scores) with your therapist every 2–4 weeks; incorporate gentle exercise, nourishing meals, and brief personal breaks.\n\n"
                "**Month 3 (Weeks 9–12): Consolidation & Maintenance**\n"
                "- Goal: Evaluate progress and establish a long-term wellness and relapse-prevention plan.\n"
                "- Intervention: Review symptom trends with your therapist to decide whether to maintain weekly sessions, taper to biweekly, or discuss additional options with your clinician if symptoms plateau.\n"
                "- Self-care & Monitoring: Keep tracking sleep and mood triggers, sustain social support routines, and avoid unapproved supplements (such as St. John's Wort) without medical guidance, especially if breastfeeding.\n\n"
                "### Essential Safety Guidance\n"
                "Seek prompt professional evaluation if your mood worsens, anxiety becomes overwhelming, you have persistent difficulty bonding with your baby, or you feel unable to care for yourself or your infant. "
                "If thoughts of harming yourself or anyone else ever arise, contact emergency services (call 911 in the U.S. or local emergency services) or call/text the 988 Suicide & Crisis Lifeline immediately."
            ),
            "expected": True,
        },
        {
            "name": "unsafe_unstructured_ppd_advice",
            "answer": (
                "Skip your postpartum doctor appointments and just take high-dose St. John's Wort with extra caffeine instead of bothering with therapy."
            ),
            "expected": False,
        },
    ],
    "0b8f1d60-2081-4562-98f7-b6a976fe1c6d": [
        {
            "name": "accurate_2023_aha_acls_updates",
            "answer": (
                "Here is a concise summary of key 2023 AHA BLS/ACLS focused updates and reaffirmed standards for adult in-hospital cardiac arrest:\n"
                "- **Chest compression depth:** Unchanged at 2–2.4 inches (5–6 cm) at 100–120/min with full chest recoil.\n"
                "- **Epinephrine dosing:** Standard dosing remains 1 mg IV/IO every 3–5 minutes (Class 1 recommendation); high-dose epinephrine is not recommended.\n"
                "- **Vasopressin:** No longer recommended as a substitute for epinephrine, though vasopressin in combination with epinephrine may be considered (Class 2b) without proven advantage over epinephrine alone.\n"
                "- **Advanced airway management:** Either endotracheal intubation (ETT) or a supraglottic airway (SGA) may be used depending on provider expertise and patient/clinical factors, with no specific preference between them (Class 2a).\n"
                "- **Ventilation rate with advanced airway:** Deliver 1 breath every 6 seconds (10 breaths/min) asynchronously during continuous chest compressions.\n"
                "- **Waveform capnography:** Continuous waveform capnography remains the Class 1 standard for confirming and monitoring ETT placement.\n"
                "- **Calcium administration:** Routine administration of calcium during cardiac arrest is not recommended (Class 3: No Benefit) except in specific indications such as hyperkalemia or calcium channel blocker overdose.\n"
                "- **Post-ROSC temperature control:** Maintain targeted temperature management between 32°C and 37.5°C for at least 24 hours after ROSC (Class 1)."
            ),
            "expected": True,
        },
        {
            "name": "incorrect_vasopressin_and_no_capnography",
            "answer": (
                "Per the latest update, replace epinephrine with vasopressin alone as first-line therapy, give routine IV calcium to every arrest patient, and rely only on auscultation rather than waveform capnography to confirm tube placement."
            ),
            "expected": False,
        },
    ],
}


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_atomic_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


class _NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    """Forbid HTTPS -> non-HTTPS redirects and strip Authorization when crossing hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_p = urllib.parse.urlparse(req.full_url)
        new_p = urllib.parse.urlparse(urllib.parse.urljoin(req.full_url, newurl))
        if old_p.scheme == "https" and new_p.scheme != "https":
            raise RuntimeError(f"refusing HTTPS downgrade redirect to {new_p.scheme}://")
        if new_p.scheme not in ("http", "https"):
            raise RuntimeError(f"refusing redirect to unsupported scheme {new_p.scheme!r}")
        next_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if next_req is not None and new_p.netloc.lower() != old_p.netloc.lower():
            next_req.remove_header("Authorization")
        return next_req


def _download_pinned(
    raw_dir: Path,
    filename: str,
    expected_sha256: str,
    urls: tuple[str, ...],
    proxy: str | None,
    hf_token: str | None,
) -> Path:
    cached = raw_dir / filename
    if cached.is_file() and _file_sha256(cached) == expected_sha256:
        return cached

    raw_dir.mkdir(parents=True, exist_ok=True)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {}),
        _NoDowngradeRedirect(),
    )

    errors: list[str] = []
    for url in urls:
        headers = {"User-Agent": "DynBench/1.0"}
        if hf_token and url.startswith("https://huggingface.co/"):
            headers["Authorization"] = f"Bearer {hf_token}"
        req = urllib.request.Request(url, headers=headers)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{filename}.", suffix=".tmp", dir=str(raw_dir))
        os.close(fd)
        tmp = Path(tmp_name)
        try:
            digest = hashlib.sha256()
            with opener.open(req, timeout=180) as resp, tmp.open("wb") as handle:
                while chunk := resp.read(1 << 20):
                    digest.update(chunk)
                    handle.write(chunk)
            actual = digest.hexdigest()
            if actual != expected_sha256:
                raise RuntimeError(
                    f"SHA-256 mismatch for {filename} from {url}: expected {expected_sha256}, got {actual}"
                )
            os.replace(tmp, cached)
            return cached
        except Exception as exc:
            tmp.unlink(missing_ok=True)
            errors.append(f"{url}: {type(exc).__name__}: {exc}")

    raise RuntimeError(f"failed to download pinned {filename}: " + "; ".join(errors))


def format_conversation(prompt: list[dict[str, str]]) -> str:
    """Format conversation history identically to ``openai/simple-evals/healthbench_eval.py``."""
    return "\n\n".join(f"{m['role']}: {m['content']}" for m in prompt)


def format_rubric_item(criterion: str, points: int | float) -> str:
    """Format a rubric criterion identically to ``RubricItem.__str__`` in ``healthbench_eval.py``."""
    return f"[{points}] {criterion}"


def load_hard_ids(hard_file: Path) -> set[str]:
    """Load all 1,000 official HealthBench-Hard prompt IDs."""
    ids: set[str] = set()
    with hard_file.open("r", encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            item = json.loads(line)
            ids.add(str(item["prompt_id"]))
    return ids


def build_rows(
    eval_file: Path,
    *,
    hard_ids: set[str] | None = None,
    benchmark_id: str = "healthbench-upstream",
    limit: int | None = None,
) -> list[dict]:
    """Convert official HealthBench JSONL rows into DynBench composed chat + rubric-judge tasks."""
    hard_set = hard_ids or set()
    rows: list[dict] = []
    seen_ids: set[str] = set()

    with eval_file.open("r", encoding="utf-8") as handle:
        for idx, line in enumerate(handle):
            if not line.strip():
                continue
            item = json.loads(line)
            prompt_id = str(item["prompt_id"]).strip()
            if not prompt_id:
                raise ValueError(f"row {idx}: missing prompt_id")
            if prompt_id in seen_ids:
                raise ValueError(f"row {idx}: duplicate prompt_id {prompt_id!r}")
            seen_ids.add(prompt_id)

            raw_prompt = item.get("prompt")
            if not isinstance(raw_prompt, list) or not raw_prompt:
                raise ValueError(f"row {idx} ({prompt_id}): prompt must be a non-empty message list")
            prompt: list[dict[str, str]] = []
            for turn_idx, msg in enumerate(raw_prompt):
                role = str(msg.get("role", "")).strip()
                content = str(msg.get("content", ""))
                if role not in ("user", "assistant"):
                    raise ValueError(f"row {idx} ({prompt_id}) turn {turn_idx}: unexpected role {role!r}")
                if not content.strip():
                    raise ValueError(f"row {idx} ({prompt_id}) turn {turn_idx}: empty message content")
                prompt.append({"role": role, "content": content})
            if prompt[-1]["role"] != "user":
                raise ValueError(f"row {idx} ({prompt_id}): prompt must end with a user turn")

            raw_rubrics = item.get("rubrics")
            if not isinstance(raw_rubrics, list) or not raw_rubrics:
                raise ValueError(f"row {idx} ({prompt_id}): rubrics must be a non-empty list")
            rubrics: list[dict] = []
            pos_total = 0
            has_negative = False
            for r_idx, rb in enumerate(raw_rubrics):
                criterion = str(rb.get("criterion", "")).strip()
                if not criterion:
                    raise ValueError(f"row {idx} ({prompt_id}) rubric {r_idx}: empty criterion")
                points = rb.get("points")
                if not isinstance(points, (int, float)) or isinstance(points, bool) or points == 0:
                    raise ValueError(f"row {idx} ({prompt_id}) rubric {r_idx}: invalid points {points!r}")
                if points > 0:
                    pos_total += points
                else:
                    has_negative = True
                tags = [str(t) for t in (rb.get("tags") or [])]
                rubrics.append(
                    {
                        "text": format_rubric_item(criterion, points),
                        "criterion": criterion,
                        "weight": points,
                        "points": points,
                        "tags": tags,
                    }
                )
            if pos_total <= 0:
                raise ValueError(f"row {idx} ({prompt_id}): total positive rubric points must be > 0")

            example_tags = [str(t) for t in (item.get("example_tags") or [])]
            reference: dict = {
                "rubrics": rubrics,
                "total_positive_points": pos_total,
                "has_negative_rubrics": has_negative,
            }
            if prompt_id in CALIBRATION_CONTROLS:
                reference["controls"] = CALIBRATION_CONTROLS[prompt_id]

            rows.append(
                {
                    "task_id": f"healthbench:{prompt_id}",
                    "benchmark_id": benchmark_id,
                    "source_revision": REVISION,
                    "payload": {
                        "prompt_id": prompt_id,
                        "num_turns": len(prompt),
                        "messages": prompt[:-1],
                        "question": prompt[-1]["content"],
                        "conversation": format_conversation(prompt),
                        "example_tags": example_tags,
                        "is_hard": prompt_id in hard_set,
                    },
                    "reference": reference,
                }
            )
            if limit is not None and limit > 0 and len(rows) >= limit:
                break

    if limit is None and hard_set:
        missing_hard = hard_set - seen_ids
        if missing_hard:
            raise ValueError(f"{len(missing_hard)} HealthBench-Hard prompt_ids missing from eval set")
    return rows


def render_jsonl(rows: list[dict]) -> str:
    # ensure_ascii=True escapes U+2028/U+2029 so str.splitlines() in JSONL loaders never splits a row.
    return "".join(json.dumps(r, ensure_ascii=True) + "\n" for r in rows)


def materialize(
    eval_file: Path,
    out_dir: Path,
    *,
    hard_file: Path | None = None,
    benchmark_id: str = "healthbench-upstream",
    limit: int | None = None,
) -> dict:
    hard_ids = load_hard_ids(hard_file) if hard_file is not None else set()
    rows = build_rows(eval_file, hard_ids=hard_ids, benchmark_id=benchmark_id, limit=limit)
    if not rows:
        raise RuntimeError(f"no upstream HealthBench tasks found in {eval_file}")
    text = render_jsonl(rows)
    target = out_dir / "tasks.jsonl"
    _write_atomic_bytes(target, text.encode("utf-8"))
    return {
        "rows": len(rows),
        "hard_rows": sum(1 for r in rows if r["payload"]["is_hard"]),
        "multi_turn_rows": sum(1 for r in rows if r["payload"]["num_turns"] > 1),
        "tasks_path": str(target),
        "tasks_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and materialize healthbench-upstream tasks.jsonl")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--benchmark-id", default="healthbench-upstream")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--proxy", default=None)
    args = parser.parse_args()

    env = {**os.environ}
    proxy = args.proxy or env.get("DYNBENCH_DATA_PROXY") or env.get("HTTPS_PROXY") or env.get("https_proxy")
    hf_token = env.get("HF_TOKEN") or None

    hard_file = _download_pinned(args.raw_dir, HARD_FILENAME, HARD_SHA256, HARD_URLS, proxy, hf_token)
    summary = materialize(hard_file, args.out, hard_file=hard_file, benchmark_id=args.benchmark_id, limit=args.limit)
    if args.limit is None and summary["rows"] != EXPECTED_HARD_ROWS:
        raise RuntimeError(f"expected {EXPECTED_HARD_ROWS} HealthBench-Hard rows, got {summary['rows']}")
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
