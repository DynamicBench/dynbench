"""Official SWE-rebench V2 multi-language test log parsers (MIT License).

Ported from ``https://github.com/SWE-rebench/SWE-rebench-V2``
(``lib/agent/log_parsers.py``, ``lib/agent/swe_constants.py``, and
``_normalize_test_name`` from ``scripts/eval.py``) at pinned commit
``5792b7851d20bb30b60bf5841834cacd6ce07582``, deduplicated via shared
table-driven primitives with 100% bit-for-bit output parity.
"""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from enum import Enum
from typing import Any, Callable


class TestStatus(str, Enum):
    PASSED = "PASSED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    ERROR = "ERROR"


_P = TestStatus.PASSED.value
_F = TestStatus.FAILED.value
_S = TestStatus.SKIPPED.value
_E = TestStatus.ERROR.value
_ALL_STATUS_VALUES = tuple(s.value for s in TestStatus)
_STATUS_ALT = "|".join(re.escape(s) for s in _ALL_STATUS_VALUES)

ANSI_ESCAPE_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
ANSI_COLOR_DELIM_RE = re.compile(r"\x1B\[[0-9;]*m")
_ANSI_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")
_BARE_COLOR_RE = re.compile(r"\[(\d+)m")
_CONTROL_CHAR_TRANS = str.maketrans("", "", "".join(chr(c) for c in range(1, 32)))

OCAML_STATUS_PREFIX_RE = re.compile(
    r"^(" + "|".join(re.escape(name) for name in TestStatus.__members__) + r")\s+(.*)$"
)
OCAML_STATUS_PRECEDENCE = {_P: 0, _S: 1, _F: 2, _E: 3}

_JS_DURATION_SUFFIX_RE = re.compile(
    r"\s*(?:\(\s*)?\d+(?:\.\d+)?\s*(?:ms|s)\s*(?:\))?\s*$",
    re.IGNORECASE,
)


def ansi_escape(text: str) -> str:
    """Remove ANSI escape sequences from text."""
    return ANSI_ESCAPE_RE.sub("", text)


def _strip_js_duration_suffix(name: str) -> str:
    """Remove trailing timing information such as ``(53ms)`` from a test name."""
    return _JS_DURATION_SUFFIX_RE.sub("", name).strip()


def _set_test_status(results: dict[str, str], name: str, status: str) -> None:
    """Set test status by converting a status word (e.g. 'PASSED') to TestStatus enum value."""
    results[name] = getattr(TestStatus, status).value


def _update_status_by_precedence(results: dict[str, str], name: str, status: str) -> None:
    """Set test status, overriding only if new status has higher precedence."""
    if not name:
        return
    current = results.get(name)
    if current is None or OCAML_STATUS_PRECEDENCE.get(status, -1) >= OCAML_STATUS_PRECEDENCE.get(current, -1):
        results[name] = status


# --- Shared table-driven parser primitives -------------------------------------------------------------------

def _make_line_parser(
    func_name: str,
    pattern: str,
    status_map: dict[str, str] | None,
    *,
    name_group: int = 1,
    status_group: int = 2,
    fixed_status: str | None = None,
    flags: int = 0,
    splitlines: bool = False,
    strip_line: bool = True,
    search: bool = False,
    status_upper: bool = False,
    name_xform: Callable[[str, str], str] | None = None,
) -> Callable[[str], dict[str, str]]:
    """Build a precompiled single-regex line parser."""
    rx = re.compile(pattern, flags)
    matcher = rx.search if search else rx.match

    def _parser(log: str) -> dict[str, str]:
        results: dict[str, str] = {}
        lines = log.splitlines() if splitlines else log.split("\n")
        for raw in lines:
            line = raw.strip() if strip_line else raw
            if splitlines and not line.strip():
                continue
            m = matcher(line)
            if not m:
                continue
            name = m.group(name_group)
            if fixed_status is not None:
                mapped = fixed_status
                raw_status = ""
            else:
                raw_status = m.group(status_group)
                lookup = raw_status.strip().upper() if status_upper else raw_status
                mapped = status_map.get(lookup) if status_map else None
            if mapped is None:
                continue
            if name_xform is not None:
                name = name_xform(name, raw_status)
            results[name] = mapped
        return results

    _parser.__name__ = func_name
    _parser.__qualname__ = func_name
    return _parser


def _parse_rule_lines(
    log: str,
    rules: tuple[tuple[re.Pattern[str], str, bool], ...],
    *,
    strip_mode: str = "strip",
    preprocess: Callable[[str], str] | None = None,
    skip_line: Callable[[str], bool] | None = None,
    name_xform: Callable[[str], str] | None = None,
    require_nonempty: bool = False,
) -> dict[str, str]:
    """Scan lines against ordered ``(regex, status, overwrite)`` rules."""
    results: dict[str, str] = {}
    for raw in log.splitlines():
        if strip_mode == "strip":
            line = raw.strip()
        elif strip_mode == "rstrip":
            line = raw.rstrip()
        else:
            line = raw
        if not line.strip():
            continue
        if preprocess is not None:
            line = preprocess(line)
            if not line:
                continue
        if skip_line is not None and skip_line(line):
            continue
        for rx, status, overwrite in rules:
            if m := rx.match(line):
                name = m.group(1)
                if name_xform is not None:
                    name = name_xform(name)
                if require_nonempty and not name:
                    break
                if overwrite:
                    results[name] = status
                else:
                    results.setdefault(name, status)
                break
    return results


def _xml_testcase_status(testcase: ET.Element, order: tuple[tuple[str, str], ...]) -> str:
    for tag, status in order:
        if testcase.find(tag) is not None:
            return status
    return _P


# --- Pytest / Python family ----------------------------------------------------------------------------------

_PYTEST_OPTION_RE = re.compile(r"(.*?)\[(.*)\]")
_PYTEST_NEBO_GW_RE = re.compile(r"^\[gw\d+\]\s+\[[^\]]*\]\s+(\w+)\s+(.*)$")
_PYTEST_NEBO_STD_RE = re.compile(
    rf"^([^\s].*?)\s+({_STATUS_ALT})\s+\[[^\]]*\]\s+in\s+\d+(?:\.\d+)?s$"
)
_PYTEST_NEBO_FIRST_RE = re.compile(rf"^({_STATUS_ALT})\s+(.*)$")


def _parse_pytest_prefix(
    log: str,
    *,
    line_xform: Callable[[str], str] | None = None,
    name_xform: Callable[[str], str] | None = None,
) -> dict[str, str]:
    results: dict[str, str] = {}
    for line in log.split("\n"):
        if line_xform is not None:
            line = line_xform(line)
        if line.startswith(_ALL_STATUS_VALUES):
            if line.startswith(_F):
                line = line.replace(" - ", " ")
            parts = line.split()
            if len(parts) <= 1:
                continue
            name = name_xform(parts[1]) if name_xform is not None else parts[1]
            results[name] = parts[0]
    return results


def parse_log_pytest(log: str) -> dict[str, str]:
    """Parser for test logs generated with PyTest framework."""
    return _parse_pytest_prefix(log)


def _normalize_pytest_option_name(raw_name: str) -> str:
    has_option = _PYTEST_OPTION_RE.search(raw_name)
    if not has_option:
        return raw_name
    main, option = has_option.groups()
    if option.startswith("/") and not option.startswith("//") and "*" not in option:
        option = "/" + option.split("/")[-1]
    return f"{main}[{option}]"


def parse_log_pytest_options(log: str) -> dict[str, str]:
    """Parser for test logs generated with PyTest framework with options."""
    return _parse_pytest_prefix(log, name_xform=_normalize_pytest_option_name)


def parse_log_matplotlib(log: str) -> dict[str, str]:
    """Parser for matplotlib PyTest logs."""
    return _parse_pytest_prefix(
        log,
        line_xform=lambda s: s.replace("MouseButton.LEFT", "1").replace("MouseButton.RIGHT", "3"),
    )


def parse_log_pytest_v2(log: str) -> dict[str, str]:
    """Parser for test logs generated with PyTest framework (Later Version)."""
    results: dict[str, str] = {}
    for line in log.split("\n"):
        line = _BARE_COLOR_RE.sub("", line).translate(_CONTROL_CHAR_TRANS)
        if line.startswith(_ALL_STATUS_VALUES):
            if line.startswith(_F):
                line = line.replace(" - ", " ")
            parts = line.split()
            if len(parts) >= 2:
                results[parts[1]] = parts[0]
        elif line.endswith(_ALL_STATUS_VALUES):
            parts = line.split()
            if len(parts) >= 2:
                results[parts[0]] = parts[1]
    return results


def parse_log_pytest_nebo(log: str) -> dict[str, str]:
    """Enhanced parser that handles both gw-prefixed and non-prefixed test lines."""
    results: dict[str, str] = {}
    for raw in log.splitlines():
        line = _BARE_COLOR_RE.sub("", raw).translate(_CONTROL_CHAR_TRANS).strip()
        if m := _PYTEST_NEBO_GW_RE.match(line):
            status_str = m.group(1)
            if status_str in TestStatus.__members__:
                results[m.group(2).split(" in ")[0].strip()] = status_str
                continue
        if m := _PYTEST_NEBO_STD_RE.match(line):
            results[m.group(1).strip()] = m.group(2).strip()
            continue
        if m := _PYTEST_NEBO_FIRST_RE.match(line):
            results[m.group(2).split(" in ")[0].strip()] = m.group(1).strip()
    return results


def parse_log_seaborn(log: str) -> dict[str, str]:
    """Parser for test logs generated with seaborn testing framework."""
    results: dict[str, str] = {}
    for line in log.split("\n"):
        if line.startswith(_F):
            results[line.split()[1]] = _F
        elif f" {_P} " in line:
            parts = line.split()
            if parts[1] == _P:
                results[parts[0]] = _P
        elif line.startswith(_P):
            results[line.split()[1]] = _P
    return results


