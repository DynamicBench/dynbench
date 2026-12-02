"""LiveBench reasoning (zebra puzzles, web of lies v2, spatial), graded by the upstream LiveBench scorers.

The scorers are ported from LiveBench (github.com/LiveBench/LiveBench, Apache-2.0) at commit
1d1006a0d10ece52c2e706f8a208a659b5bbb96f:

* ``livebench/process_results/reasoning/zebra_puzzle/utils.py`` (``zebra_puzzle_process_results_old`` for
  questions released before 2024-11-25, ``zebra_puzzle_process_results`` from then on, as
  ``get_zebra_puzzle_evaluator`` picks them);
* ``livebench/process_results/reasoning/web_of_lies_v2/utils.py`` (``web_of_lies_process_results``);
* ``livebench/process_results/reasoning/spatial/utils.py`` (``spatial_process_results``);
* ``livebench/process_results/util.py`` (``last_boxed_only_string``, ``remove_boxed``);
* ``livebench/gen_ground_truth_judgment.py`` (``play_a_match_gt``): ``<think>...</think>`` is removed from the
  answer before scoring, and a scorer exception scores 0.

The logic is unchanged (debug printing removed). Upstream scores are 0 or 1, except the new zebra scorer, which
gives partial credit ``((all correct) + correct / total) / 2``. A DynBench row is ``passed`` only when the upstream
score is 1; the upstream score itself is kept in ``upstream_score``.

The prompt is the upstream question text, verbatim (upstream sends ``turns[0]`` as the only user message).

The dataset card (hf://datasets/livebench/reasoning) declares no license, so, as for SWE-bench, the tasks file
holds question ids and sha256 hashes only. The question and ground truth are read from the pinned parquet
(downloaded once into ``<state>/cache/hf/`` and checked against its sha256; ``bench prepare`` does it ahead of
a run) and every field is checked against its pinned hash before use.
"""
from __future__ import annotations

import dataclasses
import itertools
import json
import re
from typing import Optional
from urllib.parse import quote

from ...core.io import file_digest
from ..base import TaskKind, register, sha
from .vision import _download

UPSTREAM_COMMIT = "1d1006a0d10ece52c2e706f8a208a659b5bbb96f"
EVALUATORS = ("zebra_puzzle_old", "zebra_puzzle", "web_of_lies_v2", "spatial")


# ---- livebench/process_results/util.py

def last_boxed_only_string(string: str) -> Optional[str]:
    idx = string.rfind("\\boxed")

    if "\\boxed " in string:
        return "\\boxed " + string.split("\\boxed ")[-1].split("$")[0]
    if idx < 0:
        idx = string.rfind("\\fbox")
        if idx < 0:
            return None

    i = idx
    right_brace_idx = None
    num_left_braces_open = 0
    while i < len(string):
        if string[i] == "{":
            num_left_braces_open += 1
        if string[i] == "}":
            num_left_braces_open -= 1
            if num_left_braces_open == 0:
                right_brace_idx = i
                break
        i += 1

    if right_brace_idx is None:
        retval = None
    else:
        retval = string[idx: right_brace_idx + 1].replace("$", "").replace("fbox", "boxed")

    return retval


def remove_boxed(s: str) -> str:
    if "\\boxed " in s:
        left = "\\boxed "
        assert s[: len(left)] == left
        return s[len(left):]

    left = "\\boxed{"

    assert s[: len(left)] == left
    assert s[-1] == "}"

    return s[len(left): -1]


# ---- livebench/process_results/reasoning/spatial/utils.py

