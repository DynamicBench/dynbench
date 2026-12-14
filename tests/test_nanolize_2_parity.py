"""Behavior-frozen parity and regression tests for Nanolize-2 (console & SWE-rebench parsers slimming)."""
from __future__ import annotations

from pathlib import Path

from dynbench.benchmarks.kinds import _swe_rebench_parsers as parsers
from dynbench.service import console as console_mod

REPO_ROOT = Path(__file__).resolve().parents[1]
CONSOLE_PATH = REPO_ROOT / "src/dynbench/service/console.py"
PARSERS_PATH = REPO_ROOT / "src/dynbench/benchmarks/kinds/_swe_rebench_parsers.py"

REQUIRED_CONSOLE_EXPORTS = (
    "ALLOWED_MEDIA_EXTS",
    "AUDIO_EXTS",
    "BASE",
    "BROWSER_BUCKETS",
    "BaseHTTPRequestHandler",
    "Callable",
    "Console",
    "FALLBACK",
    "IMAGE_EXTS",
    "MARKDOWN_LIMIT",
    "MAX_MEDIA_BYTES",
    "Path",
    "RUNNING_WINDOW",
    "SAFE_NAME",
    "SECRET_PATTERNS",
    "STALE_WORKER",
    "SUMMARY_LIMIT",
    "ThreadingHTTPServer",
    "VIDEO_EXTS",
    "WORKER_STATES",
    "_clip",
    "_etag_for",
    "_etag_matches",
    "_extract_question_text",
    "_extract_subtask",
    "_fmt_rule",
    "_index_journal_by_benchmark",
    "_iso",
    "_load_jsonl_rows",
    "_mtime",
    "_parse_time",
    "_pid_alive",
    "_read_json",
    "_redact_obj",
    "board",
    "build_site",
    "describe_event",
    "feeds",
    "journal_stats",
    "ledgers",
    "make_handler",
    "privacy_lib",
    "private_names",
    "redact",
    "scan_log",
    "serve",
    "site_is_stale",
    "tail_lines",
)

REQUIRED_CONSOLE_METHODS = (
    "_activity",
    "_benchmark_detail_bundles",
    "_benchmark_details",
    "_benchmarks",
    "_build_browser_records",
    "_by_file",
    "_cached",
    "_classify_browser_task",
    "_collect_journal_rows_for",
    "_dispatch",
    "_errata_by_task",
    "_extract_media_items",
    "_git",
    "_harvest",
    "_harvested",
    "_loader",
    "_local_journal_files",
    "_local_sota_states",
    "_local_tasks_file",
    "_media_root_for",
    "_media_roots_for",
    "_overview",
    "_read_trace_fallback",
    "_red",
    "_resolve_benchmark_scope",
    "_round",
    "_run",
    "_runs",
    "_static_feed",
    "_wave",
    "_worker",
    "benchmark_detail",
    "benchmark_engineering",
    "benchmark_media",
    "benchmark_protocol",
    "benchmark_task_detail",
    "benchmark_tasks",
    "benchmark_tasks_browser",
    "benchmarks",
    "benchmarks_index",
    "dispatch",
    "leaderboard",
    "ledgers",
    "manifest",
    "matrix",
    "matrix_feed",
    "notes",
    "overview",
    "pipeline",
    "plan",
    "public_sota",
    "repo",
    "report",
    "route",
    "runs",
    "site_overview",
    "sota_fail_index",
    "worker_log",
)

