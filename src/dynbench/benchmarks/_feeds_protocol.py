"""Protocol leak-gate, n-gram overlap index, schema skeleton, and protocol spec builder."""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any, Iterable

try:
    from . import _feeds_common as _c
except ImportError:
    import sys as _sys

    _c = _sys.modules["dynbench_benchmarks__feeds_common"]

REPO_ROOT = _c.REPO_ROOT
DOCKER_TASK_KINDS = _c.DOCKER_TASK_KINDS
_clip = _c._clip
_public_model_label = _c._public_model_label
board = _c.board
ledgers = _c.ledgers


PROTOCOL_MAX_BYTES = 4096

PROTOCOL_OVERLAP_N = 12

GRADER_DOCS: dict[str, dict[str, str]] = {
    "zh": {
        "judge": "LLM 裁判依据固定提示模板对模型输出与参考标准进行语义一致或通过判定。",
        "rubric-judge": "LLM 裁判按逐条细则清单逐项打分，汇总得分达到阈值即通过。",
        "choice": "将提取的选项字母或标签与参考选项做规范化匹配。",
        "exact": "对提取的最终答案与标准答案进行规范化精确字符串比对。",
        "number": "解析数值答案并在设定绝对或相对容差范围内与参考值比对。",
        "expr": "对数学表达式做符号化简与等价性判定。",
        "program": "在隔离沙箱中编译并执行候选代码，针对全部隐藏测试点断言通过。",
        "script": "运行基准自研评分脚本在无网容器内校验候选输出或产物。",
        "env-state": "在任务结束后直接断言隔离容器或沙箱环境的最终状态。",
        "kernel-opt": "编译候选核函数，先校验与参考实现的数值等价，再在目标硬件计时验证加速比。",
        "bbox": "将模型输出的边界框或坐标点与标注框计算 IoU 或中心命中判定。",
        "grid": "对二维网格数组与目标网格逐格执行精确矩阵比对。",
        "similarity": "计算候选文本与参考文本的规范化相似度指标并与阈值比较。",
        "set-f1": "将答案拆分为集合计算精确率、召回率与 F1，达到阈值即通过。",
        "ranking": "对模型输出的排序列表计算 nDCG@k 等相关性排序指标并与阈值比对。",
        "bbeh": "按官方 BBEH 评测脚本规范化答案格式并进行等价比对。",
        "all": "组合多项子评分器，要求全部子项同时满足才判定通过。",
        "mcq": "抽取模型最终选择的选项字母并与参考答案精确匹配。",
        "mcq-image": "多模态单选评测，抽取选项字母并与标准答案比对。",
        "math-expr": "解析并化简数学表达式，与参考解执行符号等价检查。",
        "code": "在隔离容器内对候选代码执行隐藏单元测试套件，全部通过才算成功。",
        "judge-qa": "使用指定裁判角色模型依据评分准则评估开放式回答。",
        "instruction-following": "使用确定性程序校验器逐条检查可验证格式与内容约束。",
        "repo-patch": "在固定提交的代码仓库容器内应用候选补丁并运行回归测试集。",
        "swe-patch": "在官方固定镜像内应用 Git 补丁，验证 FAIL_TO_PASS 与 PASS_TO_PASS 测试全过。",
        "terminal": "在隔离终端容器内执行任务结束后的校验脚本检查环境状态。",
        "harbor": "按 Harbor 任务规范在无网容器内运行独立测试脚本并解析退出码。",
        "desktop": "在隔离桌面环境或虚拟机内执行官方评估钩子断言应用与文件系统终态。",
        "featurebench": "在目标代码库容器内应用实现补丁并运行功能验收与回归测试。",
        "livecve": "在漏洞复现容器内应用修复补丁，验证漏洞不可再触发且功能测试通过。",
        "phibench": "在受控构建容器内编译项目并运行官方验证测试套。",
        "webarena": "在离线 Web 沙箱内通过 DOM、URL 与后端状态断言校验任务完成度。",
    },
    "en": {
        "judge": "An LLM judge evaluates the model output against the reference using a pinned prompt template.",
        "rubric-judge": "An LLM judge scores each rubric item independently and passes when the aggregate reaches the threshold.",
        "choice": "Normalizes the extracted option letter or label and compares it against the reference choice.",
        "exact": "Compares the normalized extracted final answer against the reference by exact string match.",
        "number": "Parses the numeric answer and checks agreement within configured absolute or relative tolerances.",
        "expr": "Checks symbolic equivalence of mathematical expressions against the reference.",
        "program": "Compiles and executes candidate code inside an isolated sandbox against all hidden test cases.",
        "script": "Runs a pinned benchmark grading script inside a networkless container to verify outputs or artifacts.",
        "env-state": "Inspects and asserts the final container or sandbox environment state after execution.",
        "kernel-opt": "Compiles the candidate kernel, checks numerical equivalence against the reference, and times speedup.",
        "bbox": "Scores predicted bounding boxes or coordinates against ground-truth regions via IoU or containment.",
        "grid": "Performs exact cell-by-cell comparison between predicted and target 2D grids.",
        "similarity": "Computes normalized text similarity against the reference and compares with the pass threshold.",
        "set-f1": "Computes set-level precision, recall, and F1 over extracted items against the pass threshold.",
        "ranking": "Scores ranked candidate item lists via relevance ranking metrics such as nDCG@k against a threshold.",
        "bbeh": "Normalizes and grades answers using rules aligned to the official BBEH evaluator.",
        "all": "Combines multiple sub-graders and requires every sub-grader to pass.",
        "mcq": "Extracts the selected multiple-choice option letter and checks exact match against the reference.",
        "mcq-image": "Multimodal multiple-choice grading comparing the extracted option letter against the reference.",
        "math-expr": "Parses and simplifies the mathematical expression for symbolic equivalence with the reference.",
        "code": "Runs hidden unit tests against the candidate code inside an isolated container.",
        "judge-qa": "Evaluates open-ended answers using the configured judge role model and rubric.",
        "instruction-following": "Deterministically verifies each programmatic formatting and constraint check.",
        "repo-patch": "Applies the candidate patch inside a pinned repository container and runs regression tests.",
        "swe-patch": "Applies the Git patch in a pinned task image and verifies FAIL_TO_PASS and PASS_TO_PASS tests.",
        "terminal": "Runs post-task verification scripts inside the isolated terminal container to check final state.",
        "harbor": "Runs independent Harbor verification tests inside a networkless container and checks exit status.",
        "desktop": "Executes official evaluator hooks inside the isolated desktop environment to assert final state.",
        "featurebench": "Applies the feature patch in the target repository container and runs acceptance and regression tests.",
        "livecve": "Applies the security patch in a reproduction container and verifies the exploit is blocked while tests pass.",
        "phibench": "Builds the target project inside a pinned container and runs the official verification suite.",
        "webarena": "Evaluates task completion inside an offline web sandbox via DOM, URL, and backend state assertions.",
    },
}

