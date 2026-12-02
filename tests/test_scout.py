import json
import tempfile
import unittest
from pathlib import Path

from dynbench.discovery.scout import guess_kind, scout, tracked_locations

ROOT = Path(__file__).parents[1]


def fake_fetch(url):
    if "huggingface" in url:
        return [{"id": "TIGER-Lab/MMLU-Pro", "tags": ["license:mit"]},
                {"id": "lab/NewMathBench", "tags": ["license:apache-2.0", "task_categories:question-answering", "math"],
                 "downloads": 10, "likes": 2, "lastModified": "2026-11-01T00:00:00.000Z"},
                {"id": "lab/gated", "gated": "auto"}]
    if "github" in url:
        if "leaderboard" in url:
            raise OSError("rate limited")
        return {"items": [{"full_name": "laude-institute/terminal-bench", "topics": []},
                          {"full_name": "org/agent-arena", "html_url": "https://github.com/org/agent-arena",
                           "description": "A terminal agent benchmark", "topics": ["benchmark"], "stargazers_count": 50,
                           "license": {"spdx_id": "MIT"}, "pushed_at": "2026-11-02T00:00:00Z"}]}
    raise AssertionError(url)


class ScoutTests(unittest.TestCase):
    def test_new_candidates_only_with_hints_and_errors_reported(self):
        report = scout(sources_path=ROOT / "configs" / "sources.json", fetch=fake_fetch, queries=("benchmark", "leaderboard"))
        ids = {c["id"]: c for c in report["candidates"]}
        self.assertEqual(set(ids), {"lab/NewMathBench", "org/agent-arena"})
        self.assertGreaterEqual(min(c["relevance"] for c in report["candidates"]), 2)
        self.assertEqual(ids["lab/NewMathBench"]["license"], "apache-2.0")
        self.assertEqual(ids["lab/NewMathBench"]["kind_guess"], "math-expr")
        self.assertEqual(ids["org/agent-arena"]["kind_guess"], "terminal")
        self.assertIn("TIGER-Lab/MMLU-Pro", report["already_tracked"])
        self.assertIn("laude-institute/terminal-bench", report["already_tracked"])
        self.assertEqual([(e["site"], e["query"]) for e in report["errors"]], [("github", "leaderboard")])

    def test_mirrors_of_tracked_and_same_name_candidates_are_folded(self):
        def fetch(url):
            if "huggingface" in url:
                return [{"id": "someone/mmlu_pro", "tags": ["math", "benchmark"]},
                        {"id": "lab/NewMathBench", "tags": ["task_categories:question-answering", "math"], "downloads": 99}]
            return {"items": [{"full_name": "TIGER-AI-Lab/MMLU-Pro", "description": "A benchmark", "topics": ["benchmark"]},
                              {"full_name": "lab/new-math-bench", "html_url": "https://github.com/lab/new-math-bench",
                               "description": "A math benchmark for LLM evaluation", "topics": ["benchmark"]}]}
        report = scout(sources_path=ROOT / "configs" / "sources.json", fetch=fetch, queries=("benchmark",))
        self.assertEqual(sorted(report["likely_mirrors"]), ["TIGER-AI-Lab/MMLU-Pro", "someone/mmlu_pro"])
        # One entry for the dataset and its code repository; the better ranked one carries the other.
        self.assertEqual(len(report["candidates"]), 1)
        kept = report["candidates"][0]
        self.assertEqual({kept["id"], *[d["id"] for d in kept["same_name"]]}, {"lab/NewMathBench", "lab/new-math-bench"})

    def test_tracked_locations_cover_hf_and_github(self):
        known = tracked_locations(ROOT / "configs" / "sources.json")
        self.assertIn("tiger-lab/mmlu-pro", known)
        self.assertIn("xlang-ai/osworld", known)
        self.assertIsNone(guess_kind(["something unrelated"]))

    def test_relevance_drops_libraries_and_result_dumps(self):
        from dynbench.discovery.scout import relevance
        self.assertLess(relevance({"id": "sharkdp/hyperfine", "source": "github", "description": "A command-line benchmarking tool", "tags": []}), 2)
        self.assertLess(relevance({"id": "google/benchmark", "source": "github", "description": "A microbenchmark support library", "tags": []}), 2)
        self.assertLess(relevance({"id": "open-llm-leaderboard/requests", "source": "huggingface", "tags": ["task_categories:x"]}), 2)
        self.assertGreaterEqual(relevance({"id": "org/CodeBench", "source": "github", "description": "A benchmark for LLM agents", "tags": []}), 2)


if __name__ == "__main__":
    unittest.main()