_DJANGO_MULTILINE_PASS_RES = (
    re.compile(r"^(.*?)\s\.\.\.\sTesting\ against\ Django\ installed\ in\ ((?s:.*?))\ silenced\)\.\nok$", re.MULTILINE),
    re.compile(r"^(.*?)\s\.\.\.\sInternal\ Server\ Error:\ \/(.*)\/\nok$", re.MULTILINE),
    re.compile(r"^(.*?)\s\.\.\.\sSystem check identified no issues \(0 silenced\)\nok$", re.MULTILINE),
)


def parse_log_django(log: str) -> dict[str, str]:
    """Parser for test logs generated with Django tester framework."""
    results: dict[str, str] = {}
    prev_test = None
    for raw in log.split("\n"):
        line = raw.strip()
        if "--version is equivalent to version" in line:
            results["--version is equivalent to version"] = _P
        if " ... " in line:
            prev_test = line.split(" ... ")[0]
        for suffix in (" ... ok", " ... OK", " ...  OK"):
            if line.endswith(suffix):
                if line.strip().startswith("Applying sites.0002_alter_domain_unique...test_no_migrations"):
                    line = line.split("...", 1)[-1].strip()
                results[line.rsplit(suffix, 1)[0]] = _P
                break
        if " ... skipped" in line:
            results[line.split(" ... skipped")[0]] = _S
        if line.endswith(" ... FAIL"):
            results[line.split(" ... FAIL")[0]] = _F
        if line.startswith("FAIL:"):
            results[line.split()[1].strip()] = _F
        if line.endswith(" ... ERROR"):
            results[line.split(" ... ERROR")[0]] = _E
        if line.startswith("ERROR:"):
            results[line.split()[1].strip()] = _E
        if line.lstrip().startswith("ok") and prev_test is not None:
            results[prev_test] = _P
    for rx in _DJANGO_MULTILINE_PASS_RES:
        for m in rx.finditer(log):
            results[m.group(1)] = _P
    return results


_SYMPY_FAIL_RE = re.compile(r"(_*) (.*)\.py:(.*) (_*)")


def parse_log_sympy(log: str) -> dict[str, str]:
    """Parser for test logs generated with Sympy framework."""
    results = {f"{m[1]}.py:{m[2]}": _F for m in _SYMPY_FAIL_RE.findall(log)}
    for raw in log.split("\n"):
        line = raw.strip()
        if not line.startswith("test_"):
            continue
        if line.endswith(("[FAIL]", "[OK]")):
            line = line[: line.rfind("[")].strip()
        for suffix, status in ((" E", _E), (" F", _F), (" ok", _P)):
            if line.endswith(suffix):
                results[line.split()[0]] = status
    return results


# --- Single-regex line parsers (table-driven) ----------------------------------------------------------------

_REDIS_ERR_PATH_RE = re.compile(r"\s+in\s+\S+$")

parse_log_gotest = _make_line_parser("parse_log_gotest", r"^--- (PASS|FAIL|SKIP): (.+) \((.+)\)$", {"PASS": _P, "FAIL": _F, "SKIP": _S}, name_group=2, status_group=1)
parse_log_redis = _make_line_parser("parse_log_redis", r"^\[(ok|err|skip|ignore)\]:\s(.+?)(?:\s\((\d+\s*m?s)\))?$", {"ok": _P, "err": _F, "skip": _S, "ignore": _S}, name_group=2, status_group=1, name_xform=lambda n, s: _REDIS_ERR_PATH_RE.sub("", n) if s == "err" else n)
parse_log_jq = _make_line_parser("parse_log_jq", r"^\s*(PASS|FAIL):\s(.+)$", {"PASS": _P, "FAIL": _F}, name_group=2, status_group=1)
parse_log_micropython_test = _make_line_parser("parse_log_micropython_test", r"^(pass|FAIL|skip)\s+(.+)$", {"pass": _P, "FAIL": _F, "skip": _S}, name_group=2, status_group=1)
parse_log_googletest = _make_line_parser("parse_log_googletest", r"^.*\[\s*(OK|FAILED)\s*\]\s(.*)\s\(.*\)$", {"OK": _P, "FAILED": _F}, name_group=2, status_group=1)
parse_log_minitest = _make_line_parser("parse_log_minitest", r"^(.+)\. .*=.*(\.|F|E).*$", {".": _P, "F": _F, "E": _F})
parse_log_cucumber = _make_line_parser("parse_log_cucumber", r"^(.*) \.+(\.|F)", {".": _P, "F": _F})
parse_log_ruby_unit = _make_line_parser("parse_log_ruby_unit", r"^\s*(?:test: )?(.+):\s+(\.|E\b|F\b|O\b)", {".": _P, "E": _F, "F": _F, "O": _S})
parse_log_rspec_transformed_json = _make_line_parser("parse_log_rspec_transformed_json", r"(.+) - (passed|failed)", {"passed": _P, "failed": _F, "pending": _S})
parse_log_cargo = _make_line_parser("parse_log_cargo", r"^test\s+(\S+)\s+\.\.\.\s+(\w+)$", {"ok": _P, "FAILED": _F})
parse_log_ant = _make_line_parser("parse_log_ant", r"^\s*\[junit\]\s+\[(PASS|FAIL|ERR)\]\s+(.*)$", {"PASS": _P, "FAIL": _F, "ERR": _F}, name_group=2, status_group=1)
parse_log_gradle_custom = _make_line_parser("parse_log_gradle_custom", r"^([^>].+?)\s+(PASSED|FAILED)(?:\s+\(\d+(?:\.\d+)?s\))?$", {"PASSED": _P, "FAILED": _F})
parse_log_marked = _make_line_parser("parse_log_marked", r"^\d+\)\s(.*)", None, fixed_status=_F, strip_line=False, search=True, name_xform=lambda n, _s: n.strip())
parse_log_react_pdf = _make_line_parser("parse_log_react_pdf", r"^(PASS|FAIL)\s(.*?)(?:\s\([\d.]+\s*(?:ms|s)\))?$", {"PASS": _P, "FAIL": _F}, name_group=2, status_group=1, strip_line=False, search=True, name_xform=lambda n, _s: n.rstrip())
parse_log_jest = _make_line_parser("parse_log_jest", r"^\s*(✓|✕|○)\s(.+?)(?:\s\((\d+\s*m?s)\))?$", {"✓": _P, "✕": _F, "○": _S}, name_group=2, status_group=1)
parse_log_jest_json = _make_line_parser("parse_log_jest_json", r"^\[(PASSED|FAILED)\]\s(.+)$", {"PASSED": _P, "FAILED": _F}, name_group=2, status_group=1)
parse_log_vitest = _make_line_parser("parse_log_vitest", r"^\s*(✓|×|↓)\s(.+?)(?:\s(\d+\s*m?s?|\[skipped\]))?$", {"✓": _P, "×": _F, "↓": _S}, name_group=2, status_group=1)  # noqa: RUF001
parse_log_tap = _make_line_parser("parse_log_tap", r"^(ok|not ok) (\d+) (.+)$", {"ok": _P, "not ok": _F}, name_group=3, status_group=1)
parse_log_cpp_v4 = _make_line_parser("parse_log_cpp_v4", r"^\s*\d+/\d+\s+Test\s+#\d+:\s+(.+?)\s+\.+\s+(Passed|Failed|Skipped|Timeout)\b", {"PASSED": _P, "FAILED": _F, "TIMEOUT": _F, "SKIPPED": _S}, flags=re.IGNORECASE, splitlines=True, strip_line=False, status_upper=True, name_xform=lambda n, _s: n.strip())
parse_log_ruby_v2 = _make_line_parser("parse_log_ruby_v2", r"^(.+?#.+?)\s+=\s+[\d.]+\s+s\s+=\s+([.FES])$", {".": _P, "F": _F, "E": _F, "S": _S}, splitlines=True)
parse_log_swift = _make_line_parser("parse_log_swift", r"^Test Case '([^']+)'\s+(passed|failed)\s+\([0-9.]+\s+seconds\)$", {"passed": _P, "failed": _F}, splitlines=True)


# --- Multi-rule ordered line parsers -------------------------------------------------------------------------

_ELIXIR_RULES = (
    (re.compile(r"^\*\s+test\s+(.*?)\s+\(skipped\)\s+\[L#\d+\]$"), _S, True),
    (re.compile(r"^\d+\)\s+test\s+(.*?)\s+\([^)]+\)$"), _F, True),
    (re.compile(r"^\*\s+test\s+(.*?)\s+\([0-9]+(?:\.[0-9]+)?ms\)\s+\[L#\d+\]$"), _P, False),
    (re.compile(r"^\*\s+test\s+(.*?)\s+\[L#\d+\]$"), _P, False),
)
_CPP_V2_RULES = (
    (re.compile(r"^Test\s+(.*?)\s+passed$"), _P, False),
    (re.compile(r"^Test\s+(.*?)\s+failed$"), _F, True),
    (re.compile(r"^Test\s+(.*?)\s+skipped$"), _S, True),
)
_LUA_NVIM_RULES = (
    (re.compile(r"^(?:Fail|Failed)\s*\|\|\s*(.+?)\s*$"), _F, True),
    (re.compile(r"^(?:Skip|Skipped)\s*\|\|\s*(.+?)\s*$", re.IGNORECASE), _S, False),
    (re.compile(r"^Success\s*\|\|\s*(.+?)\s*$"), _P, False),
)
_JS_RULES = (
    (re.compile(r"^\s*-\s+(.*?)$"), _S, True),
    (re.compile(r"^\s*\d+\)\s+(.*?):$"), _F, True),
    (re.compile(r"^\s*\[W\]\s*\d+\)\s+(.*?)$"), _F, True),
    (re.compile(r"^\s*✔\s+(.*?)$"), _P, False),
)
_JS2_RULES = (
    (re.compile(r"^\s*-\s+(.*?)$"), _S, True),
    (re.compile(r"^\s*\d+\)\s+(.*?)$"), _F, True),
    (re.compile(r"^\s*✔\s+(.*?)$"), _P, False),
)
_SCALA_RULES = (
    (re.compile(r"^\[info\]\s+-\s+(.*?)\s+\*\*\*\s+FAILED\s+\*\*\*\s+\([^)]+\)$"), _F, True),
    (re.compile(r"^\[info\]\s+-\s+(.*?)\s+!!!\s+CANCELED\s+!!!\s+\([^)]+\)$"), _S, True),
    (re.compile(r"^\[info\]\s+-\s+(.*?)\s+!!!\s+IGNORED\s+!!!"), _S, True),
    (re.compile(r"^\[info\]\s+-\s+(.*?)\s+\([^)]+\)$"), _P, False),
)
_CSHARP_RULES = (
    (re.compile(r"^\[xUnit\.net\s+[\d:\.]+\]\s+(.+?)\s+\[FAIL\]$"), _F, True),
    (re.compile(r"^\s+Failed\s+(.+?)\s+\[.+?\]$"), _F, True),
    (re.compile(r"^\s+Skipped\s+(.+?)(?:\s+\[.+?\])?$"), _S, True),
    (re.compile(r"^\s+Passed\s+(.+?)\s+\[.+?\]$"), _P, False),
)
_NPX_PASS_RE = re.compile(r"^\s*✔\s+(.+?)(?:\s+\(\d+(?:ms)?\))?$")
_NPX_FAIL_RE = re.compile(r"^\s*\d+\)\s+(.+)$")
_NPX_PAREN_RE = re.compile(r"\s+\([^)]+\)$")