INTERACTION_DOCS: dict[str, dict[str, str]] = {
    "zh": {
        "single": "单轮直答协议，模型接收格式化输入后一次性返回完整回答。",
        "chat": "多轮对话协议，按预设轮次或环境反馈交替推进上下文对话。",
        "tools": "多轮工具调用协议，模型在限定步数内调用声明的工具并与隔离环境交互。",
        "agent": "自主 Agent 容器循环，模型或外部 Harness 在隔离工作区内多步执行命令与编辑文件。",
        "mcq": "单轮多选问答协议，输出单个选项字母。",
        "mcq-image": "单轮图文多选问答协议，随题面附带固定视觉输入。",
        "math-expr": "单轮数学推理协议，返回最终表达式。",
        "code": "单轮代码生成协议，输出待测源代码。",
        "judge-qa": "单轮开放问答协议，由裁判模型核验作答。",
        "instruction-following": "单轮指令遵循协议，输出满足全部显式约束的文本。",
        "repo-patch": "容器化代码仓库修复循环，产出统一 Diff 补丁。",
        "swe-patch": "容器化软件工程修复循环，支持原生或外部 Coding Agent Harness 注入。",
        "terminal": "隔离终端多步命令行操作循环，支持外部 Harness 注入。",
        "harbor": "Harbor 标准容器任务循环，在隔离工作区内多步完成任务。",
        "desktop": "隔离桌面多步 GUI 交互循环，接收屏幕观测并执行键鼠动作。",
        "featurebench": "代码库特性开发容器循环，在多步工具交互后提交补丁。",
        "livecve": "安全漏洞定位与修复容器循环，在隔离环境内验证补丁。",
        "phibench": "工程构建与代码修复容器循环。",
        "webarena": "离线浏览器多步网页交互循环。",
    },
    "en": {
        "single": "Single-turn direct generation: the model receives the formatted prompt and returns one complete reply.",
        "chat": "Multi-turn conversation protocol advancing dialogue over structured turns or feedback.",
        "tools": "Multi-turn tool-calling loop where the model invokes declared tools inside an isolated environment.",
        "agent": "Autonomous agent container loop where the model or injected harness executes commands and edits files.",
        "mcq": "Single-turn multiple-choice QA returning a single option letter.",
        "mcq-image": "Single-turn vision-language multiple-choice QA with pinned image inputs.",
        "math-expr": "Single-turn mathematical reasoning returning a final expression.",
        "code": "Single-turn code generation returning candidate source code.",
        "judge-qa": "Single-turn open-ended QA scored by a judge model.",
        "instruction-following": "Single-turn instruction following checked against explicit constraints.",
        "repo-patch": "Containerized repository repair loop producing a unified diff patch.",
        "swe-patch": "Containerized software engineering loop supporting native or external coding-agent harnesses.",
        "terminal": "Isolated multi-step terminal command loop supporting external harness injection.",
        "harbor": "Standard Harbor container task loop executed inside an isolated workspace.",
        "desktop": "Isolated desktop multi-step GUI loop observing screenshots and issuing keyboard/mouse actions.",
        "featurebench": "Repository feature implementation loop producing a verified patch.",
        "livecve": "Containerized vulnerability diagnosis and patch verification loop.",
        "phibench": "Containerized engineering build and fix loop.",
        "webarena": "Offline browser multi-step web interaction loop.",
    },
}