EXPECTED_PARSER_NAMES = frozenset({
    "parse_combined_test_reports",
    "parse_java_mvn",
    "parse_java_mvn_v2",
    "parse_log_ant",
    "parse_log_calypso",
    "parse_log_cargo",
    "parse_log_chart_js",
    "parse_log_cpp",
    "parse_log_cpp_v2",
    "parse_log_cpp_v3",
    "parse_log_cpp_v4",
    "parse_log_csharp",
    "parse_log_cucumber",
    "parse_log_dart",
    "parse_log_dart_v2",
    "parse_log_dart_v3",
    "parse_log_doctest",
    "parse_log_elixir",
    "parse_log_googletest",
    "parse_log_gotest",
    "parse_log_gradle_custom",
    "parse_log_gradlew_v1",
    "parse_log_haskell",
    "parse_log_haskell_v2",
    "parse_log_java_mvn",
    "parse_log_java_mvn_v2",
    "parse_log_jest",
    "parse_log_jest_json",
    "parse_log_jq",
    "parse_log_js",
    "parse_log_js_2",
    "parse_log_js_3",
    "parse_log_js_4",
    "parse_log_julia",
    "parse_log_junit",
    "parse_log_karma",
    "parse_log_kotlin_junit",
    "parse_log_lein",
    "parse_log_lua_nvim",
    "parse_log_marked",
    "parse_log_maven",
    "parse_log_micropython_test",
    "parse_log_minitest",
    "parse_log_npx",
    "parse_log_ocaml",
    "parse_log_ocaml_v2",
    "parse_log_ocaml_v3",
    "parse_log_ocaml_v4",
    "parse_log_ocaml_v5",
    "parse_log_p5js",
    "parse_log_php_v1",
    "parse_log_phpunit",
    "parse_log_pytest",
    "parse_log_pytest_nebo",
    "parse_log_pytest_options",
    "parse_log_pytest_v2",
    "parse_log_r",
    "parse_log_r_junit",
    "parse_log_r_v2",
    "parse_log_react_pdf",
    "parse_log_redis",
    "parse_log_rspec_transformed_json",
    "parse_log_ruby_unit",
    "parse_log_ruby_v1",
    "parse_log_ruby_v2",
    "parse_log_sbt",
    "parse_log_scala",
    "parse_log_scala_v2",
    "parse_log_scala_v3",
    "parse_log_swift",
    "parse_log_tap",
    "parse_log_vitest",
    "parse_logs_kotlin_junit",
    "parse_logs_r_junit",
    "parse_lua_nvim",
    "parse_lue_nvim",
})