def spatial_process_results(ground_truth: str, llm_answer: str) -> int:
    if llm_answer == ground_truth:
        return 1

    word_to_number = {
        'zero': '0', 'one': '1', 'two': '2', 'three': '3', 'four': '4', 'five': '5',
        'six': '6', 'seven': '7', 'eight': '8', 'nine': '9', 'ten': '10',
        'eleven': '11', 'twelve': '12', 'thirteen': '13', 'fourteen': '14', 'fifteen': '15',
        'sixteen': '16', 'seventeen': '17', 'eighteen': '18', 'nineteen': '19', 'twenty': '20'
    }

    bold_words = re.findall(r'\*\*([^\*]+)\*\*', llm_answer)
    score = 0

    # allow the answer to be within the last 3 bolded words
    words_to_check = []
    for i in range(3):
        if bold_words and len(bold_words) > i:
            words_to_check.append(bold_words[-i - 1].strip().lower())

    for i, word in enumerate(words_to_check):
        if word == ground_truth.strip().lower():
            score = 1

        # allow the answer to be the number spelled out
        if word in word_to_number and word_to_number[word] == ground_truth.strip().lower():
            score = 1

        # allow certain cases like "two tetrahedra" == "tetrahedra" and "equilateral triangle" == "triangle"
        # while still disallowing cases like "circle square triangle" == "triangle"
        for answer in ["tetrahedra", "tetrahedron", "triangle", "square"]:
            if ground_truth.strip().lower() == answer and answer in word and len(word) < (2 * len(answer) + 5):
                score = 1

    allow_boxed = True
    if score == 0 and allow_boxed:
        llm_answer = llm_answer.replace("\\\\fbox{", "\\\\boxed{")
        last_boxed = last_boxed_only_string(llm_answer)
        if last_boxed:
            parsed_answer = remove_boxed(last_boxed)
            parsed_answer = parsed_answer.replace("\\textbf{", "")
            parsed_answer = parsed_answer.replace("\\mathbf{", "")
            parsed_answer = parsed_answer.replace("\\text{", "")
            parsed_answer = parsed_answer.replace("}", "")
            if parsed_answer == ground_truth:
                score = 1

    return score


# ---- livebench/process_results/reasoning/web_of_lies_v2/utils.py

def web_of_lies_process_results(ground_truth: str, llm_answer: str) -> int:
    score = 0
    parsed_answer = None

    # extract text from <solution></solution> tags
    solution_matches = re.findall(r'<solution>(.*?)</solution>', llm_answer)

    if len(solution_matches) == 0:
        solution_matches = re.findall(r'</solution>(.*?)</solution>', llm_answer)

    if len(solution_matches) > 0:
        parsed_answer = solution_matches[-1]

    # pull out words in bold
    bold_words = re.findall(r'\*\*(.*?)\*\*', llm_answer)

    if parsed_answer is None and bold_words:
        bold_words = [word.lower().strip().replace(',', '').replace('.', '')[0:max(len(word), 3)]
                      for match in bold_words for word in match.split()]
        parsed_answer = []
        i = len(bold_words) - 1
        while i >= 0 and len(parsed_answer) < 3:
            if bold_words[i] in ["yes", "no", "unknown"]:
                parsed_answer = [bold_words[i]] + parsed_answer
            i -= 1
        if len(parsed_answer) > 0:
            parsed_answer = ", ".join(parsed_answer)
        else:
            parsed_answer = None

    allow_latex = True
    # Upstream precedence kept: `A or (B and C)`.
    if parsed_answer is None or parsed_answer.strip() == '' and allow_latex:
        llm_answer = llm_answer.replace("\\\\boxed{\\\\textbf{", "\\\\boxed{")
        llm_answer = llm_answer.replace("\\\\fbox{", "\\\\boxed{")
        llm_answer = llm_answer.replace("\\textbf{", "\\boxed{")

        last_boxed = last_boxed_only_string(llm_answer)
        if last_boxed:
            parsed_answer = remove_boxed(last_boxed)

    allow_plain = True
    if allow_plain and parsed_answer is None:
        combs = itertools.product(['yes', 'no', 'unknown'], repeat=3)
        # find all instances of these combinations in the answer, then treat the last one as the actual answer
        # to compare to the ground truth
        final_comb = None
        final_comb_index = -1
        for comb in combs:
            index = llm_answer.lower().find(', '.join(comb))
            if index != -1 and index > final_comb_index:
                final_comb = comb
                final_comb_index = index
        if final_comb is not None:
            parsed_answer = ', '.join(final_comb)

    # Check if parsed_answer is an exact match of ground_truth
    if parsed_answer and parsed_answer == ground_truth.lower():
        score = 1

    # Check if parsed_answer contains the ground_truth
    if parsed_answer and parsed_answer.count("yes") + parsed_answer.count("no") + parsed_answer.count("unknown") == 3 \
            and ground_truth.lower() in parsed_answer:
        score = 1

    return score