def parse_log_elixir(log: str) -> dict[str, str]:
    """Parse ExUnit output and return {full_test_name: status}."""
    return _parse_rule_lines(log, _ELIXIR_RULES)


def parse_log_cpp_v2(log: str) -> dict[str, str]:
    """Parse C++ test output and return {test_name: status}."""
    return _parse_rule_lines(log, _CPP_V2_RULES)


def parse_lue_nvim(log: str) -> dict[str, str]:
    """Parse Neovim Lua test output."""
    return _parse_rule_lines(
        log,
        _LUA_NVIM_RULES,
        strip_mode="none",
        preprocess=lambda raw: _ANSI_SGR_RE.sub("", raw).rstrip(),
        skip_line=lambda line: ":" in line.split("\t")[0] and "||" not in line,
        name_xform=str.strip,
    )


def parse_log_js(log: str) -> dict[str, str]:
    """Parse Mocha/Jest output and return {full_test_name: status}."""
    return _parse_rule_lines(log, _JS_RULES, name_xform=_strip_js_duration_suffix, require_nonempty=True)


def parse_log_js_2(log: str) -> dict[str, str]:
    """Parse Mocha output and return {full_test_name: status}."""
    return _parse_rule_lines(log, _JS2_RULES, name_xform=_strip_js_duration_suffix, require_nonempty=True)


def parse_log_scala(log: str) -> dict[str, str]:
    """Parse ScalaTest output and return {test_name: status}."""
    return _parse_rule_lines(log, _SCALA_RULES)


def parse_log_csharp(log: str) -> dict[str, str]:
    """Parse xUnit.net output and return {full_test_name: status}."""
    return _parse_rule_lines(log, _CSHARP_RULES, strip_mode="rstrip")


def parse_log_npx(log: str) -> dict[str, str]:
    """Parse NPX test output (Mocha/Jest style) and return {full_test_name: status}."""
    results: dict[str, str] = {}
    for raw in log.splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        if m := _NPX_PASS_RE.match(line):
            results[m.group(1).strip()] = _P
        elif m := _NPX_FAIL_RE.match(line):
            results[_NPX_PAREN_RE.sub("", m.group(1).strip())] = _F
    return results


# --- XML / JUnit / Doctest family ----------------------------------------------------------------------------

def parse_test_report(xml_content: str) -> dict[str, str]:
    """Parse a single XML report and return test status dictionary."""
    try:
        root = ET.fromstring(xml_content)
    except ET.ParseError:
        return {}
    order = (("failure", _F), ("skipped", _S), ("error", _E))
    return {
        f"{tc.get('classname')}::{tc.get('name')}": _xml_testcase_status(tc, order)
        for tc in root.findall(".//testcase")
    }


def parse_combined_test_reports(content: str) -> dict[str, str]:
    """Parse all XML reports in content and return combined test status dictionary."""
    combined: dict[str, str] = {}
    start_marker, end_marker, pos = "<?xml", "</testsuites>", 0
    while pos < len(content):
        xml_start = content.find(start_marker, pos)
        if xml_start == -1:
            break
        xml_end = content.find(end_marker, xml_start)
        if xml_end == -1:
            pos = xml_start + len(start_marker)
            continue
        xml_end += len(end_marker)
        try:
            combined.update(parse_test_report(content[xml_start:xml_end]))
        except ET.ParseError:
            pass
        pos = xml_end
    return combined


def parse_log_doctest(log: str) -> dict[str, str]:
    """Assumes test binary runs with -s -r=xml."""
    results: dict[str, str] = {}
    start_tag, end_tag = "<doctest", "</doctest>"
    start_index = log.find(start_tag)
    end_index = log.find(end_tag, start_index) + len(end_tag) if start_index != -1 else -1
    if start_index != -1 and end_index != -1:
        root = ET.fromstring(log[start_index:end_index])
        for testcase in root.findall(".//TestCase"):
            tc_name = testcase.get("name")
            for subcase in testcase.findall(".//SubCase"):
                name = f"{tc_name} > {subcase.get('name')}"
                passed = all(expr.get("success") == "true" for expr in subcase.findall(".//Expression"))
                results[name] = _P if passed else _F
    return results


_JUNIT_OPEN_TAG_RE = re.compile(r"<testcase\b([^>]*)>", re.DOTALL)
_JUNIT_ATTR_RE = re.compile(r'(\w+)="([^"]*)"')


def _parse_junit_testcases_from_text(log: str, joiner: str = " ") -> dict[str, str]:
    """Parse junit-like testcase fragments from raw text."""
    results: dict[str, str] = {}
    pos = 0
    while (match := _JUNIT_OPEN_TAG_RE.search(log, pos)) is not None:
        raw_attrs = match.group(1) or ""
        attrs = dict(_JUNIT_ATTR_RE.findall(raw_attrs))
        name = attrs.get("name")
        if not name:
            pos = match.end()
            continue
        classname = attrs.get("classname", "")
        if raw_attrs.strip().endswith("/"):
            content, pos = "", match.end()
        else:
            close_pos = log.find("</testcase>", match.end())
            if close_pos != -1:
                content, pos = log[match.end():close_pos], close_pos + len("</testcase>")
            else:
                content, pos = log[match.end():match.end() + 4096], match.end()
        full_name = f"{classname}{joiner}{name}".strip() if classname else name
        if "<failure" in content:
            status = _F
        elif "<error" in content:
            status = _E
        elif "<skipped" in content:
            status = _S
        else:
            status = _P
        results[full_name] = status
    return results


def parse_log_sbt(log: str) -> dict[str, str]:
    """Parse Scala sbt test output (JUnit XML format) and return {full_test_name: status}."""
    return _parse_junit_testcases_from_text(log, joiner=" ")


parse_log_junit = parse_log_sbt


def parse_log_gradlew_v1(log: str) -> dict[str, str]:
    """Parse Gradle JUnit XML output and return {full_test_name: status}."""
    results: dict[str, str] = {}
    xml_blocks, current_block, in_xml = [], [], False
    for line in log.split("\n"):
        if line.strip().startswith("<?xml"):
            in_xml, current_block = True, [line]
        elif in_xml:
            current_block.append(line)
            if line.strip().startswith("</testsuite>"):
                xml_blocks.append("\n".join(current_block))
                current_block, in_xml = [], False
    order = (("skipped", _S), ("failure", _F), ("error", _E))
    for xml_block in xml_blocks:
        try:
            root = ET.fromstring(xml_block)
        except ET.ParseError:
            continue
        for tc in root.findall(".//testcase"):
            name, classname = tc.get("name", ""), tc.get("classname", "")
            full_name = f"{name} ({classname})" if classname and name else name
            results[full_name] = _xml_testcase_status(tc, order)
    return results


def parse_logs_r_junit(log: str) -> dict[str, str]:
    """Parse R testthat JUnit XML output and return {full_test_name: status}."""
    results: dict[str, str] = {}
    try:
        xml_start = log.find("<?xml")
        if xml_start == -1:
            return results
        xml_content = log[xml_start:]
        xml_end = xml_content.find("</testsuites>")
        if xml_end != -1:
            xml_content = xml_content[:xml_end + len("</testsuites>")]
        root = ET.fromstring(xml_content)
        order = (("failure", _F), ("error", _E), ("skipped", _S))
        for testsuite in root.findall(".//testsuite"):
            for tc in testsuite.findall("testcase"):
                name, classname = tc.get("name", ""), tc.get("classname", "")
                full_name = f"{classname}::{name}" if classname else name
                results[full_name] = _xml_testcase_status(tc, order)
    except ET.ParseError:
        pass
    return results


# --- Ruby / PHP / Java / Kotlin / Maven family ---------------------------------------------------------------

_RUBY_V1_STATUS_RE = re.compile(
    r"^\s*(test[^A-Z\n]+?)\s+(PASS|PASS(?:ED)?|FAIL|FAILURE|ERROR|SKIP|SKIPPED)\b(?:\s*\([0-9.]+s\))?$"
)
_RUBY_V1_SUITE_RE = re.compile(r"^[A-Z][A-Za-z0-9_]*(?:[A-Z][A-Za-z0-9_]*)*$")
_RUBY_V1_STATUS_MAP = {"PASS": _P, "PASSED": _P, "FAIL": _F, "FAILURE": _F, "SKIP": _S, "SKIPPED": _S}
_RUBY_V1_RANK = {_P: 0, _S: 0, _F: 1, _E: 2}