# Canonical fixture -> exact expected dict for every parser family in _swe_rebench_parsers.py
PARSER_CASES: dict[str, tuple[str, dict[str, str]]] = {
    "parse_log_pytest": (
        "PASSED tests/test_a.py::test_1\nFAILED tests/test_a.py::test_2 - AssertionError: boom\n"
        "SKIPPED tests/test_a.py::test_3\nERROR tests/test_a.py::test_4\nPASSED\nnoise\n",
        {
            "tests/test_a.py::test_1": "PASSED",
            "tests/test_a.py::test_2": "FAILED",
            "tests/test_a.py::test_3": "SKIPPED",
            "tests/test_a.py::test_4": "ERROR",
        },
    ),
    "parse_log_pytest_options": (
        "PASSED tests/test_a.py::test_f[/tmp/dir/file.txt]\n"
        "FAILED tests/test_a.py::test_g[//keep/path] - err\n"
        "PASSED tests/test_a.py::test_h[/a/*/b]\n"
        "PASSED tests/test_a.py::test_plain\n",
        {
            "tests/test_a.py::test_f[/file.txt]": "PASSED",
            "tests/test_a.py::test_g[//keep/path]": "FAILED",
            "tests/test_a.py::test_h[/a/*/b]": "PASSED",
            "tests/test_a.py::test_plain": "PASSED",
        },
    ),
    "parse_log_matplotlib": (
        "PASSED tests/test_m.py::test_click[MouseButton.LEFT]\n"
        "FAILED tests/test_m.py::test_click[MouseButton.RIGHT] - err\n",
        {
            "tests/test_m.py::test_click[1]": "PASSED",
            "tests/test_m.py::test_click[3]": "FAILED",
        },
    ),
    "parse_log_pytest_v2": (
        "\x1b[32mPASSED\x1b[0m tests/test_a.py::test_1\n"
        "\x1b[31mFAILED\x1b[0m tests/test_a.py::test_2 - err\n"
        "tests/test_b.py::test_old PASSED\n"
        "tests/test_b.py::test_old2 FAILED\n",
        {
            "tests/test_a.py::test_1": "PASSED",
            "tests/test_a.py::test_2": "FAILED",
            "tests/test_b.py::test_old": "PASSED",
            "tests/test_b.py::test_old2": "FAILED",
        },
    ),
    "parse_log_pytest_nebo": (
        "[gw0] [ 50%] PASSED tests/test_a.py::test_1 in 0.12s\n"
        "[gw1] [100%] FAILED tests/test_a.py::test_2\n"
        "tests/test_b.py::test_3 PASSED [100%] in 1.23s\n"
        "SKIPPED tests/test_c.py::test_4 in 0.01s\n",
        {
            "tests/test_a.py::test_1": "PASSED",
            "tests/test_a.py::test_2": "FAILED",
            "tests/test_b.py::test_3": "PASSED",
            "tests/test_c.py::test_4": "SKIPPED",
        },
    ),
    "parse_log_seaborn": (
        "FAILED test_a\ntest_b PASSED [10%]\nPASSED test_c\n",
        {"test_a": "FAILED", "test_b": "PASSED", "test_c": "PASSED"},
    ),
    "parse_log_django": (
        "test_one (app.Tests) ... ok\n"
        "test_skip (app.Tests) ... skipped 'reason'\n"
        "test_fail (app.Tests) ... FAIL\n"
        "FAIL: test_fail2 (app.Tests)\n"
        "test_err (app.Tests) ... ERROR\n"
        "ERROR: test_err2 (app.Tests)\n"
        "test_multi ... running\n  extra\nok\n"
        "--version is equivalent to version\n",
        {
            "test_one (app.Tests)": "PASSED",
            "test_skip (app.Tests)": "SKIPPED",
            "test_fail (app.Tests)": "FAILED",
            "test_fail2": "FAILED",
            "test_err (app.Tests)": "ERROR",
            "test_err2": "ERROR",
            "test_multi": "PASSED",
            "--version is equivalent to version": "PASSED",
        },
    ),
    "parse_log_sympy": (
        "_____ sym/test_x.py:test_bad _____\ntest_a ok\ntest_b F [FAIL]\ntest_c E\ntest_d ok [OK]\n",
        {
            "sym/test_x.py:test_bad": "FAILED",
            "test_a": "PASSED",
            "test_b": "FAILED",
            "test_c": "ERROR",
            "test_d": "PASSED",
        },
    ),
    "parse_test_report": (
        '<?xml version="1.0"?><testsuite><testcase classname="C" name="a"/>'
        '<testcase classname="C" name="b"><failure/></testcase>'
        '<testcase classname="C" name="c"><skipped/></testcase>'
        '<testcase classname="C" name="d"><error/></testcase></testsuite>',
        {"C::a": "PASSED", "C::b": "FAILED", "C::c": "SKIPPED", "C::d": "ERROR"},
    ),
    "parse_combined_test_reports": (
        '<?xml version="1.0"?><testsuites><testsuite><testcase classname="C" name="t1"/>'
        '<testcase classname="C" name="t2"><skipped/></testcase></testsuite></testsuites>'
        '<?xml version="1.0"?><testsuites><testsuite><testcase classname="C" name="t1"><failure/></testcase></testsuite></testsuites>',
        {"C::t1": "FAILED", "C::t2": "SKIPPED"},
    ),
    "parse_log_gotest": (
        "--- PASS: TestA (0.01s)\n--- FAIL: TestB/sub (0.20s)\n--- SKIP: TestC (0.00s)\n",
        {"TestA": "PASSED", "TestB/sub": "FAILED", "TestC": "SKIPPED"},
    ),
    "parse_log_redis": (
        "[ok]: test one (12 ms)\n[err]: test two in tests/unit/foo.tcl (5ms)\n[skip]: test three\n[ignore]: test four\n",
        {"test one": "PASSED", "test two": "FAILED", "test three": "SKIPPED", "test four": "SKIPPED"},
    ),
    "parse_log_jq": (
        "PASS: tests/jq.test\n  FAIL: tests/onig.test\n",
        {"tests/jq.test": "PASSED", "tests/onig.test": "FAILED"},
    ),
    "parse_log_doctest": (
        '<doctest><TestCase name="TC"><SubCase name="SC1"><Expression success="true"/></SubCase>'
        '<SubCase name="SC2"><Expression success="false"/></SubCase></TestCase></doctest>',
        {"TC > SC1": "PASSED", "TC > SC2": "FAILED"},
    ),
    "parse_log_micropython_test": (
        "pass  basics/int.py\nFAIL  basics/str.py\nskip  basics/float.py\n",
        {"basics/int.py": "PASSED", "basics/str.py": "FAILED", "basics/float.py": "SKIPPED"},
    ),
    "parse_log_googletest": (
        "[       OK ] Suite.Test1 (1 ms)\n[  FAILED  ] Suite.Test2 (15 ms)\n",
        {"Suite.Test1": "PASSED", "Suite.Test2": "FAILED"},
    ),
    "parse_log_minitest": (
        "MyTest#test_a. 0.01 s = .\nMyTest#test_b. 0.02 s = F\nMyTest#test_c. 0.03 s = E\n",
        {"MyTest#test_a": "PASSED", "MyTest#test_b": "FAILED", "MyTest#test_c": "FAILED"},
    ),
    "parse_log_cucumber": (
        "Feature scenario one ....\nFeature scenario two ...F\n",
        {"Feature scenario one": "PASSED", "Feature scenario two": "FAILED"},
    ),
    "parse_log_ruby_unit": (
        "  test: works: .\n  fails: F\n  errors: E\n  omitted: O\n",
        {"works": "PASSED", "fails": "FAILED", "errors": "FAILED", "omitted": "SKIPPED"},
    ),
    "parse_log_rspec_transformed_json": (
        "spec/a_spec.rb:1 - passed\nspec/b_spec.rb:2 - failed\n",
        {"spec/a_spec.rb:1": "PASSED", "spec/b_spec.rb:2": "FAILED"},
    ),
    "parse_log_cargo": (
        "test mod::test_a ... ok\ntest mod::test_b ... FAILED\ntest mod::test_c ... ignored\n",
        {"mod::test_a": "PASSED", "mod::test_b": "FAILED"},
    ),
    "parse_log_phpunit": (
        "My Suite (Tests\\MySuite)\n ✔ It works [1.34 ms]\n ✘ It fails [2.5 s]\n ↩ It skips\n",
        {"My Suite > It works": "PASSED", "My Suite > It fails": "FAILED", "My Suite > It skips": "SKIPPED"},
    ),
    "parse_log_maven": (
        "+ mvn test -Dtest=FooTest\n[INFO] BUILD SUCCESS\n+ mvn test -Dtest=BarTest\n[INFO] BUILD FAILURE\n",
        {"FooTest": "PASSED", "BarTest": "FAILED"},
    ),
    "parse_log_ant": (
        "  [junit] [PASS] com.example.A\n  [junit] [FAIL] com.example.B\n  [junit] [ERR] com.example.C\n",
        {"com.example.A": "PASSED", "com.example.B": "FAILED", "com.example.C": "FAILED"},
    ),
    "parse_log_gradle_custom": (
        "com.example.A > t1 PASSED (0.12s)\ncom.example.B FAILED\n> Task :test FAILED\n",
        {"com.example.A > t1": "PASSED", "com.example.B": "FAILED"},
    ),
    "parse_log_calypso": (
        "cmd ./node_modules/.bin/jest foo\n  SuiteA\n    SubB\n      ✓ passes (12ms)\n      ✕ fails\nTest Suites: 1 failed\n",
        {"SuiteA - SubB - passes": "PASSED", "SuiteA - SubB - fails": "FAILED"},
    ),
    "parse_log_chart_js": (
        "\x1b[31mChrome 100.0 (Linux) Chart renders FAILED\x1b[0m\n",
        {"Chart renders ": "FAILED"},
    ),
    "parse_log_marked": (
        "1) should parse bold\n2) should parse italic  \n",
        {"should parse bold": "FAILED", "should parse italic": "FAILED"},
    ),
    "parse_log_p5js": (
        '{\n  "ignore": 1\n}\n<tag>ignore</tag>\n1) Suite\n  SubSuite\n    does thing:\n',
        {"Suite:SubSuite:does thing": "FAILED"},
    ),
    "parse_log_react_pdf": (
        "PASS src/a.test.js (1.23 s)\nFAIL src/b.test.js (45.2ms)\nPASS src/c.test.js\n",
        {"src/a.test.js": "PASSED", "src/b.test.js": "FAILED", "src/c.test.js": "PASSED"},
    ),
    "parse_log_jest": (
        "  ✓ renders ok (12 ms)\n  ✕ crashes (5ms)\n  ○ skipped test\n",
        {"renders ok": "PASSED", "crashes": "FAILED", "skipped test": "SKIPPED"},
    ),
    "parse_log_jest_json": (
        "[PASSED] suite > test 1\n[FAILED] suite > test 2\n",
        {"suite > test 1": "PASSED", "suite > test 2": "FAILED"},
    ),
    "parse_log_vitest": (
        " ✓ src/a.test.ts 12ms\n × src/b.test.ts 5ms\n ↓ src/c.test.ts [skipped]\n",
        {"src/a.test.ts": "PASSED", "src/b.test.ts": "FAILED", "src/c.test.ts": "SKIPPED"},
    ),
    "parse_log_karma": (
        "Starting browser Chrome\n  SuiteA\n    ✔ works\n    ✖ breaks\nSUMMARY:\n  ✔ ignored\n",
        {"SuiteA > works": "PASSED", "SuiteA > breaks": "FAILED"},
    ),
    "parse_log_tap": (
        "ok 1 first test\nnot ok 2 second test\n",
        {"first test": "PASSED", "second test": "FAILED"},
    ),
    "parse_log_elixir": (
        "* test works (1.2ms) [L#10]\n* test basic [L#12]\n* test skips (skipped) [L#14]\n"
        "* test fails [L#16]\n1) test fails (MyModTest)\n",
        {"works": "PASSED", "basic": "PASSED", "skips": "SKIPPED", "fails": "FAILED"},
    ),
    "parse_log_ruby_v1": (
        "UnitTestFoo\n  test_a   PASS (0.01s)\n  test_b   SKIP (0.01s)\n"
        "  test_c   FAIL (0.02s)\n  test_c   PASS (0.01s)\n  test_d   ERROR (0.00s)\n",
        {
            "UnitTestFoo::test_a": "PASSED",
            "UnitTestFoo::test_b": "SKIPPED",
            "UnitTestFoo::test_c": "FAILED",
            "UnitTestFoo::test_d": "ERROR",
        },
    ),
    "parse_log_cpp": (
        "tests/test_u.py::test_a PASSED [10%]\ntests/test_u.py::test_b PASSED [20%]\n"
        "tests/test_u.py::test_c SKIPPED\ntests/test_u.py::test_d ERROR\n"
        "=================================== FAILURES ===================================\n"
        "___________________________ test_b ___________________________\n",
        {"test_a": "PASSED", "test_b": "FAILED", "test_c": "SKIPPED", "test_d": "ERROR"},
    ),
    "parse_log_cpp_v2": (
        "Test alpha passed\nTest alpha failed\nTest beta passed\nTest gamma skipped\n",
        {"alpha": "FAILED", "beta": "PASSED", "gamma": "SKIPPED"},
    ),
    "parse_log_cpp_v3": (
        "AES-128 ran 17370 tests in 34.33 msec all ok\n"
        "ChaCha ran 2048 tests in 12.1 msec 3 tests failed\n"
        "[1/3] File: load... OK\n[2/3] File: save... FAILED\n[3/3] File: opt... SKIPPED\n",
        {
            "AES-128 ran 17370 tests all ok": "PASSED",
            "ChaCha ran 2048 tests 3 tests failed": "FAILED",
            "File: load": "PASSED",
            "File: save": "FAILED",
            "File: opt": "SKIPPED",
        },
    ),
    "parse_log_cpp_v4": (
        "  1/4 Test #1: alpha ...... Passed\n  2/4 Test #2: beta ....... Failed\n"
        "  3/4 Test #3: gamma ...... Timeout\n  4/4 Test #4: delta ...... Skipped\n",
        {"alpha": "PASSED", "beta": "FAILED", "gamma": "FAILED", "delta": "SKIPPED"},
    ),
    "parse_lue_nvim": (
        "\x1b[32mSuccess || test one\x1b[0m\nFail || test one\nSkip || test two\nSuccess || test two\nSuccess: 1\n",
        {"test one": "FAILED", "test two": "SKIPPED"},
    ),
    "parse_java_mvn": (
        "[INFO] Running com.foo.BarTest\n"
        "[ERROR] com.foo.BarTest.testBoom:42 NullPointerException\n"
        "[ERROR] com.foo.BarTest.testAssert:50 AssertionError\n"
        "Tests run: 3, Failures: 1, Errors: 1, Skipped: 0 -- in com.foo.BarTest\n"
        "[INFO] Running com.foo.OkTest\nTests run: 2, Failures: 0, Errors: 0, Skipped: 0\n",
        {
            "com.foo.BarTest.testBoom": "ERROR",
            "com.foo.BarTest.testAssert": "FAILED",
            "com.foo.BarTest": "FAILED",
            "com.foo.OkTest": "PASSED",
        },
    ),
    "parse_java_mvn_v2": (
        "[INFO] Mod A ...... SUCCESS [ 1.2 s]\n[INFO] Mod B ...... FAILURE [ 2.0 s]\n"
        "[INFO] Mod C ...... SKIPPED\nTests run: 5, Failures: 1, Errors: 0, Skipped: 0\n",
        {"Mod A": "PASSED", "Mod B": "FAILED", "Mod C": "SKIPPED", "__suite__": "FAILED"},
    ),
    "parse_log_php_v1": (
        "___\nTests: 3\nDuration: 1s\n  ✓ works  0.03s\n  ⨯ fails  0.05s\n  - skips  0.01s\n  FAIL Tests\\BadTest\n",
        {"works": "PASSED", "fails": "FAILED", "skips": "SKIPPED", "Tests\\BadTest": "FAILED"},
    ),
    "parse_log_ruby_v2": (
        "FooTest#test_a = 0.01 s = .\nFooTest#test_b = 0.02 s = F\n"
        "FooTest#test_c = 0.03 s = E\nFooTest#test_d = 0.04 s = S\n",
        {"FooTest#test_a": "PASSED", "FooTest#test_b": "FAILED", "FooTest#test_c": "FAILED", "FooTest#test_d": "SKIPPED"},
    ),
    "parse_log_haskell": (
        "\x1b[32m  Foo.bar: OK (0.01s)\x1b[0m\n  Foo.bad: FAIL\n  ✓ hspec pass (0.01s)\n"
        "  ✗ hspec fail\n### Failure in: hunit1\n### Error in: hunit2\n",
        {
            "Foo.bar": "PASSED",
            "Foo.bad": "FAILED",
            "hspec pass": "PASSED",
            "hspec fail": "FAILED",
            "hunit1": "FAILED",
            "hunit2": "ERROR",
        },
    ),
    "parse_log_haskell_v2": (
        "Test suite spec: RUNNING...\nModule.Sub\n  group\n    passes\n    fails FAILED [1]\n    skips PENDING\n"
        "Failures:\n  1) Module.Sub, group, fails\nRandomized with seed 1\n",
        {
            "Module.Sub.group.passes": "PASSED",
            "Module.Sub.group.fails": "FAILED",
            "Module.Sub.group.skips": "SKIPPED",
        },
    ),
    "parse_log_js": (
        "  ✔ passes (12ms)\n  - skipped (3ms)\n  [W] 1) warns fail (4ms)\n  2) hdr fail (5ms):\n",
        {"passes": "PASSED", "skipped": "SKIPPED", "warns fail": "FAILED", "hdr fail": "FAILED"},
    ),
    "parse_log_js_2": (
        "  ✔ passes (12ms)\n  1) passes (15ms)\n  - skipped (1ms)\n",
        {"passes": "FAILED", "skipped": "SKIPPED"},
    ),
    "parse_log_js_3": (
        "ok 1 - suite {\n  ok 1 - child a (5ms)\n  not ok 2 - child b\n  ok 3 - child c # SKIP\n}\nok 2 - top\n",
        {
            "suite": "PASSED",
            "suite :: child a": "PASSED",
            "suite :: child b": "FAILED",
            "suite :: child c": "PASSED",
            "top": "PASSED",
        },
    ),
    "parse_log_js_4": (
        "✔ [tag]: passes (12ms)\n✘ : fails (5ms)\n○ skips (1ms)\nother test (skipped) 2ms\n",
        {"passes": "PASSED", "fails": "FAILED", "skips": "SKIPPED", "other test": "SKIPPED"},
    ),
    "parse_log_gradlew_v1": (
        '<?xml version="1.0"?>\n<testsuite>\n<testcase name="t1" classname="C"/>\n'
        '<testcase name="t2" classname="C"><skipped/></testcase>\n'
        '<testcase name="t3" classname="C"><failure/></testcase>\n'
        '<testcase name="t4" classname="C"><error/></testcase>\n</testsuite>\n',
        {"t1 (C)": "PASSED", "t2 (C)": "SKIPPED", "t3 (C)": "FAILED", "t4 (C)": "ERROR"},
    ),
    "parse_log_julia": (
        "Test Summary: | Pass Fail Error Total Time\n"
        "  Good        |    5                5 0.1s\n"
        "  BadFail     |    4    1           5 0.2s\n"
        "  BadErr      |    4    0     1     5 0.3s\n",
        {"Good": "PASSED", "BadFail": "ERROR", "BadErr": "ERROR"},
    ),
    "parse_log_npx": (
        "  ✔ works (12ms)\n  1) fails (MySuite)\n",
        {"works": "PASSED", "fails": "FAILED"},
    ),
    "parse_log_r": (
        "✔ | 10 | ctx_ok [0.1s]\n✖ | 1 2 | ctx_bad [0.2s]\n── Failed tests ──\n"
        "Failure ('t.R:1:1'): fail case [0.1s]\nError ('t.R:2:1'): err case\n[ FAIL 1 ]\n",
        {"ctx_ok": "PASSED", "ctx_bad": "FAILED", "fail case": "FAILED", "err case": "ERROR"},
    ),
    "parse_log_r_v2": (
        "* checking alpha ... OK\n* checking beta ... WARNING\n* checking gamma ... ERROR\n"
        "* checking multi ...\n  NOTE\n",
        {"alpha": "PASSED", "beta": "FAILED", "gamma": "ERROR", "multi": "PASSED"},
    ),
    "parse_log_lein": (
        "lein test foo.bar\nlein test :only baz.qux/test-1\nFAIL in (test-1)\nlein test err.ns\nERROR in (test-2)\n",
        {"foo.bar": "PASSED", "baz.qux": "FAILED", "err.ns": "ERROR"},
    ),
    "parse_log_dart": (
        '{"type":"testStart","test":{"id":1,"name":"t1"}}\n'
        '{"type":"testStart","test":{"id":2,"name":"t2"}}\n'
        '{"type":"testStart","test":{"id":3,"name":"t3"}}\n'
        '{"type":"testStart","test":{"id":4,"name":"t4"}}\n'
        '{"type":"testDone","testID":1,"result":"success"}\n'
        '{"type":"testDone","testID":2,"result":"failure"}\n'
        '{"type":"testDone","testID":3,"result":"error"}\n'
        '{"type":"testDone","testID":4,"skipped":true}\n',
        {"t1": "PASSED", "t2": "FAILED", "t3": "ERROR", "t4": "SKIPPED"},
    ),
    "parse_log_dart_v2": (
        "[pkg]: 00:01 +0: /a/b_test.dart: test1\n[pkg]: 00:01 +1: /a/b_test.dart: test1\n"
        "[pkg]: 00:02 +1: /a/b_test.dart: test2\n",
        {"/a/b_test.dart: test1": "PASSED", "/a/b_test.dart: test2": "ERROR"},
    ),
    "parse_log_dart_v3": (
        "00:01 +1: /a/t.dart: ok test\n00:02 +1 -1: /a/t.dart: bad test [E]\n"
        "00:04 +1 -3: loading /a/bad.dart [E]\n",
        {"/a/t.dart: ok test": "PASSED", "/a/t.dart: bad test": "FAILED", "/a/bad.dart": "ERROR"},
    ),
    "parse_log_scala": (
        "[info] - should pass (10 ms)\n[info] - should fail *** FAILED *** (20 ms)\n"
        "[info] - should cancel !!! CANCELED !!! (5 ms)\n[info] - should ignore !!! IGNORED !!!\n",
        {"should pass": "PASSED", "should fail": "FAILED", "should cancel": "SKIPPED", "should ignore": "SKIPPED"},
    ),
    "parse_log_scala_v2": (
        "[32m  + [0m[32mgreen test[0m [90m12ms[0m\n[31m  x [0m[31mred test[0m [90m5ms[0m\n",
        {"green test": "PASSED", "red test": "FAILED"},
    ),
    "parse_log_scala_v3": (
        "[info] MySuite:\n[info] - works (12 ms)\n[info] - breaks *** FAILED ***\n[info] - skips *** IGNORED ***\n",
        {"MySuite:: works": "PASSED", "MySuite:: breaks": "FAILED", "MySuite:: skips": "SKIPPED"},
    ),
    "parse_log_ocaml": (
        "[OK] suite 0 case_a\n[FAIL] suite 0 case_a\n[ERROR] suite 1 case_b\n[SKIP] suite 2 case_c\n",
        {"suite 0 case_a": "FAILED", "suite 1 case_b": "ERROR", "suite 2 case_c": "SKIPPED"},
    ),
    "parse_log_ocaml_v2": (
        "Running[1]: (cd _build && exec ./test_a.exe)\nOutput[1]:\nOK\n"
        "Running[2]: (./dir/test_b.exe)\nOutput[2]:\nFAIL something\n",
        {"test_a.exe": "PASSED", "test_b.exe": "FAILED"},
    ),
    "parse_log_ocaml_v3": (
        "[OK] case   one\n[FAIL] case one\n[SKIP] case two\n[CRASH] case three\n",
        {"case one": "FAILED", "case two": "SKIPPED", "case three": "FAILED"},
    ),
    "parse_log_ocaml_v4": (
        "\x1b[32mPASSED\x1b[0m  test_a  0.1s\nFAILED  test_a  0.2s\nSKIPPED test_b\n",
        {"test_a": "FAILED", "test_b": "SKIPPED"},
    ),
    "parse_log_sbt": (
        '<testcase classname="A" name="t1"/><testcase name="t2" classname="A"><failure/></testcase>'
        '<testcase name="t3"><error/></testcase><testcase name="t4"><skipped/></testcase>',
        {"A t1": "PASSED", "A t2": "FAILED", "t3": "ERROR", "t4": "SKIPPED"},
    ),
    "parse_logs_r_junit": (
        '<?xml version="1.0"?><testsuites><testsuite><testcase classname="C" name="a"/>'
        '<testcase classname="C" name="b"><failure/></testcase>'
        '<testcase classname="C" name="c"><error/></testcase>'
        '<testcase classname="C" name="d"><skipped/></testcase></testsuite></testsuites>',
        {"C::a": "PASSED", "C::b": "FAILED", "C::c": "ERROR", "C::d": "SKIPPED"},
    ),
    "parse_logs_kotlin_junit": (
        "Running com.ex.A\nTests run: 3, Failures: 0, Errors: 0, Skipped: 0\n"
        "Running com.ex.B\nTests run: 3, Failures: 1, Errors: 0, Skipped: 0\n"
        "Running com.ex.C\nTests run: 2, Failures: 0, Errors: 0, Skipped: 1\n",
        {"com.ex.A": "PASSED", "com.ex.B": "FAILED", "com.ex.C": "SKIPPED"},
    ),
    "parse_log_swift": (
        "Test Case 'MyTests.testA' passed (0.001 seconds)\nTest Case 'MyTests.testB' failed (0.123 seconds)\n",
        {"MyTests.testA": "PASSED", "MyTests.testB": "FAILED"},
    ),
    "parse_log_csharp": (
        "  Passed My.TestA [12 ms]\n  Failed My.TestB [5 ms]\n  Skipped My.TestC\n"
        "[xUnit.net 00:00:01.00]     My.TestA [FAIL]\n",
        {"My.TestA": "FAILED", "My.TestB": "FAILED", "My.TestC": "SKIPPED"},
    ),
}