# ---- livebench/process_results/reasoning/zebra_puzzle/utils.py

def zebra_puzzle_process_results_old(ground_truth: str, llm_answer: str) -> int:
    # Mapping of numbers to words for 1 to 9
    number_to_word = {
        '1': 'one', '2': 'two', '3': 'three', '4': 'four',
        '5': 'five', '6': 'six', '7': 'seven', '8': 'eight', '9': 'nine'
    }

    # Pull out words in bold
    bold_words = re.findall(r'\*\*\*(\w+)\*\*\*', llm_answer)

    score = 0

    # Remove any trailing punctuation from the last bold word if exists
    if bold_words:
        if (bold_words[-1].lower() == ground_truth.lower() or
                (bold_words[-1] in number_to_word and number_to_word[bold_words[-1]].lower() == ground_truth.lower())
                or bold_words[-1].lower() + ' movies' == ground_truth.lower()):
            score = 1
    else:
        # Split the text into words and remove punctuation.
        words = re.findall(r'\b\w+\b', llm_answer)
        last_word = words[-1] if words else ''
        # Check if the last bold word is a number and matches the word representation of the ground_truth
        if (last_word.lower() == ground_truth.lower() or
                (last_word in number_to_word and number_to_word[last_word].lower() == ground_truth.lower())
                or last_word.lower() + ' movies' == ground_truth.lower()):
            score = 1

    return score


def zebra_puzzle_process_results(ground_truth: str, llm_answer: str) -> float:
    # Mapping of numbers to words for 1 to 9 (upstream only uses it for a debug warning)
    ground_truth = ground_truth.split(',')

    # extract text from <solution></solution> tags
    solution_matches = re.findall(r'<solution>(.*?)</solution>', llm_answer)

    if len(solution_matches) == 0:
        solution_matches = re.findall(r'</solution>(.*?)</solution>', llm_answer)

    allow_boxed = True
    if len(solution_matches) == 0 and allow_boxed:
        llm_answer = llm_answer.replace("\\\\fbox{", "\\\\boxed{")
        last_boxed = last_boxed_only_string(llm_answer)
        if last_boxed:
            boxed_removed = remove_boxed(last_boxed)
            boxed_removed = boxed_removed.replace("\\text{", "").replace("}", "").replace('\\', '')
            solution_matches.append(boxed_removed)

    if len(solution_matches) == 0:
        last_line = llm_answer.strip().split('\n')[-1]
        if last_line.count(',') == len(ground_truth) - 1:
            solution_matches.append(last_line)

    if len(solution_matches) == 0:
        return 0

    if len(solution_matches) > 1:
        all_solution_text = []
        for match in solution_matches:
            all_solution_text += match.split(',')
        # get last len(ground_truth) elements
        solution_text = all_solution_text[-len(ground_truth):]
    else:
        solution_text = solution_matches[-1].split(',')

    num_correct = 0
    total = len(ground_truth)
    for i in range(total):
        gt_word = ground_truth[i].strip().lower().replace('-', ' ')
        if i >= len(solution_text):
            continue
        llm_word = solution_text[i].strip().lower().replace('-', ' ').replace('position', '')
        if i < len(solution_text) and (gt_word == llm_word or gt_word in llm_word):
            num_correct += 1
    return ((num_correct == total) + num_correct / total) / 2