def parse_log_ruby_v1(log: str) -> dict[str, str]:
    """Parse Ruby MiniTest (rake test) output and return {full_test_name: status}."""
    results: dict[str, str] = {}
    current_suite: str | None = None
    for raw in log.splitlines():
        line = raw.rstrip()
        if not line or line.startswith("Finished in "):
            continue
        if not line.startswith(" ") and _RUBY_V1_SUITE_RE.match(line):
            current_suite = line
            continue
        if not (m := _RUBY_V1_STATUS_RE.match(line)):
            continue
        test_name, tok = m.group(1).strip(), m.group(2).upper()
        full_name = f"{current_suite}::{test_name}" if current_suite else test_name
        status = _RUBY_V1_STATUS_MAP.get(tok, tok)
        prev = results.get(full_name)
        if prev is None or _RUBY_V1_RANK.get(status, 0) > _RUBY_V1_RANK.get(prev, 0):
            results[full_name] = status
    return results


_PHPUNIT_SUITE_RE = re.compile(r"^(\w.+) \(.+\)$")
_PHPUNIT_TEST_RE = re.compile(r"^\s*([✔✘↩])\s*(.*)$")
_PHPUNIT_TIMING_RE = re.compile(r"\s*\[\s*\d+(?:\.\d+)?\s*(?:ms|s)\s*\]\s*$", re.IGNORECASE)
_PHPUNIT_STATUS_MAP = {"✔": _P, "✘": _F, "↩": _S}


def parse_log_phpunit(log: str) -> dict[str, str]:
    """Parser for phpunit logs with the --testdox option."""
    results: dict[str, str] = {}
    suite = None
    for line in log.split("\n"):
        if sm := _PHPUNIT_SUITE_RE.match(line):
            suite = sm.group(1)
            continue
        if tm := _PHPUNIT_TEST_RE.match(line):
            status_sym, test_name = tm.groups()
            test_name = _PHPUNIT_TIMING_RE.sub("", test_name).strip()
            if mapped := _PHPUNIT_STATUS_MAP.get(status_sym):
                results[f"{suite} > {test_name}"] = mapped
    return results


_PHP_CROSS = chr(0x2A2F)
_PHP_V1_TIMING_2 = re.compile(r"\s{2,}\d+(?:\.\d+)?s\s*$")
_PHP_V1_TIMING_1 = re.compile(r"\s+\d+(?:\.\d+)?s\s*$")
_PHP_V1_SUITE_FAIL_RE = re.compile(r"^\s*FAIL(?:ED)?\s+(?P<name>\S.+)$", re.IGNORECASE)
_PHP_V1_FAIL_RES = (
    re.compile(rf"^\s*(?:{_PHP_CROSS}|x)\s+(?P<name>.+?)\s{{2,}}\d+\.?\d*s\b.*$", re.IGNORECASE),
    re.compile(rf"^\s*(?:{_PHP_CROSS}|x)\s+(?P<name>.+?)\s*$", re.IGNORECASE),
)
_PHP_V1_SKIP_RES = (
    re.compile(r"^\s*-\s+(?P<name>.+?)\s{2,}\d+\.?\d*s\b.*$"),
    re.compile(r"^\s*-\s+(?P<name>.+?)\s*$"),
)
_PHP_V1_PASS_RES = (
    re.compile(r"^\s*(?:✓|✔)\s+(?P<name>.+?)\s{2,}\d+\.?\d*s\b.*$"),
    re.compile(r"^\s*(?:✓|✔)\s+(?P<name>.+?)\s*$"),
)
_PHP_V1_INLINE_SKIP_RE = re.compile(r"\(skipped\)|\bSKIPPED\b", re.IGNORECASE)
_PHP_V1_LEAD_MARK_RE = re.compile(rf"^\s*(?:✓|✔|{_PHP_CROSS}|x|-)\s+")


def parse_log_php_v1(log: str) -> dict[str, str]:
    """Parse a PHPUnit style test execution log into {test_name: status}."""
    results: dict[str, str] = {}

    def clean(name: str) -> str:
        return _PHP_V1_TIMING_1.sub("", _PHP_V1_TIMING_2.sub("", name.rstrip())).strip()

    for raw in log.splitlines():
        line = raw.rstrip()
        if not line:
            continue
        if line.strip().startswith(("___", "---", "Tests:", "Duration:")):
            continue
        if m := _PHP_V1_SUITE_FAIL_RE.match(line):
            results[clean(m.group("name"))] = _F
            continue
        matched = False
        for rx_group, status, overwrite in ((_PHP_V1_FAIL_RES, _F, True), (_PHP_V1_SKIP_RES, _S, True), (_PHP_V1_PASS_RES, _P, False)):
            for rx in rx_group:
                if m := rx.match(line):
                    name = clean(m.group("name"))
                    if name:
                        if overwrite:
                            results[name] = status
                        else:
                            results.setdefault(name, status)
                    matched = True
                    break
            if matched:
                break
        if not matched and _PHP_V1_INLINE_SKIP_RE.search(line):
            token = clean(_PHP_V1_LEAD_MARK_RE.sub("", line))
            if token and token not in results:
                results[token] = _S
    return results


_MAVEN_TEST_RE = re.compile(r"^.*-Dtest=(\S+).*$")
_MAVEN_RESULT_RE = re.compile(r"^.*BUILD (SUCCESS|FAILURE)$")
_MAVEN_SUMMARY_RE = re.compile(r"Tests run:\s*(\d+),\s*Failures:\s*(\d+),\s*Errors:\s*(\d+),\s*Skipped:\s*(\d+)")
_MVN_FAILURE_RE = re.compile(r"^\[ERROR\]\s+(?P<class>[A-Za-z0-9_$.]+)\.(?P<method>[A-Za-z0-9_$.]+?)(?::(?P<line>\d+))?\b")
_MVN_RUNNING_RE = re.compile(r"^(?:\[INFO\]\s+)?Running\s+([A-Za-z0-9_$.]+)$")
_MVN_V2_LINE_RE = re.compile(r"^\[INFO\]\s+(?P<name>.+?)\s+\.\.+\s+(?P<status>SUCCESS|FAILURE|SKIPPED)(?:\s|\[|$)")
_MVN_V2_MAP = {"SUCCESS": _P, "FAILURE": _F, "SKIPPED": _S}
_KOTLIN_RUNNING_RE = re.compile(r"^Running\s+(.+)$")
_KOTLIN_SUMMARY_RE = re.compile(r"^Tests run:\s+(\d+),\s+Failures:\s+(\d+),\s+Errors:\s+(\d+),\s+Skipped:\s+(\d+)")


def parse_log_maven(log: str) -> dict[str, str]:
    """Parser for test logs generated with 'mvn test'."""
    results: dict[str, str] = {}
    current_test_name = "---NO TEST NAME FOUND YET---"
    for line in log.split("\n"):
        stripped = line.strip()
        if m := _MAVEN_TEST_RE.match(stripped):
            current_test_name = m.group(1)
        if m := _MAVEN_RESULT_RE.match(stripped):
            results[current_test_name] = _P if m.group(1) == "SUCCESS" else _F
    return results


def parse_logs_kotlin_junit(log: str) -> dict[str, str]:
    """Parse JUnit/Maven Surefire output and return {test_class: status}."""
    results: dict[str, str] = {}
    current_test = None
    for raw in log.splitlines():
        line = raw.strip()
        if not line:
            continue
        if m := _KOTLIN_RUNNING_RE.match(line):
            current_test = m.group(1)
        elif m := _KOTLIN_SUMMARY_RE.match(line):
            if current_test:
                _, failures, errors, skipped = map(int, m.groups())
                results[current_test] = _mvn_status_from_summary_counts(failures, errors, skipped)
                current_test = None
    return results


def _mvn_failure_status(line: str) -> str:
    return _E if ("Exception" in line and "AssertionError" not in line) else _F


def _mvn_summary_class(line: str, current_running: str | None) -> str | None:
    return line.rsplit(" in ", 1)[-1].strip().rstrip(".:;") if " in " in line else current_running


def _mvn_status_from_summary_counts(failures: int, errors: int, skipped: int) -> str:
    if failures == 0 and errors == 0:
        return _P if skipped == 0 else _S
    return _F


def parse_java_mvn(log: str) -> dict[str, str]:
    """Parse Maven logs into {identifier: status}."""
    results: dict[str, str] = {}
    seen_running: set[str] = set()
    current_running: str | None = None
    for raw in log.splitlines():
        line = raw.strip()
        if not line:
            continue
        if rm := _MVN_RUNNING_RE.match(line):
            current_running = rm.group(1)
            seen_running.add(current_running)
            continue
        if fm := _MVN_FAILURE_RE.match(line):
            clazz = fm.group("class")
            results[f"{clazz}.{fm.group('method')}"] = _mvn_failure_status(line)
            results.setdefault(clazz, _F)
            continue
        if sm := _MAVEN_SUMMARY_RE.search(line):
            _, failures, errors, skipped = map(int, sm.groups())
            if clazz := _mvn_summary_class(line, current_running):
                results.setdefault(clazz, _mvn_status_from_summary_counts(failures, errors, skipped))
            current_running = None
    for fallback in (parse_log_junit, parse_log_maven):
        for test_name, status in fallback(log).items():
            results.setdefault(test_name, status)
    if not results and seen_running:
        for clazz in seen_running:
            results.setdefault(clazz, _P)
    return results


def parse_java_mvn_v2(log: str) -> dict[str, str]:
    """Parse Maven Surefire / Failsafe style logs and extract test module status."""
    results: dict[str, str] = {}
    for raw in log.splitlines():
        line = raw.strip()
        if not line:
            continue
        if m := _MVN_V2_LINE_RE.match(line):
            results[m.group("name")] = _MVN_V2_MAP.get(m.group("status"), _E)
            continue
        if sm := _MAVEN_SUMMARY_RE.search(line):
            tests_run, failures, errors, skipped = map(int, sm.groups())
            agg = _F if failures > 0 else (_E if errors > 0 else (_S if skipped == tests_run else _P))
            results.setdefault("__suite__", agg)
    return results