def test_console_facade_exports_and_size() -> None:
    """console.py stays a concise (<250 LOC) facade re-exporting 100% of public/tested symbols."""
    for name in REQUIRED_CONSOLE_EXPORTS:
        assert hasattr(console_mod, name), f"Missing facade export: console.{name}"
    for name in REQUIRED_CONSOLE_METHODS:
        assert hasattr(console_mod.Console, name), f"Missing Console method: Console.{name}"
    assert len(CONSOLE_PATH.read_text(encoding="utf-8").splitlines()) < 250


def test_swe_rebench_parser_registry_and_repo_map_parity() -> None:
    """Every registered parser name and repo mapping remains intact and slimmed."""
    assert set(parsers.NAME_TO_PARSER) == EXPECTED_PARSER_NAMES
    assert len(parsers.NAME_TO_PARSER) == 76
    assert parsers.MAP_REPO_TO_PARSER["unknown/repo"] is parsers.parse_log_pytest
    assert parsers.MAP_REPO_TO_PARSER["django/django"] is parsers.parse_log_django
    assert parsers.MAP_REPO_TO_PARSER["sympy/sympy"] is parsers.parse_log_sympy
    assert len(PARSERS_PATH.read_text(encoding="utf-8").splitlines()) < 2000


def test_every_registered_and_standalone_parser_outputs_exact_results() -> None:
    """Every parser in NAME_TO_PARSER plus standalone Python/XML parsers produces exact expected outputs."""
    for name, fn in sorted(parsers.NAME_TO_PARSER.items()):
        case = PARSER_CASES.get(name) or PARSER_CASES.get(fn.__name__)
        assert case is not None, f"Missing fixture for parser {name} (target {fn.__name__})"
        log, expected = case
        assert fn(log) == expected, f"Unexpected output for {name}"
        assert fn("") == {}, f"Empty input should produce empty dict for {name}"

    for standalone in ("parse_log_django", "parse_log_seaborn", "parse_log_sympy", "parse_log_matplotlib", "parse_test_report"):
        fn = getattr(parsers, standalone)
        log, expected = PARSER_CASES[standalone]
        assert fn(log) == expected, f"Unexpected output for {standalone}"
        assert fn("") == {}

    assert parsers.normalize_test_name("test_a [12.3 ms]") == "test_a"
    assert parsers.normalize_test_name("AES ran 10 tests in 34.33 msec all ok") == "AES ran 10 tests all ok"
    assert parsers.normalize_test_name("test_b (1.2s)") == "test_b"