SCORERS = {"zebra_puzzle_old": zebra_puzzle_process_results_old, "zebra_puzzle": zebra_puzzle_process_results,
           "web_of_lies_v2": web_of_lies_process_results, "spatial": spatial_process_results}


def evaluator_for(task: str, release_date: str) -> str:
    """Upstream dispatch (gen_ground_truth_judgment.play_a_match_gt, get_zebra_puzzle_evaluator)."""
    if task == "zebra_puzzle":
        return "zebra_puzzle_old" if release_date < "2024-11-25" else "zebra_puzzle"
    if task in ("web_of_lies_v2", "spatial"):
        return task
    raise ValueError(f"livebench reasoning task {task!r} is not covered by this kind")


def score_answer(evaluator: str, ground_truth: str, llm_answer: str) -> tuple[float, str | None]:
    """(upstream score, scorer error). Like upstream, `<think>` blocks are dropped and an exception scores 0."""
    llm_answer = re.sub(r"<think>.*?</think>", "", llm_answer, flags=re.DOTALL)
    try:
        return SCORERS[evaluator](ground_truth, llm_answer), None
    except Exception as error:  # noqa: BLE001 - upstream records eval_error and scores 0
        return 0, type(error).__name__


def control_answers(evaluator: str, gold: str) -> list[tuple[str, str, bool]]:
    """(control, answer text, expected pass): the answer format each prompt asks for, gold and wrong variants."""
    rows = [("no_answer", "I am not sure.", False)]
    if evaluator == "zebra_puzzle":
        fields = [f.strip() for f in gold.split(",")]
        rows += [("gold_answer", f"<solution>{', '.join(fields)}</solution>", True),
                 ("wrong_answer", f"<solution>{', '.join('qqq' for _ in fields)}</solution>", False),
                 # Partial credit upstream (score 0 < s < 1) is not a pass here.
                 ("one_field_wrong", f"<solution>{', '.join(fields[:-1] + ['qqq'])}</solution>", False)]
    elif evaluator == "zebra_puzzle_old":
        wrong = str(int(gold) % 9 + 1) if gold.isdigit() else "qqq"
        # The prompt asks for a single word; upstream accepts "***thriller***" for the gold "thriller movies".
        word = gold[: -len(" movies")] if gold.endswith(" movies") else gold
        rows += [("gold_answer", f"***{word}***", True), ("wrong_answer", f"***{wrong}***", False)]
    elif evaluator == "web_of_lies_v2":
        flipped = ", ".join({"yes": "no", "no": "yes"}.get(w.strip(), "yes") for w in gold.split(","))
        rows += [("gold_answer", f"**{gold}**", True), ("wrong_answer", f"**{flipped}**", False)]
    else:  # spatial
        wrong = str(int(gold) + 1) if gold.isdigit() else "qqq"
        rows += [("gold_answer", f"**{gold}**", True), ("wrong_answer", f"**{wrong}**", False)]
    return rows