# --- JS / Browser test frameworks ----------------------------------------------------------------------------

_CHART_JS_FAIL_RE = re.compile(r"Chrome\s[\d\.]+[^\S\r\n]\(.+?\)[^\S\r\n](.*)FAILED$", re.MULTILINE)
_P5JS_XML_RE = re.compile(r"<(\w+)>[\s\S]*?<\/\1>", re.MULTILINE)
_P5JS_FAIL_RE = re.compile(r"^\s*(\d+)\)(.{0,1000}?):", re.MULTILINE | re.DOTALL)
_KARMA_LINE_RE = re.compile(r"^(\s*)?([✔✖])?\s(.*)$")
_JS3_TAP_RE = re.compile(r"^(?P<status>not ok|ok)\s+\d+\s+-\s+(?P<name>.*?)(?:\s+#.*)?$")


def parse_log_calypso(log: str) -> dict[str, str]:
    """Parser for test logs generated by Calypso test suite."""
    results: dict[str, str] = {}
    suite: list[tuple[str, int]] = []

    def get_test_name(match_pattern: str, line: str) -> str:
        if not (matched := re.match(match_pattern, line)):
            raise ValueError(f"Pattern {match_pattern} doesn't match line: {line}")
        return " - ".join([" - ".join(x[0] for x in suite), matched.group(1)]).strip()

    for log_chunk in log.split(" ./node_modules/.bin/jest ")[1:]:
        for line in log_chunk.split("\n"):
            if line.startswith(("Test Suites", "  ● ")):
                break
            stripped = line.strip()
            if stripped.startswith(("✓", "✕")):
                sym = stripped[0]
                pat = rf"^\s+{sym}\s(.*)\(\d+ms\)$" if re.search(r"\(\d+ms\)", line) is not None else rf"^\s+{sym}\s(.*)"
                results[get_test_name(pat, line)] = _P if sym == "✓" else _F
            elif (indent := len(line) - len(line.lstrip())) > 0:
                while suite and suite[-1][1] >= indent:
                    suite.pop()
                suite.append((stripped, indent))
    return results


def parse_log_chart_js(log: str) -> dict[str, str]:
    """Parser for test logs generated by ChartJS test suite."""
    return {failure: _F for failure in _CHART_JS_FAIL_RE.findall(ansi_escape(log))}


def parse_log_p5js(log: str) -> dict[str, str]:
    filtered, in_obj, in_list = [], False, False
    for line in ansi_escape(log).split("\n"):
        s = line.rstrip()
        if s.endswith("{"):
            in_obj = True
            continue
        if s.endswith("["):
            in_list = True
            continue
        if s == "}" and in_obj:
            in_obj = False
            continue
        if s == "]" and in_list:
            in_list = False
            continue
        if in_obj or in_list or (s.startswith("{") and s.endswith("}")) or (s.startswith("[") and s.endswith("]")):
            continue
        filtered.append(line)
    cleaned = "\n".join(filtered)
    while m := _P5JS_XML_RE.search(cleaned):
        opening = max(m.group().count(f"<{m.group(1)}>") - 1, 0)
        cleaned = cleaned[:m.start()] + f"<{m.group(1)}>" * opening + cleaned[m.end():]

    results: dict[str, str] = {}
    for m in _P5JS_FAIL_RE.finditer(cleaned):
        lines = m.group(2).split("\n")
        last_indent = 0
        valid = True
        for ln in lines:
            ind = len(ln) - len(ln.lstrip())
            if ind <= last_indent:
                valid = False
                break
            last_indent = ind
        if valid:
            results[":".join(map(str.strip, lines))] = _F
    return results


def parse_log_karma(log: str) -> dict[str, str]:
    """Parser for test logs generated with Karma."""
    results: dict[str, str] = {}
    current_indent, current_suite, started = -1, [], False
    for line in log.split("\n"):
        if line.startswith("SUMMARY:"):
            return results
        if "Starting browser" in line:
            started = True
            continue
        if not started:
            continue
        if m := _KARMA_LINE_RE.match(line):
            indent, status, name = m.groups()
            if indent and not status:
                new_indent = len(indent)
                if new_indent > current_indent:
                    current_indent = new_indent
                    current_suite.append(name)
                elif new_indent < current_indent:
                    current_indent = new_indent
                    current_suite.pop()
                    continue
            if status in ("✔", "✖"):
                results[" > ".join(current_suite + [name])] = _P if status == "✔" else _F
    return results


def parse_log_js_3(log: str) -> dict[str, str]:
    """Parse TAP-formatted JS test output into {full_test_name: status}."""
    results: dict[str, str] = {}
    stack: list[str] = []
    for raw in log.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.replace("}", "") == "":
            for _ in range(min(line.count("}"), len(stack))):
                stack.pop()
            continue
        opens_context = line.endswith("{")
        if opens_context:
            line = line[:-1].rstrip()
        if not (m := _JS3_TAP_RE.match(line)):
            continue
        raw_name = m.group("name")
        name = _strip_js_duration_suffix(re.split(r"\s+#", raw_name, maxsplit=1)[0].strip())
        if not name:
            continue
        full_name = " :: ".join((*stack, name)) if stack else name
        if any(tok in raw_name.lower() for tok in ("# skip", "# skipped", "# todo")):
            results[full_name] = _S
        else:
            status = _P if m.group("status") == "ok" else _F
            if status == _F or full_name not in results:
                results[full_name] = status
        if opens_context:
            stack.append(name)
    return results


_JS4_PASS = ("✔", "✓")
_JS4_FAIL = ("✘", "✖", chr(0x00D7))
_JS4_SKIP = ("○", "◌", "◦", "⚪")
_JS4_SKIP_MARKERS = ("(skipped)", "[skip]", "[skipped]", "[pending]", "[todo]")


def parse_log_js_4(log: str) -> dict[str, str]:
    """Parse JS test runner output and return {full_test_name: status}."""
    results: dict[str, str] = {}

    def strip_tag(payload: str) -> str:
        payload = payload.strip()
        if payload.startswith("[") and "]:" in payload:
            payload = payload.split("]:", 1)[1].strip()
        if payload.startswith(":"):
            payload = payload[1:].strip()
        return _strip_js_duration_suffix(payload.strip())

    for raw in log.splitlines():
        line = raw.strip()
        if not line:
            continue
        sym, payload = line[0], (line[1:].strip() if len(line) > 1 else "")
        if sym in _JS4_PASS:
            if name := strip_tag(payload):
                results.setdefault(name, _P)
        elif sym in _JS4_FAIL:
            if name := strip_tag(payload):
                results[name] = _F
        elif sym in _JS4_SKIP:
            if name := strip_tag(payload):
                results[name] = _S
        elif any(marker in line.lower() for marker in _JS4_SKIP_MARKERS):
            cand = line
            for marker in _JS4_SKIP_MARKERS:
                cand = cand.replace(marker, "")
            if name := _strip_js_duration_suffix(cand.strip()):
                results[name] = _S
    return results


# --- C++ family ----------------------------------------------------------------------------------------------

_CPP_FAILURES_HDR = "=================================== FAILURES ==================================="
_CPP_FAILURE_TEST_RE = re.compile(r"^___________________________ (.*?) ___________________________$")
_CPP_STATUS_RES = (
    (re.compile(r"^(.*?)\s+PASSED"), _P, False),
    (re.compile(r"^(.*?)\s+FAILED"), _F, True),
    (re.compile(r"^(.*?)\s+SKIPPED"), _S, True),
    (re.compile(r"^(.*?)\s+ERROR"), _E, True),
)


def parse_log_cpp(log: str) -> dict[str, str]:
    """Parse pytest/C++ output and return {test_name: status}."""
    results: dict[str, str] = {}
    in_failures = False
    for raw in log.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(_CPP_FAILURES_HDR):
            in_failures = True
            continue
        if in_failures:
            if m := _CPP_FAILURE_TEST_RE.match(line):
                results[m.group(1)] = _F
            continue
        for rx, status, overwrite in _CPP_STATUS_RES:
            if m := rx.match(line):
                full_name = m.group(1)
                test_name = full_name.split("::")[-1] if "::" in full_name else full_name
                if overwrite:
                    results[test_name] = status
                else:
                    results.setdefault(test_name, status)
                break
    return results


_CPP_V3_BOTAN_RE = re.compile(r"^(.*?)\s+ran\s+(\d+)\s+tests\s+in\s+[\d.]+\s+(?:msec|sec)\s+(.+)$", re.IGNORECASE)
_CPP_V3_BOTAN_FAIL_RE = re.compile(r"\bfailed\b", re.IGNORECASE)
_CPP_V3_LINE_RE = re.compile(r"^(?:\[[0-9]+/[0-9]+\]\s*)?(.*?)\s*\.\.\.\s*(\w+)$")
_CPP_V3_FAIL_RE = re.compile(r"\bFAILED\b|\bFAIL\b|\bFailure\b", re.IGNORECASE)
_CPP_V3_SKIP_RE = re.compile(r"\bSKIPPED\b", re.IGNORECASE)
_CPP_V3_PASS_RE = re.compile(r"\bOK\b|\bPASSED\b", re.IGNORECASE)