EXTRACT_DOCS: dict[str, dict[str, str]] = {
    "zh": {
        "whole": "保留模型完整输出作为判分输入。",
        "final-line": "抽取回答末尾带 FINAL 标记或最后一行作为最终答案。",
        "last-line": "取模型输出的最后一行非空文本作为最终答案。",
        "code": "从指定语言围栏代码块中提取候选源代码。",
        "boxed": "抽取 LaTeX \\boxed{...} 中的最终答案表达式。",
        "json-field": "解析 JSON 输出并读取指定字段值。",
        "regex": "按声明的正则表达式匹配提取答案片段。",
        "patch": "提取统一 Git Diff 补丁并在容器内应用。",
        "env-state": "无需文本抽取，直接检查沙箱或容器终态。",
    },
    "en": {
        "whole": "Passes the full model response directly to the grader.",
        "final-line": "Extracts the FINAL-prefixed or final line from the response.",
        "last-line": "Extracts the last non-empty line of the response.",
        "code": "Extracts candidate source code from the fenced code block.",
        "boxed": "Extracts the final expression inside LaTeX \\boxed{...}.",
        "json-field": "Parses JSON output and extracts the configured field.",
        "regex": "Extracts the answer span matching the configured regular expression.",
        "patch": "Extracts the unified Git diff patch to apply in the workspace.",
        "env-state": "No text extraction; grades the final sandbox or container state directly.",
    },
}

_PROTOCOL_LEAK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("local home path", re.compile(r"/home/|/Users/|~/dev")),
    ("IPv4 address", re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")),
    ("proxy port", re.compile(r'(?<!"):18080\b')),
    ("API key", re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}|api[_-]?key\s*[=:]\s*['\"]?(?=[\w-]*\d)[\w-]{20,}", re.I)),
    ("HF token", re.compile(r"\bhf_[A-Za-z0-9]{16,}")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")),
    ("AWS/Google key", re.compile(r"\bAKIA[0-9A-Z]{16}\b|\bAIza[0-9A-Za-z_-]{30,}")),
    ("Bearer/JWT token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}|\beyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}")),
    ("account balance", re.compile(r"balance_cny|余额")),
    ("canary token", re.compile(r"DYNBENCH_CANARY_[A-Za-z0-9_-]+")),
)

_PLACEHOLDER_RE = re.compile(r"(?<!\{)\{([A-Za-z_][A-Za-z0-9_.-]*)\}(?!\})")

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]")

_CANARY_RE = re.compile(r"DYNBENCH_CANARY_[A-Za-z0-9_-]+")

_HEX_RUN_RE = re.compile(r"[0-9a-fA-F]{8,}")

_DIGIT_RUN_RE = re.compile(r"\d+")

STANDARD_PLACEHOLDERS = frozenset({
    "question", "input", "prompt", "instruction", "description", "problem", "options", "choices",
    "context", "query", "text", "system_inst", "title", "domain", "category", "level", "code",
    "reference_code", "task", "target", "predicted_answer", "correct_answer", "answer", "response",
    "rubric", "rubric_count", "criteria", "criteria_section", "solution", "grading_rules",
    "grading_guidelines", "conversation", "trajectory", "transcript", "reference", "output",
})

_RH_MASK = (1 << 64) - 1

_RH_BASE = 0x9E3779B97F4A7C15

def _protocol_leak_scan(text: str) -> list[str]:
    return [name for name, pat in _PROTOCOL_LEAK_PATTERNS if pat.search(text)]

def _token_hashes(text: str) -> list[int]:
    tokens = _TOKEN_RE.findall(text.lower())
    out: list[int] = []
    for tok in tokens:
        h = int.from_bytes(hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest(), "little")
        out.append(h)
    return out

def _rolling_ngram_hashes(tok_hashes: list[int], n: int = PROTOCOL_OVERLAP_N) -> list[int]:
    """O(len(tok_hashes)) 64-bit Rabin–Karp rolling hash over n-token windows."""
    if n <= 0 or len(tok_hashes) < n:
        return []
    pow_n = pow(_RH_BASE, n, 1 << 64)
    h = 0
    for i in range(n):
        h = (h * _RH_BASE + tok_hashes[i]) & _RH_MASK
    out = [h]
    for i in range(n, len(tok_hashes)):
        h = (h * _RH_BASE + tok_hashes[i] - tok_hashes[i - n] * pow_n) & _RH_MASK
        out.append(h)
    return out