@register
class LiveBenchReasoning(TaskKind):
    name = "livebench-reasoning"
    grader_id = f"rule/livebench-reasoning/{UPSTREAM_COMMIT[:12]}"
    environment = "none"
    prompt_template = "{question}"

    # ---- catalog / preparation
    def check_entry(self, root, entry) -> None:
        if not entry.get("tasks") or not entry.get("source"):
            raise ValueError(f"{entry['benchmark_id']}: tasks and source required for livebench-reasoning")
        source = self._source(root, entry)
        for key in ("dataset", "revision", "file", "sha256"):
            if not source.get(key):
                raise ValueError(f"{entry['benchmark_id']}: source.json needs {key}")

    @staticmethod
    def _source(root, entry) -> dict:
        return json.loads((root / entry["source"]).read_text(encoding="utf-8"))

    def requirements(self, root, entry) -> dict:
        source = self._source(root, entry)
        return {"environment": self.environment, "dataset": f"{source['dataset']}@{source['revision']}",
                "materialized": "the pinned parquet is downloaded into <state>/cache/hf (bench prepare)"}

    def _parquet(self, ctx, entry):
        source = self._source(ctx.root, entry)
        path = ctx.state_dir / "cache" / "hf" / f"{source['sha256']}.parquet"
        if not path.exists():
            _download(f"{source['dataset']}/resolve/{source['revision']}/{quote(source['file'])}", path, source["sha256"])
        elif file_digest(path) != source["sha256"]:
            raise ValueError(f"{path} does not match the pinned sha256")
        return path

    def _rows(self, ctx, entry) -> dict:
        def load():
            import pyarrow.parquet as pq
            table = pq.read_table(self._parquet(ctx, entry), columns=["question_id", "turns", "ground_truth"])
            return {r["question_id"]: {"question": r["turns"][0], "ground_truth": r["ground_truth"]}
                    for r in table.to_pylist()}
        return ctx.cached("livebench-reasoning:" + entry["benchmark_id"], load)

    def materialized(self, ctx, entry, record):
        """The record with the upstream question in the payload and the ground truth in the reference."""
        if "question" in record.task.payload:
            return record
        data = self._rows(ctx, entry).get(record.task.payload["question_id"])
        if data is None:
            raise ValueError(f"{record.task.task_id}: not in the pinned upstream file")
        hashes = record.reference["sha256"]
        bad = sorted(k for k in ("question", "ground_truth") if sha(data[k]) != hashes[k])
        if bad:
            raise ValueError(f"{record.task.task_id}: upstream fields do not match their pinned sha256: {bad}")
        task = dataclasses.replace(record.task, payload={**record.task.payload, "question": data["question"]})
        return dataclasses.replace(record, task=task, reference={**record.reference, "ground_truth": data["ground_truth"]})

    def prepare(self, ctx, entry, records) -> dict:
        done = [self.materialized(ctx, entry, r) for r in records]
        return {"benchmark_id": entry["benchmark_id"], "prepared": True, "materialized": len(done),
                "parquet": str(self._parquet(ctx, entry))}

    # ---- model input
    def question(self, payload: dict) -> str:
        # The question is not in the repository; materialized() adds it from the pinned parquet.
        return payload.get("question", "")

    def leaks(self, record, prompt: str) -> bool:
        if "reference" in record.task.payload or "ground_truth" in record.task.payload:
            return True
        reference = record.reference or {}
        gold = reference.get("ground_truth")
        # Only composite answers (one per question of a zebra puzzle, three yes/no) can leak: a single-answer gold
        # (old zebra, spatial) is by design one of the values the puzzle lists ("thriller movies", "square pyramid").
        # Short answers ("yes, no, yes") also occur in the format example of the upstream prompt.
        return (reference.get("evaluator") in ("zebra_puzzle", "web_of_lies_v2") and isinstance(gold, str)
                and len(gold) > 12 and gold in prompt)

    # ---- execution
    def run_task(self, ctx, entry, record, model) -> dict:
        return super().run_task(ctx, entry, self.materialized(ctx, entry, record), model)

    def grade(self, ctx, entry, record, text, *, model=None) -> dict:
        evaluator = record.reference["evaluator"]
        score, error = score_answer(evaluator, record.reference["ground_truth"], text)
        return {"livebench_evaluator": evaluator, "upstream_score": score, "scorer_error": error,
                "passed": score == 1}

    def controls(self, ctx, entry, records) -> list[dict]:
        rows = []
        for record in records:
            full = self.materialized(ctx, entry, record)
            evaluator, gold = full.reference["evaluator"], full.reference["ground_truth"]
            if self.leaks(full, full.task.payload["question"]):
                rows.append({"control": "gold_not_in_question", "task_id": record.task.task_id,
                             "expected_pass": False, "observed_pass": True, "ok": False})
            for control, text, expected in control_answers(evaluator, gold):
                observed = self.grade(ctx, entry, full, text)["passed"]
                rows.append({"control": control, "task_id": record.task.task_id, "expected_pass": expected,
                             "observed_pass": observed, "ok": observed is expected})
        return rows