def parse_log_cpp_v3(log: str) -> dict[str, str]:
    """Parse C++/googletest-like and Botan test runner output."""
    results: dict[str, str] = {}
    for raw in log.splitlines():
        line = raw.strip()
        if not line:
            continue
        if bm := _CPP_V3_BOTAN_RE.match(line):
            name, count, tail = bm.group(1).strip(), bm.group(2), bm.group(3).strip()
            results[f"{name} ran {count} tests {tail}"] = _F if _CPP_V3_BOTAN_FAIL_RE.search(tail) else _P
            continue
        if m := _CPP_V3_LINE_RE.match(line):
            name, tok = m.group(1).strip(), m.group(2).upper()
            if _CPP_V3_SKIP_RE.search(tok) or _CPP_V3_SKIP_RE.search(line):
                results[name] = _S
            elif _CPP_V3_FAIL_RE.search(tok) or _CPP_V3_FAIL_RE.search(line):
                results[name] = _F
            elif _CPP_V3_PASS_RE.search(tok) or _CPP_V3_PASS_RE.search(line):
                results[name] = _P
            else:
                results[name] = _E
            continue
        for rx, status in ((_CPP_V3_SKIP_RE, _S), (_CPP_V3_FAIL_RE, _F), (_CPP_V3_PASS_RE, _P)):
            if rx.search(line):
                results[line] = status
                break
    return results


# --- Haskell family ------------------------------------------------------------------------------------------

_HS_TASTY_RE = re.compile(r"^\s*(?P<name>.+?)\s*:\s*(?P<status>OK|PASS|FAIL|ERROR|SKIP|PENDING)(?:\b|\s|$)")
_HS_TASTY_MAP = {"OK": "PASSED", "PASS": "PASSED", "FAIL": "FAILED", "ERROR": "ERROR", "SKIP": "SKIPPED", "PENDING": "SKIPPED"}
_HS_RULES = (
    (re.compile(r"^\s*(?P<name>.+?)\s*:\s*(?:SKIP|PENDING)\b.*$"), _S, True),
    (re.compile(r"^\s+(?P<name>.+?)\s+\[(?:✓|✔)\]\s*$"), _P, False),
    (re.compile(r"^\s+(?P<name>.+?)\s+\[(?:✗|✘)\]\s*$"), _F, True),
    (re.compile(r"^\s*(?:✓|✔)\s+(?P<name>.+?)(?:\s+\(.*?\))?\s*$"), _P, False),
    (re.compile(r"^\s*(?:✗|✘)\s+(?P<name>.+?)\s*$"), _F, True),
    (re.compile(r"^\s*\d+\)\s+(?P<name>.+?)\s*$"), _F, True),
    (re.compile(r"^###\s+Failure\s+in:\s+(?P<name>.+)$"), _F, True),
    (re.compile(r"^###\s+Error\s+in:\s+(?P<name>.+)$"), _E, True),
)
_HS_NOISE = ("Test suite ", "Linking ", "Building ", "Running  ")


def parse_log_haskell(log: str) -> dict[str, str]:
    """Parse common Haskell test outputs (tasty/hspec/HUnit) and return {test_name: status}."""
    results: dict[str, str] = {}
    for raw in log.splitlines():
        line = _ANSI_SGR_RE.sub("", raw).rstrip()
        if not line or any(k in line for k in _HS_NOISE):
            continue
        if m := _HS_TASTY_RE.match(line):
            _set_test_status(results, m.group("name").strip(), _HS_TASTY_MAP[m.group("status")])
            continue
        for rx, status, overwrite in _HS_RULES:
            if m := rx.match(line):
                name = m.group("name").strip()
                if overwrite:
                    results[name] = status
                else:
                    results.setdefault(name, status)
                break
    return results


_HS2_FAIL_HDR_RE = re.compile(r"^\s*\d+\)\s+(.*)$")
_HS2_FAIL_INLINE_RE = re.compile(r"^(.*?)\s+FAILED\s*\[\d+\]$")
_HS2_PEND_INLINE_RE = re.compile(r"^(.*?)\s+(?:PENDING|SKIPPED)\b.*$", re.IGNORECASE)
_HS2_SKIP_START_TOKENS = (
    "Downloading", "Building", "Installing", "Completed", "Starting", "Preprocessing",
    "Configuring", "Linking", "Resolving dependencies", "Build profile",
    "In order, the following will be built", "Error:", "Test suite ", "Running ",
)
_HS2_FAIL_END_PREFIXES = ("To rerun use:", "Randomized with seed", "Finished in ", "Test suite ")


def parse_log_haskell_v2(log: str) -> dict[str, str]:
    lines = log.splitlines()
    failed_fullnames: set[str] = set()
    failures_idx = next((idx for idx, ln in enumerate(lines) if ln.strip() == "Failures:"), None)
    if failures_idx is not None:
        for ln in lines[failures_idx + 1:]:
            s = ln.strip()
            if not s:
                continue
            if s.startswith(_HS2_FAIL_END_PREFIXES):
                break
            if m := _HS2_FAIL_HDR_RE.match(s):
                parts = [p.strip() for p in m.group(1).strip().split(",")]
                if parts:
                    failed_fullnames.add(".".join(parts))

    start_idx = next(
        (idx + 1 for idx, ln in enumerate(lines) if ln.startswith("Test suite ") and ": RUNNING..." in ln),
        None,
    )
    if start_idx is None:
        start_idx = next(
            (idx for idx, ln in enumerate(lines)
             if ln and not ln.startswith(" ") and "." in ln and not any(k in ln for k in _HS2_SKIP_START_TOKENS)),
            None,
        )
    end_idx = failures_idx if failures_idx is not None else len(lines)
    info_line = "Golden and Actual output didn't change"

    def leading_spaces(s: str) -> int:
        return len(s) - len(s.lstrip(" "))

    def next_sig_index(k: int) -> int | None:
        for m in range(k + 1, end_idx):
            s = lines[m].rstrip("\n").strip()
            if s and s != info_line:
                return m
        return None

    results: dict[str, str] = {}
    stack: list[str] = []
    for i in range(start_idx or 0, end_idx):
        raw = lines[i].rstrip("\n")
        s = raw.strip()
        if not s or s == info_line:
            continue
        indent = leading_spaces(raw)
        level = indent // 2
        if m := _HS2_FAIL_INLINE_RE.match(s):
            name_core, status_hint = m.group(1).strip(), _F
        elif m := _HS2_PEND_INLINE_RE.match(s):
            name_core, status_hint = m.group(1).strip(), _S
        else:
            name_core, status_hint = s, _P

        if level < len(stack):
            stack[level] = name_core
            del stack[level + 1:]
        else:
            stack.extend([""] * (level - len(stack)))
            stack.append(name_core)

        j = next_sig_index(i)
        if j is None or leading_spaces(lines[j]) <= indent:
            results[".".join(seg for seg in stack if seg)] = status_hint

    for full in failed_fullnames:
        results[full] = _F
    return results


# --- Julia / R / Clojure (Leiningen) family ------------------------------------------------------------------

_JULIA_LINE_RE = re.compile(r"^(\s*)(.+?)\s+\|(.+)$")


def parse_log_julia(log: str) -> dict[str, str]:
    """Parse Julia Test output and return {test_name: status}."""
    results: dict[str, str] = {}
    in_summary = has_fail_column = has_error_column = False
    for raw in log.splitlines():
        if "Test Summary:" in raw:
            in_summary = True
            if "| Pass" in raw:
                header_part = raw.split("|")[1] if "|" in raw else raw
                has_fail_column = "Fail" in header_part
                has_error_column = "Error" in header_part
            continue
        if not in_summary or not (m := _JULIA_LINE_RE.match(raw)):
            continue
        test_name, cols = m.group(2).strip(), m.group(3)
        nums = [int(p) for p in cols.split() if p.isdigit()]
        if len(nums) < 2:
            continue
        status = _P
        if len(nums) == 2:
            if (len(cols) - len(cols.lstrip())) >= 10 or nums[0] != nums[-1]:
                status = _E
        elif len(nums) == 3:
            if nums[1] > 0:
                status = _F if (has_fail_column and not has_error_column) else _E
        else:
            if nums[2] > 0:
                status = _E
            elif nums[1] > 0:
                status = _F
        results[test_name] = status
    return results


_R_PASS_CTX_RE = re.compile(r"^✔\s+\|[^|]+\|\s+(.+)$")
_R_FAIL_CTX_RE = re.compile(r"^✖\s+\|[^|]+\|\s+(.+)$")
_R_FAILURE_RE = re.compile(r"^Failure\s+\([^)]+\):\s+(.+)$")
_R_ERROR_RE = re.compile(r"^Error\s+\([^)]+\):\s+(.+)$")
_R_TIMING_RE = re.compile(r"\s*\[\s*\d+(?:\.\d+)?\s*[a-zA-Z]+\]$")


def parse_log_r(log: str) -> dict[str, str]:
    """Parse R testthat output and return {full_test_name: status}."""
    results: dict[str, str] = {}
    lines = [raw.strip() for raw in log.splitlines()]
    clean = lambda s: _R_TIMING_RE.sub("", s.strip()).strip()  # noqa: E731
    for line in lines:
        if m := _R_PASS_CTX_RE.match(line):
            results[clean(m.group(1))] = _P
        elif m := _R_FAIL_CTX_RE.match(line):
            results[clean(m.group(1))] = _F
    in_failed = False
    for line in lines:
        if line.startswith(("── Failed tests ──", "== Failed tests ==")):
            in_failed = True
            continue
        if in_failed and line.startswith(("[ FAIL", "══ Results ══")):
            break
        if in_failed and line:
            if m := _R_FAILURE_RE.match(line):
                results[clean(m.group(1))] = _F
            elif m := _R_ERROR_RE.match(line):
                results[clean(m.group(1))] = _E
    return results


_R_V2_WITH_RE = re.compile(r"^\* checking (.+?) \.\.\. ([A-Z]+)$")
_R_V2_WITHOUT_RE = re.compile(r"^\* checking (.+?) \.\.\.$")
_R_V2_STATUS_MAP = {
    "OK": _P, "NOTE": _P, "NOTES": _P,
    "WARNING": _F, "WARNINGS": _F, "FAIL": _F, "FAILED": _F,
    "ERROR": _E, "ERRORS": _E, "SKIPPED": _S,
}