def build_token_ngram_index(strings: Iterable[str], n: int = PROTOCOL_OVERLAP_N) -> set[int]:
    """Build a set of rolling n-token window hashes across ``strings`` in O(total_tokens) time."""
    idx: set[int] = set()
    for s in strings:
        if not isinstance(s, str) or len(s) < n:
            continue
        th = _token_hashes(s)
        if len(th) >= n:
            idx.update(_rolling_ngram_hashes(th, n))
    return idx

def has_token_overlap(
    text: str,
    payload_strings: Iterable[str] | set[int],
    *,
    n: int = PROTOCOL_OVERLAP_N,
) -> bool:
    """True when ``text`` shares any n-token window with ``payload_strings`` (G3(c))."""
    if not text or not payload_strings:
        return False
    th = _token_hashes(text)
    if len(th) < n:
        return False
    windows = _rolling_ngram_hashes(th, n)
    index = payload_strings if isinstance(payload_strings, set) else build_token_ngram_index(payload_strings, n=n)
    if not index:
        return False
    return any(w in index for w in windows)

def _collect_string_values(obj: Any, out: list[str], *, depth: int = 0) -> None:
    if depth > 8:
        return
    if isinstance(obj, str):
        if obj:
            out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            _collect_string_values(v, out, depth=depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            _collect_string_values(item, out, depth=depth + 1)

def _iter_task_strings(tasks_path: Path | None) -> tuple[list[str], set[str]]:
    """Collect payload/reference string values and top-level payload keys from a local ``tasks.jsonl``."""
    if tasks_path is None or not Path(tasks_path).is_file():
        return [], set()
    strings: list[str] = []
    payload_keys: set[str] = set()
    try:
        with Path(tasks_path).open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                payload = row.get("payload")
                if isinstance(payload, dict):
                    payload_keys.update(str(k) for k in payload.keys())
                _collect_string_values(payload, strings)
                _collect_string_values(row.get("reference"), strings)
    except OSError:
        return [], set()
    return strings, payload_keys

def protocol_text_gate(
    text: str,
    payload_strings: Iterable[str] | set[int],
    *,
    allowed_placeholders: Iterable[str] | None = None,
    repo_path: str | None = None,
    local_available: bool = True,
    leak_scan: Any = None,
) -> dict[str, Any]:
    """G3 anti-leak gate for input and judge templates.

    Allows displaying ``text`` ONLY if:
      (a) UTF-8 byte length <= 4 KB;
      (b) passes leak scanning;
      (c) local ``tasks.jsonl`` is available and has ZERO 12-token rolling-hash overlap;
      (d) every ``{placeholder}`` is in ``allowed_placeholders`` or ``STANDARD_PLACEHOLDERS``.
    Otherwise returns ``shown=False`` with ``sha256`` and ``repo_path`` only.
    """
    raw = str(text or "")
    encoded = raw.encode("utf-8")
    digest_hex = hashlib.sha256(encoded).hexdigest()
    placeholders = sorted(set(_PLACEHOLDER_RE.findall(raw)))

    def reject(reason: str) -> dict[str, Any]:
        return {
            "sha256": digest_hex,
            "repo_path": repo_path,
            "shown": False,
            "text": None,
            "reason": reason,
            "placeholders": placeholders,
        }

    if len(encoded) > PROTOCOL_MAX_BYTES:
        return reject("too_long")
    scanner = leak_scan if callable(leak_scan) else _protocol_leak_scan
    if scanner(raw) or _protocol_leak_scan(raw):
        return reject("leak_scan")
    if not local_available:
        return reject("not_local")
    if has_token_overlap(raw, payload_strings, n=PROTOCOL_OVERLAP_N):
        return reject("payload_overlap")
    if allowed_placeholders is not None:
        allowed = set(allowed_placeholders) | STANDARD_PLACEHOLDERS
        if any(ph not in allowed and ph.split(".")[0] not in allowed for ph in placeholders):
            return reject("unknown_placeholder")
    return {
        "sha256": digest_hex,
        "repo_path": repo_path,
        "shown": True,
        "text": raw,
        "reason": "ok",
        "placeholders": placeholders,
    }

_LEN_BUCKET_ORDER = ("0", "1–64", "64–256", "256–1k", "1k–4k", "4k+")

def _len_bucket(s: str) -> str:
    n = len(s)
    if n == 0:
        return "0"
    if n <= 64:
        return "1–64"
    if n <= 256:
        return "64–256"
    if n <= 1024:
        return "256–1k"
    if n <= 4096:
        return "1k–4k"
    return "4k+"

def _pointer_kind(s: str) -> str | None:
    low = s.strip().lower()
    if low.startswith("hf://"):
        return "hf"
    if low.startswith("git+https://github.com") or "github.com/" in low[:40]:
        return "github"
    if low.startswith("http://") or low.startswith("https://"):
        return "http"
    if low.startswith("file:"):
        return "file"
    return None

def _json_type(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "bool"
    if isinstance(val, (int, float)):
        return "number"
    if isinstance(val, str):
        return "string"
    if isinstance(val, list):
        return "array"
    if isinstance(val, dict):
        return "object"
    return "string"

def _mask_task_id(tid: str) -> str:
    s = _CANARY_RE.sub("<id>", tid)
    s = _HEX_RUN_RE.sub("<hex>", s)
    s = _DIGIT_RUN_RE.sub("<n>", s)
    return s

def _infer_task_id_pattern(task_ids: list[str]) -> str:
    if not task_ids:
        return "<id>"
    masked = [_mask_task_id(t) for t in task_ids if t]
    if not masked:
        return "<id>"
    counts = Counter(masked)
    top, top_n = counts.most_common(1)[0]
    if top_n * 2 >= len(masked) and len(top) <= 64:
        return top
    # Compute common prefix across masked IDs
    prefix = masked[0]
    for m in masked[1:]:
        i = 0
        limit = min(len(prefix), len(m))
        while i < limit and prefix[i] == m[i]:
            i += 1
        prefix = prefix[:i]
        if not prefix:
            break
    # Trim trailing partial token cleanly at separator if possible
    for sep in (":", "/", "-", "_"):
        idx = prefix.rfind(sep)
        if idx >= 0 and idx + 1 >= len(prefix) // 2:
            prefix = prefix[: idx + 1]
            break
    pattern = (prefix + "<id>") if prefix else "<id>"
    return pattern[:64]

_KEEP_NUMBERED_SUFFIX_RE = re.compile(r"(?:^|_)(?:sha256|sha512|sha384|sha1|md5|base64|b64|utf8|v\d+)$", re.I)

def _normalize_skeleton_key(key: str) -> str:
    """Collapse numbered dynamic asset keys (e.g. doc0..doc23 -> doc<n>) and scrub canaries."""
    clean = _CANARY_RE.sub("<key>", str(key))
    if _KEEP_NUMBERED_SUFFIX_RE.search(clean):
        return clean[:48]
    if re.fullmatch(r"[A-Za-z_]+\d+", clean):
        return re.sub(r"\d+$", "<n>", clean)
    return clean[:48]

def schema_skeleton(tasks_path: Path | None, *, sample: int = 50) -> dict[str, Any] | None:
    """G1 pointer-only structural skeleton of a local ``tasks.jsonl``.

    Emits ONLY ``{path, type, len_bucket, pointer}`` and regex-masked ``task_id_pattern``.
    Never emits any payload or reference value; ``reference`` is always collapsed to ``redacted: True``.
    """
    if tasks_path is None or not Path(tasks_path).is_file():
        return None
    rows: list[dict[str, Any]] = []
    try:
        with Path(tasks_path).open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    rows.append(obj)
                    if len(rows) >= sample:
                        break
    except OSError:
        return None
    if not rows:
        return None

    task_ids = [str(r.get("task_id") or "") for r in rows if r.get("task_id")]
    field_stats: dict[str, dict[str, Any]] = {}
    max_fields = 48

    def record(path: str, val: Any, *, depth: int = 0) -> None:
        jtype = _json_type(val)
        if path not in field_stats and len(field_stats) >= max_fields:
            return
        if jtype == "object" and isinstance(val, dict) and val and depth < 3:
            for k in sorted(val.keys()):
                nk = _normalize_skeleton_key(k)
                record(f"{path}.{nk}", val[k], depth=depth + 1)
            return
        entry = field_stats.setdefault(path, {"types": Counter(), "len_idx": -1, "pointer": None})
        entry["types"][jtype] += 1
        if jtype == "string" and isinstance(val, str):
            b = _len_bucket(val)
            bidx = _LEN_BUCKET_ORDER.index(b)
            if bidx > entry["len_idx"]:
                entry["len_idx"] = bidx
            ptr = _pointer_kind(val)
            if ptr and entry["pointer"] is None:
                entry["pointer"] = ptr

    ref_types: Counter[str] = Counter()
    for r in rows:
        payload = r.get("payload")
        if isinstance(payload, dict):
            record("payload", payload, depth=0)
        elif payload is not None:
            record("payload", payload, depth=3)
        if "reference" in r and r["reference"] is not None:
            ref_types[_json_type(r["reference"])] += 1

    fields_out: list[dict[str, Any]] = []
    for path in sorted(field_stats.keys()):
        st = field_stats[path]
        dom_type = st["types"].most_common(1)[0][0]
        fobj: dict[str, Any] = {"path": path, "type": dom_type}
        if dom_type == "string" and st["len_idx"] >= 0:
            fobj["len_bucket"] = _LEN_BUCKET_ORDER[st["len_idx"]]
        if st["pointer"]:
            fobj["pointer"] = st["pointer"]
        fields_out.append(fobj)

    if ref_types:
        fields_out.append({
            "path": "reference",
            "type": ref_types.most_common(1)[0][0],
            "redacted": True,
        })

    return {
        "task_id_pattern": _infer_task_id_pattern(task_ids),
        "rows_sampled": len(rows),
        "fields": fields_out,
    }

def _resolve_template_source(spec: Any, root: Path, default_repo_path: str | None = None) -> tuple[str | None, str | None]:
    """Return ``(template_text, repo_path)`` for an inline string or ``{"source": "file:..."}`` spec."""
    if isinstance(spec, str):
        return spec, default_repo_path
    if isinstance(spec, dict):
        src = spec.get("source")
        if isinstance(src, str) and src.startswith("file:"):
            rel = src[5:].lstrip("/")
            fp = (root / rel).resolve()
            try:
                if fp.is_relative_to(root.resolve()) and fp.is_file():
                    return fp.read_text(encoding="utf-8", errors="replace"), rel
            except OSError:
                return None, rel
            return None, rel
    return None, default_repo_path

def _field_source_kind(fspec: Any) -> str:
    if isinstance(fspec, str):
        if fspec.startswith("asset:"):
            return "asset"
        if fspec.startswith("payload"):
            return "payload"
        return "constant"
    if isinstance(fspec, dict):
        if "asset" in fspec:
            return "asset"
        if "constant" in fspec or "value" in fspec:
            return "constant"
        if any(str(v).startswith("payload") for v in fspec.values() if isinstance(v, str)):
            return "payload"
        return "derived"
    return "derived"

def _doc_pair(table: dict[str, dict[str, str]], key: str, fallback_key: str | None = None) -> dict[str, str]:
    zh_map, en_map = table["zh"], table["en"]
    if key in zh_map:
        return {"zh": zh_map[key], "en": en_map[key]}
    if fallback_key and fallback_key in zh_map:
        return {"zh": zh_map[fallback_key], "en": en_map[fallback_key]}
    return {"zh": f"{key} 协议", "en": f"{key} protocol"}

def _scalar_grader_params(grader: dict, *, leak_scan: Any = None) -> dict[str, Any]:
    """Extract only scalar parameters of a grader spec (no templates, scripts, or raw paths)."""
    skip = {"type", "template", "fields", "script", "image", "verdict", "subgraders", "graders"}
    scanner = leak_scan if callable(leak_scan) else _protocol_leak_scan
    out: dict[str, Any] = {}
    for k, v in grader.items():
        if k in skip or k in ledgers.FORBIDDEN_PAYLOAD_KEYS:
            continue
        if isinstance(v, bool):
            out[k] = v
        elif isinstance(v, (int, float)):
            out[k] = v
        elif isinstance(v, str):
            clipped = _clip(v, 120)
            if clipped and not scanner(clipped) and not _protocol_leak_scan(clipped):
                out[k] = clipped
    verdict = grader.get("verdict")
    if isinstance(verdict, dict):
        for vk in ("format", "field", "mode", "threshold"):
            vv = verdict.get(vk)
            if isinstance(vv, (str, int, float, bool)):
                val = _clip(vv, 80) if isinstance(vv, str) else vv
                if not isinstance(val, str) or (not scanner(val) and not _protocol_leak_scan(val)):
                    out[f"verdict.{vk}"] = val
        for vk in ("pass", "fail"):
            vv = verdict.get(vk)
            if isinstance(vv, list) and vv and all(isinstance(x, str) for x in vv):
                joined = ", ".join(vv[:6])
                if not scanner(joined) and not _protocol_leak_scan(joined):
                    out[f"verdict.{vk}"] = _clip(joined, 80)
    return out

def build_protocol(
    raw_entry: dict[str, Any],
    cert_record: dict[str, Any] | None,
    source_json: dict[str, Any] | None,
    tasks_path: Path | None,
    license_class: str,
    *,
    root: Path | None = None,
    leak_scan: Any = None,
    errata_recs: list[dict[str, Any]] | None = None,
    payload_index: set[int] | None = None,
    payload_keys: set[str] | None = None,
    local_available: bool | None = None,
) -> dict[str, Any]:
    """Build one ``ProtocolSpec`` (QA / Prompt Protocol & Judging Rules) with G1 & G3 anti-leak gates."""
    base = Path(root if root is not None else REPO_ROOT)
    cid = str(raw_entry.get("benchmark_id") or "")
    task_kind = str(raw_entry.get("task_kind") or "composed")
    comp = raw_entry.get("composition") if isinstance(raw_entry.get("composition"), dict) else {}
    inp = comp.get("inputs") if isinstance(comp.get("inputs"), dict) else {}
    inter = comp.get("interaction") if isinstance(comp.get("interaction"), dict) else {}
    ans = comp.get("answer") if isinstance(comp.get("answer"), dict) else {}
    grd = comp.get("grader") if isinstance(comp.get("grader"), dict) else {}
    entry_repo_path = f"configs/benchmarks/entries/{cid}.json" if cid else None

    # Local tasks availability & overlap index
    tpath = Path(tasks_path) if tasks_path is not None else None
    is_local = local_available if local_available is not None else bool(tpath is not None and tpath.is_file())
    if payload_index is None or payload_keys is None:
        strings, pkeys = _iter_task_strings(tpath) if is_local else ([], set())
        pindex = build_token_ngram_index(strings) if payload_index is None else payload_index
        pkeys_final = pkeys if payload_keys is None else payload_keys
    else:
        pindex = payload_index
        pkeys_final = payload_keys

    # Modalities
    mods: list[str] = []
    req_model = (raw_entry.get("requires") or {}).get("model") or []
    for m in ("text", "image", "video", "audio"):
        if m in req_model:
            mods.append(m)
    if inp.get("images") and "image" not in mods:
        mods.append("image")
    if inp.get("video") and "video" not in mods:
        mods.append("video")
    if inp.get("audio") and "audio" not in mods:
        mods.append("audio")
    if task_kind in ("mcq-image", "desktop") and "image" not in mods:
        mods.append("image")
    if not mods:
        mods = ["text"]

    # Interaction
    itype = str(inter.get("type") or (task_kind if task_kind != "composed" else "single"))
    interaction_block: dict[str, Any] = {
        "type": itype,
        "doc": _doc_pair(INTERACTION_DOCS, itype, task_kind),
    }
    max_turns = inter.get("max_turns") or inter.get("max_steps")
    if isinstance(max_turns, int) and max_turns > 0:
        interaction_block["max_turns"] = max_turns
    if isinstance(inter.get("tools"), list) and inter["tools"]:
        interaction_block["tools"] = [str(t) for t in inter["tools"][:20]]

    # Fields metadata (name + source only, never values)
    fields_raw = inp.get("fields") if isinstance(inp.get("fields"), dict) else {}
    fields_meta = [
        {"name": str(k), "source": _field_source_kind(v)}
        for k, v in sorted(fields_raw.items())
    ]

    # Input template (G3 gated)
    tpl_text, tpl_repo = _resolve_template_source(inp.get("template"), base, entry_repo_path)
    allowed_input_ph = set(fields_raw.keys()) | pkeys_final
    template_gated = (
        protocol_text_gate(
            tpl_text,
            pindex,
            allowed_placeholders=allowed_input_ph,
            repo_path=tpl_repo,
            local_available=is_local,
            leak_scan=leak_scan,
        )
        if tpl_text is not None
        else None
    )

    # Answer extraction
    if comp:
        extract_kind = str(ans.get("extract") or ("env-state" if grd.get("type") == "env-state" else "whole"))
        extract_pat = ans.get("fence") or ans.get("field") or ans.get("pattern")
    else:
        extract_kind = (
            "patch"
            if task_kind in ("repo-patch", "swe-patch", "featurebench", "livecve")
            else ("env-state" if task_kind in ("desktop", "terminal", "harbor", "webarena", "phibench") else "whole")
        )
        extract_pat = None
    answer_block: dict[str, Any] = {
        "extract": extract_kind,
        "pattern": str(extract_pat) if extract_pat else None,
        "doc": _doc_pair(EXTRACT_DOCS, extract_kind),
    }

    # Resource / sandbox budgets
    host_needs = list(raw_entry.get("host_needs") or [])
    budgets: dict[str, Any] = {}
    max_tok = raw_entry.get("max_output_tokens") or grd.get("max_tokens")
    if isinstance(max_tok, int) and max_tok > 0:
        budgets["max_output_tokens"] = max_tok
    timeout_s = inter.get("timeout") or grd.get("timeout") or grd.get("time_limit") or raw_entry.get("timeout_s")
    if isinstance(timeout_s, (int, float)) and timeout_s > 0:
        budgets["timeout_s"] = int(timeout_s)
    mem_mb = inter.get("memory_mb") or grd.get("memory_mb")
    if isinstance(mem_mb, (int, float)) and mem_mb > 0:
        budgets["memory"] = f"{int(mem_mb) // 1024} GB" if mem_mb >= 1024 and int(mem_mb) % 1024 == 0 else f"{int(mem_mb)} MB"
    tmpfs_mb = inter.get("tmpfs_mb")
    if isinstance(tmpfs_mb, (int, float)) and tmpfs_mb > 0:
        budgets["tmpfs_mb"] = int(tmpfs_mb)
    if "docker" in host_needs or task_kind in DOCKER_TASK_KINDS or inter.get("image") or grd.get("image"):
        budgets["network"] = "none"
    if "gpu" in host_needs or grd.get("type") == "kernel-opt":
        budgets["gpu"] = True
    if host_needs:
        budgets["host_needs"] = [str(h) for h in host_needs]

    # Grader & judge template (G3 gated)
    gtype = str(grd.get("type") or task_kind)
    jtpl_text, jtpl_repo = _resolve_template_source(grd.get("template"), base, entry_repo_path)
    grd_fields = grd.get("fields") if isinstance(grd.get("fields"), dict) else {}
    allowed_judge_ph = set(grd_fields.keys()) | set(fields_raw.keys()) | pkeys_final
    judge_gated = (
        protocol_text_gate(
            jtpl_text,
            pindex,
            allowed_placeholders=allowed_judge_ph,
            repo_path=jtpl_repo,
            local_available=is_local,
            leak_scan=leak_scan,
        )
        if jtpl_text is not None
        else None
    )
    roles = raw_entry.get("roles") if isinstance(raw_entry.get("roles"), dict) else {}
    jrole_raw = roles.get("judge") if isinstance(roles.get("judge"), dict) else None
    judge_role = (
        {
            "needs": [str(x) for x in (jrole_raw.get("needs") or [])],
            "protocol": str(jrole_raw.get("protocol")) if jrole_raw.get("protocol") else None,
            "note": _clip(jrole_raw.get("note") or "", 240) or None,
        }
        if jrole_raw
        else None
    )
    grader_block: dict[str, Any] = {
        "type": gtype,
        "doc": _doc_pair(GRADER_DOCS, gtype, task_kind),
        "params": _scalar_grader_params(grd, leak_scan=leak_scan),
        "judge_template": judge_gated,
        "judge_role": judge_role,
    }

    # Controls & certify record metadata
    controls_block: dict[str, Any] | None = None
    if isinstance(cert_record, dict):
        checks = {c.get("check"): c.get("detail") for c in (cert_record.get("checks") or []) if isinstance(c, dict)}
        ctrl = checks.get("controls") if isinstance(checks.get("controls"), dict) else {}
        smoke_raw = checks.get("smoke") if isinstance(checks.get("smoke"), dict) else None
        run_meta = cert_record.get("run") if isinstance(cert_record.get("run"), dict) else {}
        fp_raw = cert_record.get("fingerprint") if isinstance(cert_record.get("fingerprint"), dict) else {}
        smoke_obj = None
        if smoke_raw and isinstance(smoke_raw.get("rows"), int):
            unsc = smoke_raw.get("unscored")
            trunc = smoke_raw.get("truncated")
            smoke_obj = {
                "rows": int(smoke_raw.get("rows") or 0),
                "passed": int(smoke_raw.get("passed") or 0),
                "unscored": len(unsc) if isinstance(unsc, list) else int(unsc or 0),
                "truncated": len(trunc) if isinstance(trunc, list) else int(trunc or 0),
            }
        fp_obj = None
        if fp_raw:
            fp_obj = {
                "entry": str(fp_raw.get("entry") or "")[:12],
                "source": str(fp_raw.get("source") or "")[:12],
                "tasks": str(fp_raw.get("tasks") or "")[:12],
            }
        controls_block = {
            "total": int(ctrl.get("controls") or 0),
            "failed": [str(f) for f in (ctrl.get("failed") or [])],
            "smoke": smoke_obj,
            "certified_at": run_meta.get("certified_at"),
            "models": [_public_model_label(m) for m in (run_meta.get("models") or []) if _public_model_label(m)],
            "judge": _public_model_label(run_meta.get("judge")) or None,
            "fingerprint": fp_obj,
        }

    # Official alignment check
    aligned_path = base / "configs" / "benchmarks" / "aligned" / f"{cid}.json" if cid else None
    aligned_doc = _c._load_json_dict(aligned_path)
    align_errata = [
        str(e["id"])
        for e in (errata_recs or [])
        if cid in (e.get("benchmark_ids") or []) and "alignment" in str(e.get("defect_category") or "")
    ]
    alignment_block = {
        "aligned": bool(aligned_doc) or bool(source_json and source_json.get("official_alignment")),
        "citation": (
            (aligned_doc.get("citation") or aligned_doc.get("upstream_evaluator"))
            if isinstance(aligned_doc, dict)
            else ((source_json.get("official_alignment") if isinstance(source_json, dict) else None) or None)
        ),
        "deviations": align_errata,
    }

    skeleton = schema_skeleton(tpath) if is_local else None
    return {
        "catalog_id": cid,
        "task_kind": task_kind,
        "license_class": license_class,
        "interaction": interaction_block,
        "modalities": mods,
        "template": template_gated,
        "fields": fields_meta,
        "answer": answer_block,
        "budgets": budgets,
        "grader": grader_block,
        "controls": controls_block,
        "alignment": alignment_block,
        "skeleton": skeleton,
    }