def parse_log_r_v2(log: str) -> dict[str, str]:
    """Parse R CMD check logs into {check_name: status}."""
    results: dict[str, str] = {}
    if not log:
        return results
    pending_check: str | None = None
    for raw in log.splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        if pending_check:
            token = stripped.strip(".:!").split()[0].upper()
            if token in _R_V2_STATUS_MAP:
                results[pending_check] = _R_V2_STATUS_MAP[token]
                pending_check = None
            continue
        if m := _R_V2_WITH_RE.match(stripped):
            results[m.group(1)] = _R_V2_STATUS_MAP.get(m.group(2).upper(), _P)
        elif m := _R_V2_WITHOUT_RE.match(stripped):
            pending_check = m.group(1)
    if pending_check and pending_check not in results:
        results[pending_check] = _P
    return results


_LEIN_RE = re.compile(r"^lein test (.+)$")


def parse_log_lein(log: str) -> dict[str, str]:
    """Parse Leiningen (Clojure) test output into {test_namespace: status}."""
    results: dict[str, str] = {}
    current_ns: str | None = None
    for raw in log.splitlines():
        line = raw.strip()
        if not line:
            continue
        if m := _LEIN_RE.match(line):
            payload = m.group(1).strip()
            tokens = payload.split()
            if not tokens:
                current_ns = None
            elif tokens[0] == ":only":
                only_target = " ".join(tokens[1:]).strip()
                base = only_target.split("/", 1)[0].strip() if only_target else ""
                if base:
                    results.setdefault(base, _P)
                current_ns = base or None
            else:
                for tok in tokens:
                    if base := tok.strip():
                        results.setdefault(base, _P)
                        current_ns = base
        elif current_ns and line.startswith("FAIL in"):
            results[current_ns] = _F
        elif current_ns and line.startswith("ERROR in"):
            results[current_ns] = _E
    return results


# --- Dart / Flutter family -----------------------------------------------------------------------------------

_DART_DONE_MAP = {"success": _P, "failure": _F, "error": _E}
_DART_V2_RE = re.compile(r"^\[[\w_]+\]:\s+\d{2}:\d{2}\s+\+(\d+):\s+(/[^:]+\.dart):\s+(.+)$")
_DART_V3_TEST_RE = re.compile(r"^\d+:\d+\s+\+\d+(?:\s+-\d+)?:\s+(/[^:]+\.dart):\s+(.+?)(?:\s+\[E\])?$")
_DART_V3_LOAD_ERR_RE = re.compile(r"^\d+:\d+\s+\+\d+\s+-\d+:\s+loading\s+(/[^:]+\.dart)\s+\[E\]$")


def _iter_dart_protocol_events(log: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for raw in log.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            decoded = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(decoded, dict):
            events.append(decoded)
        elif isinstance(decoded, list):
            events.extend(item for item in decoded if isinstance(item, dict))
    return events


def _handle_dart_test_start(event: dict[str, Any], test_id_to_name: dict[int, str]) -> None:
    test_info = event.get("test")
    if not isinstance(test_info, dict):
        return
    test_id, test_name = test_info.get("id"), test_info.get("name")
    if test_id is not None and test_name and not test_name.startswith("loading "):
        test_id_to_name[test_id] = test_name


def _dart_done_status(event: dict[str, Any]) -> str | None:
    if mapped := _DART_DONE_MAP.get(event.get("result")):
        return mapped
    return _S if event.get("skipped", False) else None


def _handle_dart_test_done(
    event: dict[str, Any], test_id_to_name: dict[int, str], results: dict[str, str]
) -> None:
    test_id = event.get("testID")
    if test_id is None or event.get("hidden", False) or test_id not in test_id_to_name:
        return
    if (status := _dart_done_status(event)) is not None:
        results[test_id_to_name[test_id]] = status


def parse_log_dart(log: str) -> dict[str, str]:
    """Parse Dart JSON protocol test output and return {test_name: status}."""
    results: dict[str, str] = {}
    test_id_to_name: dict[int, str] = {}
    for event in _iter_dart_protocol_events(log):
        etype = event.get("type")
        if etype == "testStart":
            _handle_dart_test_start(event, test_id_to_name)
        elif etype == "testDone":
            _handle_dart_test_done(event, test_id_to_name, results)
    return results


def parse_log_dart_v2(log: str) -> dict[str, str]:
    """Parse Dart test output and return {full_test_name: status}."""
    counts: dict[tuple[str, str], int] = defaultdict(int)
    for raw in log.splitlines():
        line = raw.strip()
        if not line or "loading" in line.lower():
            continue
        if m := _DART_V2_RE.match(line):
            counts[(m.group(2), m.group(3))] += 1
    return {f"{fp}: {tn}": (_P if n >= 2 else _E) for (fp, tn), n in counts.items()}


def parse_log_dart_v3(log: str) -> dict[str, str]:
    """Parse Dart/Flutter test output and return {full_test_name: status}."""
    results: dict[str, str] = {}
    for raw in log.splitlines():
        line = raw.strip()
        if not line:
            continue
        if m := _DART_V3_LOAD_ERR_RE.match(line):
            results[m.group(1)] = _E
        elif m := _DART_V3_TEST_RE.match(line):
            full_name = f"{m.group(1)}: {m.group(2).strip()}"
            if "[E]" in line:
                results[full_name] = _F
            elif " -" in line.split(":")[0]:
                results.setdefault(full_name, _F)
            else:
                results.setdefault(full_name, _P)
    return results


# --- Scala v2/v3 & OCaml family ------------------------------------------------------------------------------

_SCALA2_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m|\[(?:[0-9]{1,2}m)")
_SCALA2_FAIL_COLOR_RE = re.compile(r"^\s*x\s+\[0m\[31m(.*?)\[0m\s+\[90m[\d.]+[mμn]?s\[0m\s*$")
_SCALA2_FAIL_RE = re.compile(r"^\s*x\s+(.*?)\s+[\d.]+[mμn]?s\s*$")
_SCALA2_PASS_COLOR_RE = re.compile(r"^\s*\+\s+\[0m\[32m(.*?)\[0m\s+\[90m[\d.]+[mμn]?s\[0m\s*$")
_SCALA2_PASS_RE = re.compile(r"^\s*\+\s+(.*?)\s+[\d.]+[mμn]?s\s*$")


def parse_log_scala_v2(log: str) -> dict[str, str]:
    """Parse Scala test output (ANSI format) and return {test_name: status}."""
    results: dict[str, str] = {}
    for raw in log.splitlines():
        line = raw.strip()
        if not line:
            continue
        clean = _SCALA2_ANSI_RE.sub("", line)
        for rx, target, status in (
            (_SCALA2_FAIL_COLOR_RE, line, _F),
            (_SCALA2_FAIL_RE, clean, _F),
            (_SCALA2_PASS_COLOR_RE, line, _P),
            (_SCALA2_PASS_RE, clean, _P),
        ):
            if m := rx.match(target):
                results[m.group(1)] = status
                break
    return results


_SCALA3_STATUS_MAP = {
    "PASSED": _P, "FAILED": _F, "ERROR": _E, "ABORTED": _E,
    "SKIPPED": _S, "IGNORED": _S, "CANCELED": _S, "CANCELLED": _S, "PENDING": _S,
}
_SCALA3_TEST_RE = re.compile(r"^\[info\]\s+-\s+(.*?)(?:\s+\*{3}\s+([A-Z]+)\s+\*{3})?$")
_SCALA3_SUITE_RE = re.compile(r"^\[info\]\s+([^\-].*)$")
_SCALA3_TIMING_RE = re.compile(r"\s*\(\d+\s+\w+\)$")
_SCALA3_SKIP_SUITES = (
    "Run completed", "Total number", "Suites:", "Tests:", "All tests",
    "compiling", "done compiling", "loading", "welcome to", "set current",
)


def parse_log_scala_v3(log: str) -> dict[str, str]:
    """Parse Scala test output and return {full_test_name: status}."""
    results: dict[str, str] = {}
    current_suite = None
    for raw in log.splitlines():
        line = raw.strip()
        if not line.startswith("[info]"):
            continue
        if line.startswith("[info] -"):
            if m := _SCALA3_TEST_RE.match(line):
                test_name = _SCALA3_TIMING_RE.sub("", m.group(1).strip())
                full_name = f"{current_suite}: {test_name}" if current_suite else test_name
                if tok := m.group(2):
                    norm = tok.upper()
                    results[full_name] = _SCALA3_STATUS_MAP.get(norm, norm)
                else:
                    results.setdefault(full_name, _P)
        elif m := _SCALA3_SUITE_RE.match(line):
            cand = m.group(1).strip()
            if cand and not any(skip in cand for skip in _SCALA3_SKIP_SUITES):
                current_suite = cand
    return results


_OCAML_ENTRY_RE = re.compile(r"^\s*\[(?P<status>[A-Z]+)\]\s+(?P<suite>.*?)\s+(?P<index>\d+)\s+(?P<name>.+)$")
_OCAML_STATUS_MAP = {
    "OK": _P, "PASS": _P, "FAIL": _F, "FAILED": _F,
    "ERROR": _E, "ERR": _E, "SKIP": _S, "SKIPPED": _S, "TODO": _S,
}
_OCAML3_LINE_RE = re.compile(r"^\[(?P<token>[A-Za-z][A-Za-z0-9_-]*)\]\s+(?P<body>.+)$")
_OCAML3_STATUS_TOKENS = {
    "OK": _P, "PASS": _P, "PASSED": _P, "SUCCESS": _P,
    "SKIP": _S, "SKIPPED": _S, "TODO": _S, "PENDING": _S, "DISABLED": _S,
    "FAIL": _F, "FAILED": _F, "ERROR": _F, "EXCEPTION": _F, "CRASH": _F, "FATAL": _F, "KO": _F, "PANIC": _F,
}


def parse_log_ocaml(log: str) -> dict[str, str]:
    """Parse Alcotest/QCheck output and return {full_test_name: status}."""
    results: dict[str, str] = {}
    for raw in log.splitlines():
        if not (m := _OCAML_ENTRY_RE.match(raw.rstrip())):
            continue
        test_name = " ".join(p for p in (m.group("suite").strip(), m.group("index").strip(), m.group("name").strip()) if p)
        status = _OCAML_STATUS_MAP.get(m.group("status"), _E)
        if status == _P:
            results.setdefault(test_name, status)
        else:
            results[test_name] = status
    return results


class _OcamlDuneLogParser:
    running_re = re.compile(r"^Running\[(?P<id>\d+)\]:\s+\((?P<command>.+)\)$")
    output_re = re.compile(r"^Output\[(?P<id>\d+)]:")
    fail_tokens = ("FAIL", "ERROR", "EXCEPTION", "CRASH", "FATAL")
    skip_tokens = ("SKIP", "SKIPPED")

    def __init__(self) -> None:
        self.results: dict[str, str] = {}
        self.run_lookup: dict[int, str] = {}
        self.active_test: str | None = None
        self.seen_output_tests: set[str] = set()

    @staticmethod
    def _extract_test_name(command_segment: str) -> str:
        cmd = command_segment.split("&&")[-1].strip()
        cmd = cmd[5:].strip() if cmd.startswith("exec ") else cmd
        cmd = cmd[2:] if cmd.startswith("./") else cmd
        binary = cmd.split()[0] if cmd.split() else ""
        return binary.rsplit("/", 1)[-1] if binary else ""

    def _update_status(self, name: str, status: str) -> None:
        _update_status_by_precedence(self.results, name, status)

    def handle_line(self, raw_line: str) -> None:
        line = raw_line.strip()
        if not line:
            return
        if m := self.running_re.match(line):
            run_id = int(m.group("id"))
            self.run_lookup[run_id] = self._extract_test_name(m.group("command")) or f"run_{run_id}"
            self.active_test = None
            return
        if m := self.output_re.match(line):
            self.active_test = self.run_lookup.get(int(m.group("id")))
            return
        if not self.active_test:
            return
        self.seen_output_tests.add(self.active_test)
        upper = line.upper()
        if any(tok in upper for tok in self.fail_tokens):
            self._update_status(self.active_test, _F)
        elif any(tok in upper for tok in self.skip_tokens):
            self._update_status(self.active_test, _S)
        elif upper == "OK":
            self._update_status(self.active_test, _P)

    def finalize(self) -> dict[str, str]:
        for name in self.seen_output_tests:
            self.results.setdefault(name, _P)
        return self.results


def parse_log_ocaml_v2(log: str) -> dict[str, str]:
    """Parse dune test logs and return {test_binary: status}."""
    parser = _OcamlDuneLogParser()
    for raw_line in log.splitlines():
        parser.handle_line(raw_line)
    return parser.finalize()


def parse_log_ocaml_v3(log: str) -> dict[str, str]:
    """Parse inline OCaml test output and return {test_case: status}."""
    results: dict[str, str] = {}
    for raw_line in log.splitlines():
        line = raw_line.strip()
        if not line.startswith("[") or not (m := _OCAML3_LINE_RE.match(line)):
            continue
        status = _OCAML3_STATUS_TOKENS.get(m.group("token").upper())
        if status is None:
            continue
        if test_name := re.sub(r"\s+", " ", m.group("body")).strip():
            _update_status_by_precedence(results, test_name, status)
    return results


def parse_log_ocaml_v4(log: str) -> dict[str, str]:
    """Parse ocamlbuild logs and return {test_name: status}."""
    results: dict[str, str] = {}
    for raw in log.splitlines():
        line = ANSI_ESCAPE_RE.sub("", ANSI_COLOR_DELIM_RE.sub(" ", raw)).strip()
        if not line or not (pm := OCAML_STATUS_PREFIX_RE.match(line)):
            continue
        status_token, remainder = pm.group(1), pm.group(2).strip()
        if not remainder:
            continue
        parts = re.split(r"\s{2,}", remainder, maxsplit=1)
        name = parts[0].strip() if parts else ""
        if not name:
            tokens = remainder.split()
            name = tokens[0] if tokens else ""
        if name and status_token in TestStatus.__members__:
            _update_status_by_precedence(results, name, TestStatus[status_token].value)
    return results


# --- Aliases & dispatch tables -------------------------------------------------------------------------------

parse_log_astroid = parse_log_pytest
parse_log_flask = parse_log_pytest
parse_log_marshmallow = parse_log_pytest
parse_log_pvlib = parse_log_pytest
parse_log_pyvista = parse_log_pytest
parse_log_sqlfluff = parse_log_pytest
parse_log_xarray = parse_log_pytest
parse_log_pydantic = parse_log_pytest
parse_log_dvc = parse_log_pytest

parse_log_pydicom = parse_log_pytest_options
parse_log_requests = parse_log_pytest_options
parse_log_pylint = parse_log_pytest_options

parse_log_astropy = parse_log_pytest_v2
parse_log_scikit = parse_log_pytest_v2
parse_log_sphinx = parse_log_pytest_v2

parse_lua_nvim = parse_lue_nvim
parse_log_lua_nvim = parse_lue_nvim
parse_log_java_mvn = parse_java_mvn
parse_log_java_mvn_v2 = parse_java_mvn_v2
parse_log_r_junit = parse_logs_r_junit
parse_log_kotlin_junit = parse_logs_kotlin_junit
parse_log_ocaml_v5 = parse_log_ocaml_v4

MAP_REPO_TO_PARSER = defaultdict(
    lambda: parse_log_pytest,
    {
        "astropy/astropy": parse_log_astropy,
        "django/django": parse_log_django,
        "marshmallow-code/marshmallow": parse_log_marshmallow,
        "matplotlib/matplotlib": parse_log_matplotlib,
        "mwaskom/seaborn": parse_log_seaborn,
        "pallets/flask": parse_log_flask,
        "psf/requests": parse_log_requests,
        "pvlib/pvlib-python": parse_log_pvlib,
        "pydata/xarray": parse_log_xarray,
        "pydicom/pydicom": parse_log_pydicom,
        "pylint-dev/astroid": parse_log_astroid,
        "pylint-dev/pylint": parse_log_pylint,
        "pytest-dev/pytest": parse_log_pytest,
        "pyvista/pyvista": parse_log_pyvista,
        "scikit-learn/scikit-learn": parse_log_scikit,
        "sqlfluff/sqlfluff": parse_log_sqlfluff,
        "sphinx-doc/sphinx": parse_log_sphinx,
        "sympy/sympy": parse_log_sympy,
        "pydantic/pydantic": parse_log_pydantic,
        "iterative/dvc": parse_log_dvc,
    },
)

_REGISTERED_PARSER_NAMES = (
    "parse_log_pytest", "parse_log_pytest_options", "parse_log_pytest_v2", "parse_log_pytest_nebo",
    "parse_combined_test_reports", "parse_log_gotest", "parse_log_redis", "parse_log_jq", "parse_log_doctest",
    "parse_log_micropython_test", "parse_log_googletest", "parse_log_minitest", "parse_log_cucumber",
    "parse_log_ruby_unit", "parse_log_rspec_transformed_json", "parse_log_cargo", "parse_log_phpunit",
    "parse_log_maven", "parse_log_ant", "parse_log_gradle_custom", "parse_log_calypso", "parse_log_chart_js",
    "parse_log_marked", "parse_log_p5js", "parse_log_react_pdf", "parse_log_jest", "parse_log_jest_json",
    "parse_log_vitest", "parse_log_karma", "parse_log_tap", "parse_log_elixir", "parse_log_ruby_v1",
    "parse_log_cpp", "parse_log_cpp_v2", "parse_log_cpp_v3", "parse_log_cpp_v4", "parse_lue_nvim",
    "parse_lua_nvim", "parse_log_lua_nvim", "parse_java_mvn", "parse_log_java_mvn", "parse_java_mvn_v2",
    "parse_log_java_mvn_v2", "parse_log_php_v1", "parse_log_ruby_v2", "parse_log_haskell",
    "parse_log_haskell_v2", "parse_log_js", "parse_log_js_2", "parse_log_js_3", "parse_log_js_4",
    "parse_log_gradlew_v1", "parse_log_julia", "parse_log_npx", "parse_log_r", "parse_log_r_v2",
    "parse_log_lein", "parse_log_dart", "parse_log_dart_v2", "parse_log_dart_v3", "parse_log_scala",
    "parse_log_scala_v2", "parse_log_scala_v3", "parse_log_ocaml", "parse_log_ocaml_v2", "parse_log_ocaml_v3",
    "parse_log_ocaml_v4", "parse_log_ocaml_v5", "parse_log_sbt", "parse_log_junit", "parse_logs_r_junit",
    "parse_logs_kotlin_junit", "parse_log_r_junit", "parse_log_kotlin_junit", "parse_log_swift",
    "parse_log_csharp",
)

NAME_TO_PARSER = {name: globals()[name] for name in _REGISTERED_PARSER_NAMES}

# Timing suffixes/infixes stripped from both parsed and expected test names
# (ported from SWE-rebench/SWE-rebench-V2 scripts/eval.py).
_TIMING_NORMALIZE_RES = (
    re.compile(r"\s*\[\s*\d+(?:\.\d+)?\s*(?:ms|s)\s*\]\s*$", re.IGNORECASE),
    re.compile(r"\s+in\s+\d+(?:\.\d+)?\s+(?:msec|sec)\b", re.IGNORECASE),
    re.compile(r"\s*\(\s*\d+(?:\.\d+)?\s*(?:ms|s)\s*\)\s*$", re.IGNORECASE),
)


def normalize_test_name(name: str) -> str:
    """Strip known timing suffixes/infixes from a test identifier."""
    for pattern in _TIMING_NORMALIZE_RES:
        name = pattern.sub("", name)
    return name.strip()
