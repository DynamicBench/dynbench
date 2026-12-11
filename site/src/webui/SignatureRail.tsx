import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ui, type Lang } from '../i18n/ui';
import { link } from './data';
import type { HookLayer, OverviewFeed, RecipeSlot, ShowcaseRecipe } from './dataClient';
import { ArrowRightIcon, CheckIcon, CopyIcon } from './Icons';
import { PeekingMascot } from './PeekingMascot';

interface HotSwapPreset {
	key: string;
	adapterId: string;
	labelZh: string;
	labelEn: string;
	contract: string;
	badge?: string;
}

const HOTSWAP_PRESETS: Record<string, HotSwapPreset[]> = {
	harness: [
		{ key: 'claude-code', adapterId: 'external-harness-inject', labelZh: 'Claude Code', labelEn: 'Claude Code', contract: '--harness examples/harnesses/claude-code/harness.example.json', badge: 'Agent' },
		{ key: 'codex', adapterId: 'external-harness-inject', labelZh: 'Codex', labelEn: 'Codex', contract: '--harness examples/harnesses/codex/harness.example.json', badge: 'Agent' },
		{ key: 'cursor', adapterId: 'external-harness-inject', labelZh: 'Cursor', labelEn: 'Cursor', contract: '--harness examples/harnesses/cursor/harness.example.json', badge: 'Agent' },
		{ key: 'antigravity', adapterId: 'external-harness-inject', labelZh: 'Antigravity', labelEn: 'Antigravity', contract: '--harness examples/harnesses/antigravity/harness.example.json', badge: 'Agent' },
	],
	container: [
		{ key: 'container-pool', adapterId: 'layered-runtime-base', labelZh: 'ContainerPool', labelEn: 'ContainerPool', contract: 'ContainerPool · LayeredImageSpec', badge: 'Pool' },
	],
};

interface SelectedAdapterState {
	layerId: string;
	adapterId: string;
	presetKey?: string;
	displayZh?: string;
	displayEn?: string;
	contractOverride?: string;
}

interface ArchetypePreset {
	id: string;
	zh: string;
	en: string;
	recipeId: string;
	descZh: string;
	descEn: string;
	activateExternalHarness?: boolean;
}

const ARCHETYPES: ArchetypePreset[] = [
	{
		id: 'qa',
		zh: '纯推理与知识问答',
		en: 'QA & Reasoning',
		recipeId: 'supergpqa',
		descZh: '无容器开销，直接跳过容器底座与任务环境层，通过多协议模型与确定性规则或裁判评分',
		descEn: 'Container-free path bypassing runtime base and task environment with direct multi-protocol grading',
	},
	{
		id: 'sandbox',
		zh: '代码与算子沙箱',
		en: 'Code & Kernel Sandbox',
		recipeId: 'kernelbench',
		descZh: '仅激活只读容器底座与隔离执行，直接跳过任务环境层，按确定性测试或加速比校验',
		descEn: 'Uses read-only runtime base and isolation while bypassing stateful task environments for deterministic code or GPU checks',
	},
	{
		id: 'agent',
		zh: '多步智能体 · 外部 Harness',
		en: 'Agent & External Harness',
		recipeId: 'gaia2',
		descZh: '热插拔注入 claude-code · codex · byo 外部 Agent，在分层容器底座上注入单题状态机或代码库环境',
		descEn: 'Hot-swap external agents over a layered container base with per-task tool state machines or repo checkouts',
		activateExternalHarness: true,
	},
	{
		id: 'sidecar',
		zh: '隔离内网服务环境',
		en: 'Isolated Sidecar Apps',
		recipeId: 'webarena-pro',
		descZh: '全六层激活：在断网容器底座上按题启动隔离 --internal 内网 Sidecar 业务容器，单轮独立实验后由独立容器验证器核验终态',
		descEn: 'All 6 layers active: spawns per-task isolated --internal sidecar web apps atop pinned container bases and verifies end state in a fresh verifier container',
	},
	{
		id: 'desktop',
		zh: '容器化桌面独立环境',
		en: 'Containerized Desktop Env',
		recipeId: 'osworld',
		descZh: '全六层激活：在四平台容器化/KVM 只读 OS 底座（Linux · Windows · macOS · Android）上按题挂载临时可写 Overlay，每次实验完全隔离、用后即毁',
		descEn: 'All 6 layers active: mounts per-task ephemeral writable overlays atop read-only containerized/KVM OS bases (Linux, Windows, macOS, Android) for isolated, repeatable experiments',
	},
];

interface LayerAnatomy {
	pluggedTitleZh: string;
	pluggedTitleEn: string;
	plugged: { name: string; descZh: string; descEn: string; highlight?: boolean }[];
	howTitleZh: string;
	howTitleEn: string;
	howSummaryZh: string;
	howSummaryEn: string;
	codeTitle: string;
	codeSnippet: string;
	docHref: string;
	docLabelZh: string;
	docLabelEn: string;
}

const LAYER_ANATOMY: Record<string, LayerAnatomy> = {
	data: {
		pluggedTitleZh: '已接入上游数据源与资产协议',
		pluggedTitleEn: 'Supported Upstream Sources & Asset Protocols',
		plugged: [
			{ name: 'HuggingFace Datasets', descZh: '按 commit SHA 锁定切片与 Parquet 按需拉取', descEn: 'Commit-SHA pinned slices & lazy Parquet pull' },
			{ name: 'Git Sparse Checkout', descZh: '仅检出目标基准子目录，严禁整仓拉取', descEn: 'Sparse sub-path checkout at exact commit' },
			{ name: 'HTTP 206 Range Archive', descZh: '大体积压缩包分片定点解压与 SHA-256 校验', descEn: 'Partial range extraction with SHA-256 verification' },
			{ name: 'Kaggle & Local Slices', descZh: '凭据留本地按需同步，隔离到 data/benchmarks/', descEn: 'Local-credential lazy pull isolated in cache' },
			{ name: 'Multimodal Assets IO', descZh: '统一图文、音频、视频附件哈希引用与解包', descEn: 'Unified image, audio, and video asset binding' },
		],
		howTitleZh: '如何实现非侵入按需数据注入',
		howTitleEn: 'How Non-Intrusive Lazy Data Injection Works',
		howSummaryZh: '仓库仅保留轻量的 source.json 配方与哈希，不存原始题库。运行 env pull 或 bench run 时自动按需下载到隔离缓存目录，并将 payload 与参考答案严格拆离。',
		howSummaryEn: 'The repo commits only lightweight source.json recipes and hashes. env pull or bench run fetches slices into an isolated cache and separates payload from reference.',
		codeTitle: 'benchmarks/<id>/source.json · 声明式源配方',
		codeSnippet: `{\n  "location": "hf://datasets/org/bench",\n  "revision": "<pinned_40char_commit_sha>",\n  "data_recipe": "benchmarks/<id>/fetch.py",\n  "tasks_sha256": "<pinned_digest>"\n}`,
		docHref: 'arch/on-demand-data/',
		docLabelZh: '按需数据下载与缓存规范',
		docLabelEn: 'On-Demand Data Spec',
	},
	model: {
		pluggedTitleZh: '已接入模型协议与执行控制层',
		pluggedTitleEn: 'Supported Model Protocols & Execution Controls',
		plugged: [
			{ name: 'OpenAI Chat & Responses', descZh: '原生支持推理预算、工具调用与结构化输出', descEn: 'Native reasoning budget, tool calls & structured output' },
			{ name: 'Anthropic Messages', descZh: '支持多轮上下文、扩展思考与视觉输入', descEn: 'Multi-turn context, extended thinking & vision' },
			{ name: 'OpenAI-Compatible 端点', descZh: '一行扫描本地 vLLM、私有网关或第三方 API', descEn: 'One-command scan for vLLM, private & third-party endpoints' },
			{ name: 'CachingAdapter + 限速', descZh: '按请求指纹本地复放缓存，跨题型共享 RPM 配额', descEn: 'Fingerprint-keyed response cache & shared RPM limiter' },
			{ name: '.env 凭据隔离', descZh: '配置只写 key_env 变量名，密钥绝不进命令行或日志', descEn: 'Configs only name key_env vars, never raw keys' },
		],
		howTitleZh: '如何实现多协议模型统一注入',
		howTitleEn: 'How Unified Model Protocol Injection Works',
		howSummaryZh: '所有基准不直接调用厂商 SDK，统一经由 ModelAdapter 抽象层收发消息，models scan 自动探测文本、视觉与工具能力并生成本地 .local/models.toml。',
		howSummaryEn: 'Benchmarks never call vendor SDKs directly. All traffic flows through ModelAdapter with capability probing from models scan and local-only .local/models.toml.',
		codeTitle: '.local/models.toml · 仅引用环境变量名',
		codeSnippet: `[models.frontier_a]\nprotocol = "openai_responses"\nbase_url = "https://api.example.com/v1"\nkey_env = "OPENAI_API_KEY"\nrequests_per_minute = 30`,
		docHref: 'arch/interfaces/',
		docLabelZh: '六层注入接口规范',
		docLabelEn: 'Six-Layer Spec',
	},
	harness: {
		pluggedTitleZh: '已接入外部 Agent 与内置执行闭环',
		pluggedTitleEn: 'Plugged-In External Agents & Built-In Execution Loops',
		plugged: [
			{ name: 'claude-code · codex · byo', descZh: '重点能力：任意外部 Agent 通过 --harness bundle.json 热插拔注入', descEn: 'Featured: hot-swap any external agent via --harness bundle.json', highlight: true },
			{ name: 'mini-agent 参考实现', descZh: '内置轻量 Agent Bundle 模板，开箱验证容器内自主循环', descEn: 'Built-in reference bundle for autonomous container loops' },
			{ name: 'Harbor 容器自主 Agent', descZh: '面向 SWE 与终端任务的容器内全自主多步执行', descEn: 'Autonomous in-container loops for SWE & terminal tasks' },
			{ name: 'Docker Tools 与 GUI 闭环', descZh: '宿主机编排工具调用或桌面截图与键鼠动作循环', descEn: 'Host-orchestrated tool calls and desktop GUI loops' },
			{ name: '原生单轮 / 多轮对话', descZh: '零容器开销直连模型，用于推理与问答基准', descEn: 'Zero-container direct API loop for QA & reasoning' },
		],
		howTitleZh: '如何实现外部 Harness 控制面 / 执行面解耦',
		howTitleEn: 'How External Harness Injection Isolates Control & Execution',
		howSummaryZh: '通过声明式 bundle.json 将外部 Agent 只读挂载进任务容器，API 密钥留宿主机代理转发，Agent 仅负责产生终态或补丁，评分器在容器外独立验收。',
		howSummaryEn: 'bundle.json mounts external agents read-only into the task container while keys stay on the host proxy. The agent only produces state or patches, and grading runs outside.',
		codeTitle: 'examples/harnesses/<agent>/harness.example.json',
		codeSnippet: `{\n  "schema": "dynbench-injected-harness/v1",\n  "name": "claude-code",\n  "image": "dynbench-harness-claude-code@sha256:...",\n  "api_protocol": "anthropic"\n}`,
		docHref: 'arch/harnesses/',
		docLabelZh: 'Harness 与外部 Agent 注入协议',
		docLabelEn: 'Harness Protocol Spec',
	},
	container: {
		pluggedTitleZh: '已接入静态只读容器底座与系统依赖层',
		pluggedTitleEn: 'Supported Read-Only Container Bases & System Layers',
		plugged: [
			{ name: 'LayeredImageSpec 底座叠层', descZh: '官方底座镜像叠加必要系统组件，如 ffmpeg · git · 工具链，跨题只读复用', descEn: 'Layers required system packages like ffmpeg, git, and toolchains onto digest-pinned base images', highlight: true },
			{ name: '断网脚本与科学计算底座', descZh: '默认 --network none 只读根文件系统，锁定 Python · NumPy · SQL 运行时', descEn: 'Offline --network none read-only rootfs with pinned Python, NumPy, and SQL runtimes' },
			{ name: 'Kernel-Opt GPU 底座', descZh: '透传 GPU 执行 CUDA · Triton 编译与测速，无卡主机诚实记未出分', descEn: 'GPU-enabled CUDA and Triton runtime with honest null reporting on CPU hosts' },
			{ name: '四平台只读 OS 底座', descZh: 'Linux OSWorld · Windows 11 · macOS · Android 容器化/KVM 只读基础镜像与跨架构适配', descEn: 'Read-only containerized/KVM Linux, Windows, macOS, and Android base OS images with cross-arch host plans' },
		],
		howTitleZh: '容器底座与任务环境的职责边界',
		howTitleEn: 'How Read-Only Container Bases Separate from Task State',
		howSummaryZh: '本层仅负责静态只读底座、必要系统组件与网络资源隔离，跨题目复用且按 digest 锁定至 images.lock.json。纯代码与算子沙箱到此即可，无需触发 05 任务环境层。',
		howSummaryEn: 'This layer owns static read-only bases, system packages, and isolation boundaries locked in images.lock.json. Stateless code and kernel tasks stop here and bypass Layer 05.',
		codeTitle: 'src/dynbench/platforms/layered_image.py',
		codeSnippet: `LayeredImageSpec(\n  name="bench-runtime-base",\n  base_image="python:3.11-slim@sha256:...",\n  apt_packages=["ffmpeg", "git", "ripgrep"],\n  overlay_files={"runner.py": "/opt/dynbench/runner.py"}\n)`,
		docHref: 'platform/network/',
		docLabelZh: '受限网络与分层构建说明',
		docLabelEn: 'Network & Layered Build',
	},
	environment: {
		pluggedTitleZh: '已接入按题动态注入的任务环境与状态',
		pluggedTitleEn: 'Supported Per-Task Dynamic State & Environment Injection',
		plugged: [
			{ name: '单题代码库与工作区文件注入', descZh: '按题检出 SWE 目标 commit 或挂载 Harbor 任务目录，执行期可读写修改', descEn: 'Checks out per-task SWE commits or mounts Harbor task files for writable execution', highlight: true },
			{ name: '可编程工具状态机 env.py', descZh: '在断网底座内按题实例化 MCP · 办公 · OS 安全与博弈状态，终态直交断言', descEn: 'Instantiates per-task Python tool state machines inside offline containers' },
			{ name: '隔离内网 Sidecar 业务服务', descZh: '按题拉起 Web · DB 容器初始状态，通过服务端 API 校验最终任务状态', descEn: 'Spawns per-task Web and DB sidecars on --internal networks with end-state checks' },
			{ name: '桌面单题临时 Overlay 注入', descZh: '在只读 OS 底座叠加可写层，注入该题文档与窗口初始状态，每轮结束即回收', descEn: 'Mounts a throw-away writable overlay per desktop episode with task files and GUI state' },
		],
		howTitleZh: '如何实现按题状态注入与用后即毁隔离',
		howTitleEn: 'How Per-Task State Injection & Ephemeral Teardown Work',
		howSummaryZh: '任务环境叠在 04 容器底座之上，每道题启动独立可写状态、文件或内网服务，允许 Agent 自由交互修改，评测结束后立刻销毁并由评分器验收终态。',
		howSummaryEn: 'Task environments layer on top of Layer 04 bases, injecting isolated per-task files, state machines, or sidecars that tear down immediately after grading.',
		codeTitle: 'per-task state injection · env.py / services / overlay',
		codeSnippet: `interaction:\n  environment: "file:benchmarks/<id>/env.py"\n  services: ["webarenapro/flight-search@sha256:..."]\n  workspace_overlay: "ephemeral-per-episode"`,
		docHref: 'platform/desktop/',
		docLabelZh: '任务环境与桌面分层规范',
		docLabelEn: 'Task Environment & Desktop Spec',
	},
	judge: {
		pluggedTitleZh: '已接入评分器、对照门禁与官方对齐机制',
		pluggedTitleEn: 'Supported Graders, Controls & Official Alignment',
		plugged: [
			{ name: '确定性规则与表达式', descZh: '精确匹配、数学等价、正则提取、坐标框与状态断言', descEn: 'Exact match, math equivalence, regex, bbox & state checks' },
			{ name: '沙箱测试与性能校验', descZh: '容器内运行 pytest / SQL 断言 / GPU 算子正确性与加速比', descEn: 'In-container pytest, SQL assertions & kernel speedup checks' },
			{ name: 'LLM / MLLM 多裁判注入', descZh: '通过 --role judge 独立指定裁判模型，支持视觉多模态判分', descEn: 'Inject separate --role judge models including vision MLLMs' },
			{ name: '无模型正负对照 Controls', descZh: '每套基准必过 gold=100% 与 bad=0% 对照，排除评分器故障', descEn: 'Every benchmark passes gold=100% / bad=0% controls first' },
			{ name: '官方对齐阶梯 Aligned', descZh: '按配置指纹比对公开基准官方分数，通过后自动晋升阶梯', descEn: 'Strict fingerprint-checked official score alignment rung' },
		],
		howTitleZh: '如何实现统一结果行与统计可信度保障',
		howTitleEn: 'How Unified Result Rows & Statistical Rigor Work',
		howSummaryZh: '全部评分器输出同一 schema 的 run.jsonl 行，严格区分未出分与答错状态，按协议指纹冻结面板并附带 95% 威尔逊置信区间。',
		howSummaryEn: 'All graders emit one run.jsonl schema separating unscored from failed outcomes, enforcing frozen protocol fingerprints and 95% Wilson intervals.',
		codeTitle: 'dynbench bench controls → certify → sota screen',
		codeSnippet: `dynbench bench controls --select <id> --limit 2\ndynbench bench run --select <id> --role judge=<judge_id>\ndynbench sota screen --journal run.jsonl --frozen-panel panel.json`,
		docHref: 'arch/verification-sop/',
		docLabelZh: '三阶段验收与对照 SOP',
		docLabelEn: 'Verification SOP',
	},
};

interface LayerStyle {
	id: string;
	step: string;
	zh: string;
	en: string;
	color: string;
}

const LAYERS: LayerStyle[] = [
	{ id: 'data', step: '01', zh: '数据', en: 'Data', color: 'var(--db-layer-data)' },
	{ id: 'model', step: '02', zh: '模型', en: 'Model', color: 'var(--db-layer-model)' },
	{ id: 'harness', step: '03', zh: 'Harness', en: 'Harness', color: 'var(--db-layer-harness)' },
	{ id: 'container', step: '04', zh: '容器底座', en: 'Base', color: 'var(--db-layer-container)' },
	{ id: 'environment', step: '05', zh: '任务环境', en: 'Task Env', color: 'var(--db-layer-environment)' },
	{ id: 'judge', step: '06', zh: '评分器', en: 'Judge', color: 'var(--db-layer-judge)' },
];

const SHORT_ADAPTER_ZH: Record<string, string> = {
	'hf-pinned': 'HF Dataset',
	'git-sparse': 'Git 稀疏源',
	'https-pinned': 'HTTPS 直链',
	'range-archive': 'Range 归档',
	'kaggle-ondemand': 'Kaggle 源',
	'xor-canary': '金丝雀解密',
	'multimodal-io': '多模态管线',
	'model-protocols': '多协议模型',
	'gateway-no-fallback': '无回退网关',
	'accel-pareto': '缓存与帕累托',
	'direct-api': '单轮 / 多轮对话',
	'tools-loop': 'Docker 工具循环',
	'agent-container-loop': '容器自主 Agent',
	'external-harness-inject': '外部 Harness 注入',
	'desktop-loop': '桌面 GUI 闭环',
	'script-grader': '断网脚本底座',
	'layered-runtime-base': '分层运行时底座',
	'kernel-opt-container': 'GPU 算子底座',
	'desktop-os-base': '只读 OS 底座',
	'workspace-state-env': '单题仓库工作区',
	'docker-tool-env': '工具状态机',
	'sidecar-services': 'Sidecar 业务站',
	'desktop-task-overlay': '桌面单题 Overlay',
	'rule-graders': '确定性规则',
	'container-exec-graders': '容器代码评分',
	'llm-judge-inject': 'LLM 裁判注入',
	'mllm-vision-judge': 'MLLM 视觉裁判',
};

const SHORT_ADAPTER_EN: Record<string, string> = {
	'hf-pinned': 'HF Dataset',
	'git-sparse': 'Git Sparse',
	'https-pinned': 'HTTPS Pinned',
	'range-archive': 'HTTP Range Zip',
	'kaggle-ondemand': 'Kaggle Source',
	'xor-canary': 'Canary Decrypt',
	'multimodal-io': 'Multimodal IO',
	'model-protocols': 'Multi-Protocol',
	'gateway-no-fallback': 'Strict Gateway',
	'accel-pareto': 'Cache & Pareto',
	'direct-api': 'Direct API Loop',
	'tools-loop': 'Docker Tools',
	'agent-container-loop': 'Container Agent',
	'external-harness-inject': 'External Harness',
	'desktop-loop': 'Desktop GUI Loop',
	'script-grader': 'Script Base',
	'layered-runtime-base': 'Layered Base',
	'kernel-opt-container': 'GPU Base',
	'desktop-os-base': 'OS Base Image',
	'workspace-state-env': 'Repo Workspace',
	'docker-tool-env': 'Tool State Env',
	'sidecar-services': 'Sidecar Apps',
	'desktop-task-overlay': 'Desktop Overlay',
	'rule-graders': 'Rule Grader',
	'container-exec-graders': 'Exec Grader',
	'llm-judge-inject': 'LLM Judge',
	'mllm-vision-judge': 'MLLM Vision',
};

/** Clean short contract label without parentheses or truncation clutter. */
const CLEAN_CONTRACT: Record<string, string> = {
	'hf-pinned': 'hf://datasets/<repo>@<sha>',
	'git-sparse': 'git+https://<repo>@<commit>',
	'https-pinned': 'https://.../<commit> + sha256',
	'range-archive': 'zip_member · HTTP 206',
	'kaggle-ondemand': 'kaggle://competitions/<slug>',
	'xor-canary': 'xor_decrypt + sha256',
	'multimodal-io': 'inputs.{images,audio,video}',
	'model-protocols': 'openai · anthropic · mock',
	'gateway-no-fallback': 'gateway: direct · strict',
	'accel-pareto': '--cache · --jobs · pareto',
	'direct-api': 'single · chat · multi-turn',
	'tools-loop': 'tools + env.py',
	'agent-container-loop': 'agent · harbor · swe',
	'external-harness-inject': '--harness bundle.json',
	'desktop-loop': 'desktop · screenshot-action',
	'script-grader': 'script · --network none',
	'layered-runtime-base': 'LayeredImageSpec · apt/pip',
	'kernel-opt-container': 'kernel-opt · --gpus all',
	'desktop-os-base': 'linux · win · mac · android ro',
	'workspace-state-env': 'swe commit · harbor task dir',
	'docker-tool-env': 'file:benchmarks/<id>/env.py',
	'sidecar-services': 'services + --internal net',
	'desktop-task-overlay': 'ephemeral task overlay',
	'rule-graders': 'exact · expr · bbox · state',
	'container-exec-graders': 'unittest · sql · ml-metric',
	'llm-judge-inject': '--role judge · batch rubric',
	'mllm-vision-judge': 'include_images: true',
};

function shortAdapterName(id: string, fallback: string, lang: Lang): string {
	return (lang === 'zh' ? SHORT_ADAPTER_ZH[id] : SHORT_ADAPTER_EN[id]) || fallback;
}

function LayerIcon({ id, cx, cy }: { id: string; cx: number; cy: number }) {
	const p = { stroke: '#FFFFFF', strokeWidth: 1.85, fill: 'none', strokeLinecap: 'round' as const, strokeLinejoin: 'round' as const };
	if (id === 'data') {
		return (
			<g {...p}>
				<rect x={cx - 14} y={cy - 13} width={28} height={6.5} rx={2} />
				<rect x={cx - 14} y={cy - 3.2} width={28} height={6.5} rx={2} />
				<rect x={cx - 14} y={cy + 6.5} width={28} height={6.5} rx={2} />
			</g>
		);
	}
	if (id === 'model') {
		return (
			<g {...p}>
				<line x1={cx - 2} y1={cy - 7} x2={cx - 10} y2={cy + 6} />
				<line x1={cx + 2} y1={cy - 7} x2={cx + 10} y2={cy + 6} />
				<line x1={cx - 8} y1={cy + 10} x2={cx + 8} y2={cy + 10} />
				<circle cx={cx} cy={cy - 10.5} r={3.6} />
				<circle cx={cx - 12} cy={cy + 10} r={3.6} />
				<circle cx={cx + 12} cy={cy + 10} r={3.6} />
			</g>
		);
	}
	if (id === 'harness') {
		return (
			<g {...p}>
				<path d={`M${cx - 13} ${cy - 5} V${cy - 12} H${cx - 5}`} />
				<path d={`M${cx + 5} ${cy - 12} H${cx + 13} V${cy - 5}`} />
				<path d={`M${cx + 13} ${cy + 5} V${cy + 12} H${cx + 5}`} />
				<path d={`M${cx - 5} ${cy + 12} H${cx - 13} V${cy + 5}`} />
				<path d={`M${cx - 5.5} ${cy} H${cx + 5.5} M${cx + 1.5} ${cy - 3.5} L${cx + 5.5} ${cy} L${cx + 1.5} ${cy + 3.5}`} />
			</g>
		);
	}
	if (id === 'container') {
		return (
			<g {...p}>
				<polygon points={`${cx},${cy - 15} ${cx + 14},${cy - 7.5} ${cx + 14},${cy + 7.5} ${cx},${cy + 15} ${cx - 14},${cy + 7.5} ${cx - 14},${cy - 7.5}`} />
				<polyline points={`${cx - 14},${cy - 7.5} ${cx},${cy} ${cx + 14},${cy - 7.5}`} />
				<line x1={cx} y1={cy} x2={cx} y2={cy + 15} />
			</g>
		);
	}
	if (id === 'environment') {
		return (
			<g {...p}>
				<rect x={cx - 14} y={cy - 12} width={28} height={20} rx={3} />
				<line x1={cx - 14} y1={cy - 5.5} x2={cx + 14} y2={cy - 5.5} />
				<line x1={cx - 6} y1={cy + 13} x2={cx + 6} y2={cy + 13} />
				<line x1={cx} y1={cy + 8} x2={cx} y2={cy + 13} />
			</g>
		);
	}
	return (
		<g {...p}>
			<line x1={cx} y1={cy - 13} x2={cx} y2={cy + 13} />
			<line x1={cx - 8} y1={cy + 13} x2={cx + 8} y2={cy + 13} />
			<line x1={cx - 13} y1={cy - 8} x2={cx + 13} y2={cy - 8} />
			<path d={`M${cx - 13} ${cy - 8} L${cx - 18} ${cy + 2} H${cx - 8} Z`} />
			<path d={`M${cx + 13} ${cy - 8} L${cx + 8} ${cy + 2} H${cx + 18} Z`} />
		</g>
	);
}

const SLOT_XS = [214, 356, 498, 640, 782, 924];
const RAIL_Y = 152;
const BOX_W = 82;
const BOX_H = 82;
const HALF = BOX_W / 2;

export function SignatureRail({
	summary,
	interactive = true,
}: {
	summary: OverviewFeed;
	interactive?: boolean;
}) {
	const lang = summary.lang;
	const t = ui[lang];
	const hooks = summary.hooks || [];
	const hooksById = useMemo(() => Object.fromEntries(hooks.map((h) => [h.id, h])), [hooks]);
	const showcases = summary.showcase_recipes || [];
	const adapterRecipes = summary.adapter_recipes || {};

	const recipeForArchetype = (arch: ArchetypePreset): ShowcaseRecipe | undefined => {
		const fromShow = showcases.find((r) => r.id === arch.recipeId);
		if (fromShow) return fromShow;
		const fromAdapter = Object.values(adapterRecipes).find((r) => r.id === arch.recipeId);
		return fromAdapter || showcases[0];
	};

	const [activeArchetypeId, setActiveArchetypeId] = useState<string>('desktop');
	const defaultRecipe = recipeForArchetype(ARCHETYPES[4]) || recipeForArchetype(ARCHETYPES[3]) || showcases[0];
	const [activeRecipe, setActiveRecipe] = useState<ShowcaseRecipe | undefined>(defaultRecipe);
	const [expandedLayerId, setExpandedLayerId] = useState<string | null>(null);
	const [selectedAdapter, setSelectedAdapter] = useState<SelectedAdapterState | null>(null);
	const [dockedLayerId, setDockedLayerId] = useState<string | null>(null);
	const [revealed, setRevealed] = useState(false);
	const [reducedMotion, setReducedMotion] = useState(false);
	const [autoTour, setAutoTour] = useState(false);
	const [copied, setCopied] = useState(false);
	const wrapRef = useRef<HTMLDivElement>(null);
	const dockTimerRef = useRef<number | null>(null);
	const userInteractedRef = useRef(false);

	useEffect(() => {
		if (!activeRecipe && defaultRecipe) setActiveRecipe(defaultRecipe);
	}, [activeRecipe, defaultRecipe]);

	useEffect(() => {
		if (typeof window === 'undefined') return;
		const mq = window.matchMedia?.('(prefers-reduced-motion: reduce)');
		const applyMotion = (reduce: boolean) => {
			setReducedMotion(reduce);
			if (reduce) {
				setAutoTour(false);
				setRevealed(true);
			}
		};
		applyMotion(Boolean(mq?.matches));
		const onChange = (e: MediaQueryListEvent) => applyMotion(e.matches);
		mq?.addEventListener?.('change', onChange);

		if (mq?.matches) {
			return () => mq?.removeEventListener?.('change', onChange);
		}
		const el = wrapRef.current;
		if (!el || typeof IntersectionObserver === 'undefined') {
			setRevealed(true);
			return () => mq?.removeEventListener?.('change', onChange);
		}
		const obs = new IntersectionObserver(
			(entries) => {
				if (entries.some((e) => e.isIntersecting)) {
					setRevealed(true);
					obs.disconnect();
				}
			},
			{ threshold: 0.15 },
		);
		obs.observe(el);
		return () => {
			obs.disconnect();
			mq?.removeEventListener?.('change', onChange);
		};
	}, []);

	// Start gentle auto-tour once revealed if user hasn't interacted yet and reduced-motion is off
	useEffect(() => {
		if (interactive && revealed && !reducedMotion && !userInteractedRef.current) {
			setAutoTour(true);
		}
	}, [interactive, revealed, reducedMotion]);

	const pauseTour = useCallback(() => {
		userInteractedRef.current = true;
		setAutoTour(false);
	}, []);

	const applyArchetype = useCallback(
		(arch: ArchetypePreset) => {
			const fromShow = showcases.find((r) => r.id === arch.recipeId);
			const fromAdapter = Object.values(adapterRecipes).find((r) => r.id === arch.recipeId);
			const rec = fromShow || fromAdapter || showcases[0];
			setActiveArchetypeId(arch.id);
			if (rec) setActiveRecipe(rec);
			setSelectedAdapter(
				arch.activateExternalHarness
					? {
							layerId: 'harness',
							adapterId: 'external-harness-inject',
							presetKey: 'claude-code',
							displayZh: 'Claude Code',
							displayEn: 'Claude Code',
							contractOverride: '--harness examples/harnesses/claude-code/harness.example.json',
						}
					: null,
			);
		},
		[showcases, adapterRecipes],
	);

	// Auto-tour cycles gently through the 4 archetypes every 4.5s
	useEffect(() => {
		if (!interactive || !revealed || !autoTour || reducedMotion || expandedLayerId) return;
		const id = window.setInterval(() => {
			setActiveArchetypeId((curId) => {
				const idx = ARCHETYPES.findIndex((a) => a.id === curId);
				const next = ARCHETYPES[(idx + 1) % ARCHETYPES.length];
				applyArchetype(next);
				return next.id;
			});
		}, 4500);
		return () => window.clearInterval(id);
	}, [interactive, revealed, autoTour, reducedMotion, expandedLayerId, applyArchetype]);

	useEffect(() => {
		return () => {
			if (dockTimerRef.current !== null) window.clearTimeout(dockTimerRef.current);
		};
	}, []);

	const triggerDockPulse = useCallback((layerId: string) => {
		if (dockTimerRef.current !== null) window.clearTimeout(dockTimerRef.current);
		setDockedLayerId(layerId);
		dockTimerRef.current = window.setTimeout(() => {
			setDockedLayerId((cur) => (cur === layerId ? null : cur));
			dockTimerRef.current = null;
		}, 700);
	}, []);

	const slotById = useMemo(
		() => Object.fromEntries((activeRecipe?.slots || []).map((s) => [s.id, s])),
		[activeRecipe],
	);
	const expandedHook: HookLayer | undefined = expandedLayerId ? hooksById[expandedLayerId] : undefined;
	const expandedAdapters = useMemo(() => {
		if (!expandedHook) return [];
		const list = [...expandedHook.adapters];
		list.sort((a, b) => {
			if (a.id === 'external-harness-inject') return -1;
			if (b.id === 'external-harness-inject') return 1;
			return b.count - a.count;
		});
		return list;
	}, [expandedHook]);

	const activeContract = useMemo(() => {
		if (!activeRecipe) return 'dynbench bench run';
		if (selectedAdapter) {
			return selectedAdapter.contractOverride || CLEAN_CONTRACT[selectedAdapter.adapterId] || activeRecipe.run_cmd;
		}
		const harnessSlot = slotById.harness;
		if (harnessSlot?.active && harnessSlot.adapters[0]) {
			return CLEAN_CONTRACT[harnessSlot.adapters[0].id] || harnessSlot.adapters[0].contract;
		}
		const firstActive = (activeRecipe.slots || []).find((s) => s.active && s.adapters[0]);
		return (firstActive?.adapters[0] && CLEAN_CONTRACT[firstActive.adapters[0].id]) || 'dynbench bench run';
	}, [selectedAdapter, slotById, activeRecipe]);

	if (!activeRecipe) return null;

	const isLayerActive = (layerId: string) =>
		Boolean(slotById[layerId]?.active || selectedAdapter?.layerId === layerId);

	const activeIndices = LAYERS.map((l, idx) => (isLayerActive(l.id) ? idx : -1)).filter((i) => i >= 0);

	const lastX = SLOT_XS[5] + HALF;
	const checkCx = lastX + 68;

	// Smooth main rail + C-style upward bypass arch over skipped slots + continuous trajectory for payload beads
	const intakeEndX = SLOT_XS[0] - HALF - 6;
	const railPaths: { d: string; archMid?: { x: number; y: number } }[] = [];
	const continuousParts: string[] = [
		`M 36 ${RAIL_Y}`,
		`C 92 ${RAIL_Y}, 110 ${RAIL_Y}, ${intakeEndX} ${RAIL_Y}`,
	];

	if (activeIndices.length > 0) {
		const first = activeIndices[0];
		if (first === 0) {
			railPaths.push({ d: `M ${intakeEndX} ${RAIL_Y} L ${SLOT_XS[0] - HALF} ${RAIL_Y}` });
			continuousParts.push(`L ${SLOT_XS[0] - HALF} ${RAIL_Y}`);
		} else {
			const x2 = SLOT_XS[first] - HALF;
			const midX = (intakeEndX + x2) / 2;
			const peakY = RAIL_Y - 78;
			const arch = `C ${intakeEndX + 28} ${RAIL_Y}, ${midX - 54} ${peakY}, ${midX} ${peakY} C ${midX + 54} ${peakY}, ${x2 - 28} ${RAIL_Y}, ${x2} ${RAIL_Y}`;
			railPaths.push({
				d: `M ${intakeEndX} ${RAIL_Y} ${arch}`,
				archMid: { x: midX, y: peakY },
			});
			continuousParts.push(arch);
		}
		continuousParts.push(`L ${SLOT_XS[first] + HALF} ${RAIL_Y}`);

		for (let k = 0; k < activeIndices.length - 1; k++) {
			const a = activeIndices[k];
			const b = activeIndices[k + 1];
			const x1 = SLOT_XS[a] + HALF;
			const x2 = SLOT_XS[b] - HALF;
			if (b === a + 1) {
				railPaths.push({ d: `M ${x1} ${RAIL_Y} L ${x2} ${RAIL_Y}` });
				continuousParts.push(`L ${x2} ${RAIL_Y}`);
			} else {
				const midX = (x1 + x2) / 2;
				const peakY = RAIL_Y - 78;
				const arch = `C ${x1 + 30} ${RAIL_Y}, ${midX - 56} ${peakY}, ${midX} ${peakY} C ${midX + 56} ${peakY}, ${x2 - 30} ${RAIL_Y}, ${x2} ${RAIL_Y}`;
				railPaths.push({
					d: `M ${x1} ${RAIL_Y} ${arch}`,
					archMid: { x: midX, y: peakY },
				});
				continuousParts.push(arch);
			}
			continuousParts.push(`L ${SLOT_XS[b] + HALF} ${RAIL_Y}`);
		}

		const lastActive = activeIndices[activeIndices.length - 1];
		if (lastActive < 5) {
			const x1 = SLOT_XS[lastActive] + HALF;
			const midX = (x1 + lastX) / 2;
			const peakY = RAIL_Y - 78;
			const arch = `C ${x1 + 30} ${RAIL_Y}, ${midX - 56} ${peakY}, ${midX} ${peakY} C ${midX + 56} ${peakY}, ${lastX - 30} ${RAIL_Y}, ${lastX} ${RAIL_Y}`;
			railPaths.push({
				d: `M ${x1} ${RAIL_Y} ${arch}`,
				archMid: { x: midX, y: peakY },
			});
			continuousParts.push(arch);
		}
	}

	continuousParts.push(
		`H ${lastX + 12} L ${lastX + 19} ${RAIL_Y - 11} L ${lastX + 27} ${RAIL_Y + 12} L ${lastX + 35} ${RAIL_Y - 4} L ${lastX + 41} ${RAIL_Y} H ${checkCx}`,
	);
	const continuousPathD = continuousParts.join(' ');

	const expandedIdx = expandedLayerId ? LAYERS.findIndex((l) => l.id === expandedLayerId) : -1;
	const expandedLayerColor = expandedIdx >= 0 ? LAYERS[expandedIdx].color : 'var(--db-primary)';
	const pointerLeftPct = expandedIdx >= 0 ? (SLOT_XS[expandedIdx] / 1160) * 100 : 50;

	const handleSelectArchetype = (arch: ArchetypePreset) => {
		pauseTour();
		applyArchetype(arch);
	};

	const handleToggleLayer = (lid: string) => {
		if (!interactive) return;
		pauseTour();
		setExpandedLayerId((cur) => (cur === lid ? null : lid));
	};

	const handlePickAdapter = (
		layerId: string,
		adapterId: string,
		preset?: HotSwapPreset,
	) => {
		pauseTour();
		setSelectedAdapter(
			preset
				? {
						layerId,
						adapterId,
						presetKey: preset.key,
						displayZh: preset.labelZh,
						displayEn: preset.labelEn,
						contractOverride: preset.contract,
					}
				: { layerId, adapterId },
		);
		setActiveArchetypeId('custom');
		const target = adapterRecipes[adapterId];
		if (target) {
			setActiveRecipe(target);
		}
		triggerDockPulse(layerId);
	};

	const handleToggleTour = () => {
		if (reducedMotion) return;
		setAutoTour((cur) => {
			const next = !cur;
			if (next) {
				setExpandedLayerId(null);
			} else {
				userInteractedRef.current = true;
			}
			return next;
		});
	};

	const currentArchetype = ARCHETYPES.find((a) => a.id === activeArchetypeId);

	const rightScoreText = activeRecipe.models_summary
		? `${lang === 'zh' ? '实测' : 'Scored'} ${activeRecipe.models_summary.passed} / ${activeRecipe.models_summary.tasks}`
		: summary.rung_labels?.[activeRecipe.rung] || activeRecipe.rung;

	const copyCmd = () => {
		if (!activeRecipe.run_cmd) return;
		pauseTour();
		navigator.clipboard?.writeText(activeRecipe.run_cmd);
		setCopied(true);
		window.setTimeout(() => setCopied(false), 1500);
	};

	const ribbonSpecs = [
		{ y: RAIL_Y - 48, color: 'var(--db-n4)', w: 1.7, op: 0.7 },
		{ y: RAIL_Y - 24, color: 'var(--db-n4)', w: 1.7, op: 0.8 },
		{ y: RAIL_Y, color: 'var(--db-primary)', w: 2.4, op: 0.92 },
		{ y: RAIL_Y + 24, color: 'var(--db-n4)', w: 1.7, op: 0.8 },
		{ y: RAIL_Y + 48, color: 'var(--db-n4)', w: 1.7, op: 0.7 },
	];

	return (
		<div ref={wrapRef} className={`sig-stage${revealed ? ' is-revealed' : ''}`}>
			{interactive && <PeekingMascot id="claude" size="md" align="right" className="sig-peeking-mascot" />}

			{/* Top Archetype Switcher — Categorized by General Task Type, Not Single Benchmarks */}
			{interactive && (
				<div className="sig-presets">
					<div className="sig-preset-controls">
						<div
							className="sig-preset-tabs"
							role="tablist"
							aria-label={t.home.injScenarioLabel}
							onMouseEnter={pauseTour}
							onFocus={pauseTour}
						>
							{ARCHETYPES.map((arch) => {
								const isCurrent = activeArchetypeId === arch.id;
								return (
									<button
										key={arch.id}
										type="button"
										role="tab"
										aria-selected={isCurrent}
										className={`sig-preset-btn${isCurrent ? ' active' : ''}`}
										onClick={() => handleSelectArchetype(arch)}
									>
										{lang === 'zh' ? arch.zh : arch.en}
									</button>
								);
							})}
						</div>
						{!reducedMotion && (
							<button
								type="button"
								className={`sig-tour-btn${autoTour ? ' is-playing' : ''}`}
								aria-pressed={autoTour}
								aria-label={
									autoTour
										? lang === 'zh'
											? '暂停自动演示'
											: 'Pause auto tour'
										: lang === 'zh'
											? '开启自动演示'
											: 'Start auto tour'
								}
								onClick={handleToggleTour}
							>
								<svg width="10" height="10" viewBox="0 0 12 12" fill="currentColor" aria-hidden="true">
									{autoTour ? (
										<>
											<rect x="2" y="1.5" width="3" height="9" rx="0.8" />
											<rect x="7" y="1.5" width="3" height="9" rx="0.8" />
										</>
									) : (
										<path d="M2.5 1.8 L10.2 6 L2.5 10.2 Z" />
									)}
								</svg>
								<span>{lang === 'zh' ? '自动演示' : 'Auto tour'}</span>
							</button>
						)}
					</div>
					<span className="sig-hint">
						{lang === 'zh'
							? '上方切换任务流程路径 · 点击下方任意层热插拔组件与查看实现'
							: 'Switch task flows above · click any layer below to hot-swap adapters & inspect'}
					</span>
				</div>
			)}

			{interactive && currentArchetype && (
				<p className="sig-archetype-desc">{lang === 'zh' ? currentArchetype.descZh : currentArchetype.descEn}</p>
			)}

			{/* Full-Width Unclipped 6-Layer Signature Rail with Flowing Data Animations */}
			<div className="sig-svg-scroll" onMouseEnter={pauseTour} onFocus={pauseTour}>
				<svg
					viewBox="0 0 1160 284"
					className="sig-svg"
					role="img"
					aria-label={lang === 'zh' ? 'DynBench 六层可插拔评测装配线' : 'DynBench six-layer pluggable evaluation rail'}
				>
					<defs>
						<path id="sig-active-path" d={continuousPathD} />
					</defs>

					{/* Subtle Swiss drafting vertical slot guides */}
					<g className="sig-guides">
						{SLOT_XS.map((x) => (
							<line key={x} x1={x} y1={14} x2={x} y2={256} stroke="var(--db-rule)" strokeWidth={1} opacity={0.48} />
						))}
						<line x1={62} y1={RAIL_Y} x2={1088} y2={RAIL_Y} stroke="var(--db-rule)" strokeWidth={1} strokeDasharray="3 5" opacity={0.6} />
					</g>

					{/* Left Intake Ribbons: Diverse Task Types Converging Into One Rail (Animated Flow) */}
					<g fill="none" strokeLinecap="round">
						{ribbonSpecs.map((r, idx) => (
							<g key={idx}>
								<path
									d={`M 36 ${r.y} C 92 ${r.y}, 110 ${RAIL_Y}, ${intakeEndX} ${RAIL_Y}`}
									stroke={r.color}
									strokeWidth={r.w}
									strokeOpacity={r.op}
								/>
								<path
									d={`M 36 ${r.y} C 92 ${r.y}, 110 ${RAIL_Y}, ${intakeEndX} ${RAIL_Y}`}
									stroke={idx === 2 ? 'var(--db-primary)' : 'var(--db-ink-strong)'}
									strokeWidth={idx === 2 ? 2.4 : 1.5}
									strokeOpacity={idx === 2 ? 0.85 : 0.35}
									className="sig-flow-packet"
									style={{ animationDelay: `${idx * 0.18}s` }}
								/>
								<circle cx={36} cy={r.y} r={3} fill={r.color} />
							</g>
						))}
					</g>
					<text x={36} y={RAIL_Y + 72} fontSize="11" fontWeight="600" fill="var(--db-muted)">
						{lang === 'zh' ? '多类任务汇入' : 'Task Types'}
					</text>

					{/* Continuous Main Track + Smooth Upward Bypass Arch Over Skipped Slots (Animated Flow Overlay) */}
					<g fill="none" strokeLinecap="round">
						{railPaths.map((seg, i) => (
							<g key={i}>
								<path d={seg.d} stroke="var(--db-ink-strong)" strokeWidth={2.5} className="sig-rail-base" />
								<path
									d={seg.d}
									stroke="var(--db-primary)"
									strokeWidth={2.6}
									className="sig-flow-rail"
									style={{ animationDelay: `${i * 0.14}s` }}
								/>
								{seg.archMid && (
									<polyline
										points={`${seg.archMid.x - 4},${seg.archMid.y - 4.2} ${seg.archMid.x + 3},${seg.archMid.y} ${seg.archMid.x - 4},${seg.archMid.y + 4.2}`}
										stroke="var(--db-ink-strong)"
										strokeWidth={2}
									/>
								)}
							</g>
						))}
					</g>

					{/* Right Verified Real Output with Subtle Pulse */}
					<g fill="none" strokeLinecap="round" strokeLinejoin="round">
						<path
							d={`M ${lastX} ${RAIL_Y} H ${lastX + 12} L ${lastX + 19} ${RAIL_Y - 11} L ${lastX + 27} ${RAIL_Y + 12} L ${lastX + 35} ${RAIL_Y - 4} L ${lastX + 41} ${RAIL_Y} H ${checkCx - 15}`}
							stroke="var(--db-status-green)"
							strokeWidth={2.3}
						/>
						<circle cx={checkCx} cy={RAIL_Y} r={18} fill="var(--db-status-green)" className="sig-out-pulse" />
						<circle cx={checkCx} cy={RAIL_Y} r={14} fill="var(--db-status-green)" />
						<polyline points={`${checkCx - 5.5},${RAIL_Y + 0.5} ${checkCx - 1.5},${RAIL_Y + 4.5} ${checkCx + 6.5},${RAIL_Y - 4.5}`} stroke="var(--ui-bg)" strokeWidth={2.2} />
					</g>
					<text x={checkCx + 22} y={RAIL_Y - 2} fontSize="12.5" fontWeight="700" fill="var(--db-ink-strong)">
						{activeRecipe.name}
					</text>
					<text x={checkCx + 22} y={RAIL_Y + 15} fontSize="11" fontWeight="600" fill="var(--db-status-green)" fontFamily="var(--db-mono)">
						{rightScoreText}
					</text>

					{/* Floating External Harness Hot-Swap Callout Above 03 Harness — stays visible in BOTH standby (dashed) and active connected (solid)! */}
					{(() => {
						const extActive = selectedAdapter?.adapterId === 'external-harness-inject';
						const extSub = extActive
							? selectedAdapter?.presetKey
								? `--harness ${selectedAdapter.presetKey}`
								: '--harness bundle.json'
							: 'codex · claude-code · cursor';
						return (
							<g className={`sig-ext-callout${interactive ? ' sig-clickable' : ''}${extActive ? ' is-active' : ''}`} onClick={() => handleToggleLayer('harness')}>
								<rect
									x={SLOT_XS[2] - 102}
									y={14}
									width={204}
									height={42}
									rx={9}
									fill={extActive ? 'var(--db-primary)' : 'var(--ui-bg)'}
									stroke="var(--db-primary)"
									strokeWidth={1.5}
									strokeDasharray={extActive ? undefined : '4 3'}
								/>
								<rect x={SLOT_XS[2] - 10} y={53.5} width={20} height={4} rx={2} fill="var(--db-primary)" />
								<text x={SLOT_XS[2]} y={32} textAnchor="middle" fontSize="11.5" fontWeight="700" fill={extActive ? 'var(--ui-bg)' : 'var(--db-primary)'}>
									{lang === 'zh' ? '外部 Harness 注入' : 'External Harness'}
								</text>
								<text x={SLOT_XS[2]} y={47} textAnchor="middle" fontSize="9.5" fill={extActive ? 'var(--ui-bg)' : 'var(--db-muted)'} fillOpacity={extActive ? 0.88 : 1} fontFamily="var(--db-mono)">
									{extSub}
								</text>
								<g stroke="var(--db-primary)" strokeWidth={1.5} fill="none" strokeLinecap="round">
									<line
										x1={SLOT_XS[2]}
										y1={62}
										x2={SLOT_XS[2]}
										y2={RAIL_Y - HALF - 6}
										strokeDasharray={extActive ? undefined : '3 3'}
									/>
									<polyline points={`${SLOT_XS[2] - 4},${RAIL_Y - HALF - 11} ${SLOT_XS[2]},${RAIL_Y - HALF - 6} ${SLOT_XS[2] + 4},${RAIL_Y - HALF - 11}`} />
								</g>
							</g>
						);
					})()}

					{/* 6 Flat Swiss Modular Slots — Stable React keys for zero-flash smooth CSS morphing */}
					{LAYERS.map((layer, idx) => {
						const cx = SLOT_XS[idx];
						const bx = cx - HALF;
						const by = RAIL_Y - HALF;
						const slot = slotById[layer.id];
						const isActive = isLayerActive(layer.id);
						const isHarness = layer.id === 'harness';
						const isExpanded = expandedLayerId === layer.id;
						const isDocked = dockedLayerId === layer.id;
						const count = hooksById[layer.id]?.adapter_count ?? 0;

						// If user explicitly picked an adapter or preset in this layer, display its name immediately!
						const overrideSel = selectedAdapter?.layerId === layer.id ? selectedAdapter : null;
						const activeAdapter = slot?.adapters?.[0];
						const shortSub = overrideSel
							? (lang === 'zh' ? overrideSel.displayZh : overrideSel.displayEn) ||
								shortAdapterName(overrideSel.adapterId, overrideSel.adapterId, lang)
							: activeAdapter
								? shortAdapterName(activeAdapter.id, activeAdapter.name, lang)
								: lang === 'zh'
									? '未启用'
									: 'Bypassed';

						return (
							<g
								key={layer.id}
								className={`sig-slot sig-slot-d${idx}${interactive ? ' sig-clickable' : ''}${isActive ? ' is-active' : ' is-bypassed'}${isExpanded ? ' is-expanded' : ''}${isDocked ? ' is-docked' : ''}`}
								onClick={() => handleToggleLayer(layer.id)}
								role={interactive ? 'button' : undefined}
								tabIndex={interactive ? 0 : undefined}
								aria-expanded={interactive ? isExpanded : undefined}
								onKeyDown={(e) => {
									if (interactive && (e.key === 'Enter' || e.key === ' ')) {
										e.preventDefault();
										handleToggleLayer(layer.id);
									}
								}}
							>
								<rect
									x={bx - 4}
									y={by - 4}
									width={BOX_W + 8}
									height={BOX_H + 8}
									rx={14}
									fill="none"
									stroke={layer.color}
									strokeWidth={1.8}
									className="sig-slot-ring"
								/>

								{/* Bypassed dashed frame */}
								<g className="sig-slot-bypass">
									<rect
										x={bx}
										y={by}
										width={BOX_W}
										height={BOX_H}
										rx={11}
										fill="var(--ui-bg)"
										fillOpacity={0.85}
										stroke="var(--db-line)"
										strokeWidth={1.5}
										strokeDasharray="5 4"
									/>
									<rect x={bx + BOX_W - 21} y={by + 5} width={16} height={16} rx={5} fill="var(--db-tonal)" />
									<text x={bx + BOX_W - 13} y={by + 16.5} textAnchor="middle" fontSize="10" fontWeight="700" fontFamily="var(--db-mono)" fill="var(--db-muted)">
										{count}
									</text>
									<text x={cx} y={RAIL_Y + 4} textAnchor="middle" fontSize="11" fontWeight="600" fill="var(--db-muted)">
										{lang === 'zh' ? '跳过' : 'Skip'}
									</text>
								</g>

								{/* Active docked cartridge */}
								<g className="sig-slot-cartridge">
									<rect x={bx} y={by} width={BOX_W} height={BOX_H} rx={12} fill={layer.color} />
									<rect x={bx + 1} y={by + 1} width={BOX_W - 2} height={BOX_H - 2} rx={11} fill="none" stroke="rgba(255,255,255,0.22)" strokeWidth={1} />
									{isHarness && <rect x={cx - 12} y={by - 1.5} width={24} height={3.5} rx={1.5} fill="var(--db-primary)" />}
									<circle cx={bx} cy={RAIL_Y} r={2.8} fill="var(--ui-bg)" stroke={layer.color} strokeWidth={1.5} />
									<circle cx={bx + BOX_W} cy={RAIL_Y} r={2.8} fill="var(--ui-bg)" stroke={layer.color} strokeWidth={1.5} />
									<LayerIcon id={layer.id} cx={cx} cy={RAIL_Y + 2} />
									<rect x={bx + BOX_W - 21} y={by + 5} width={16} height={16} rx={5} fill="var(--ui-bg)" fillOpacity={0.94} />
									<text x={bx + BOX_W - 13} y={by + 16.5} textAnchor="middle" fontSize="10" fontWeight="700" fontFamily="var(--db-mono)" fill="var(--db-ink-strong)">
										{count}
									</text>
								</g>

								<text x={cx} y={RAIL_Y + HALF + 20} textAnchor="middle" fontSize="10.5" fontWeight="700" fontFamily="var(--db-mono)" fill="var(--db-muted)">
									{layer.step}
								</text>
								<text x={cx} y={RAIL_Y + HALF + 37} textAnchor="middle" fontSize="13" fontWeight="700" fill="var(--db-ink-strong)">
									{lang === 'zh' ? layer.zh : layer.en}
								</text>
								<text
									x={cx}
									y={RAIL_Y + HALF + 54}
									textAnchor="middle"
									fontSize="11"
									fontWeight={isActive ? '600' : '500'}
									fill={isExpanded || isDocked ? 'var(--db-primary)' : isActive ? 'var(--db-muted)' : 'var(--db-n5)'}
									className="sig-slot-sub"
								>
									{shortSub}
								</text>
							</g>
						);
					})}

					{/* Continuous Sequential Payload Beads gliding along #sig-active-path */}
					{!reducedMotion && continuousPathD && (
						<g key={continuousPathD} className="sig-beads" aria-hidden="true">
							{(['0s', '1.8s'] as const).map((begin) => (
								<g key={begin} className="sig-bead">
									<circle r={8.5} fill="var(--db-primary)" fillOpacity={0.22} />
									<circle r={3.8} fill="var(--db-primary)" stroke="#FFFFFF" strokeWidth={1.6} />
									<animateMotion dur="3.6s" begin={begin} repeatCount="indefinite">
										<mpath href="#sig-active-path" />
									</animateMotion>
								</g>
							))}
						</g>
					)}
				</svg>
			</div>

			{/* Clean Borderless 2-Column Technical Anatomy Shelf + Live Clickable Adapter Hot-Swap */}
			{interactive && expandedLayerId && LAYER_ANATOMY[expandedLayerId] && (() => {
				const layerMeta = LAYERS.find((l) => l.id === expandedLayerId)!;
				const anatomy = LAYER_ANATOMY[expandedLayerId];
				const presets = HOTSWAP_PRESETS[expandedLayerId] || [];
				const activeSlotAdapterId = slotById[expandedLayerId]?.adapters?.[0]?.id;
				return (
					<div
						className="sig-shelf"
						style={{ '--shelf-accent': expandedLayerColor } as Record<string, string>}
						role="region"
						aria-label={lang === 'zh' ? layerMeta.zh : layerMeta.en}
						onMouseEnter={pauseTour}
					>
						<span className="sig-shelf-pointer" style={{ left: `${pointerLeftPct}%` }} aria-hidden="true" />
						<div className="sig-tray-head">
							<div className="sig-tray-title">
								<span className="sig-tray-step" style={{ color: expandedLayerColor }}>
									{layerMeta.step}
								</span>
								<strong>{lang === 'zh' ? `${layerMeta.zh} 层 · 热插拔组件与实现机制` : `${layerMeta.en} Layer · Live Hot-Swap & Injection`}</strong>
							</div>
							<button type="button" className="sig-tray-close" onClick={() => setExpandedLayerId(null)}>
								{lang === 'zh' ? '收起' : 'Collapse'}
							</button>
						</div>

						{/* Live Clickable Adapter Hot-Swap Pills */}
						{(presets.length > 0 || expandedAdapters.length > 0) && (
							<div className="sig-hotswap-strip">
								<div className="sig-hotswap-head">
									<span className="sig-anatomy-label">
										{lang === 'zh' ? '点击组件即刻热插拔到上方轨道' : 'Click any cartridge to hot-swap live on the rail'}
									</span>
								</div>
								<div className="sig-swap-pills" role="group" aria-label={lang === 'zh' ? '可插拔组件列表' : 'Hot-swappable adapters'}>
									{presets.map((preset) => {
										const isPicked = selectedAdapter?.layerId === expandedLayerId && selectedAdapter?.presetKey === preset.key;
										return (
											<button
												key={preset.key}
												type="button"
												className={`sig-swap-pill is-featured${isPicked ? ' is-selected' : ''}`}
												aria-pressed={isPicked}
												onClick={() => handlePickAdapter(expandedLayerId, preset.adapterId, preset)}
											>
												<span className="sig-swap-dot" aria-hidden="true" />
												<span className="sig-swap-name">{lang === 'zh' ? preset.labelZh : preset.labelEn}</span>
												{preset.badge && <span className="sig-swap-tag">{preset.badge}</span>}
											</button>
										);
									})}
									{expandedAdapters.map((ad) => {
										const isPicked =
											selectedAdapter?.layerId === expandedLayerId
												? !selectedAdapter.presetKey && selectedAdapter.adapterId === ad.id
												: activeSlotAdapterId === ad.id;
										const isExt = ad.id === 'external-harness-inject';
										return (
											<button
												key={ad.id}
												type="button"
												className={`sig-swap-pill${isExt ? ' is-featured' : ''}${isPicked ? ' is-selected' : ''}`}
												aria-pressed={isPicked}
												title={CLEAN_CONTRACT[ad.id] || ad.contract}
												onClick={() => handlePickAdapter(expandedLayerId, ad.id)}
											>
												<span className="sig-swap-name">{shortAdapterName(ad.id, ad.name, lang)}</span>
												{ad.count > 0 && <span className="sig-swap-count">{ad.count}</span>}
											</button>
										);
									})}
								</div>
							</div>
						)}

						<div className="sig-anatomy-grid">
							<div className="sig-anatomy-col">
								<div className="sig-anatomy-label">{lang === 'zh' ? anatomy.pluggedTitleZh : anatomy.pluggedTitleEn}</div>
								<ul className="sig-plugged-list">
									{anatomy.plugged.map((item) => (
										<li key={item.name} className={item.highlight ? 'is-featured' : undefined}>
											<span className="sig-plugged-name">{item.name}</span>
											<span className="sig-plugged-desc">{lang === 'zh' ? item.descZh : item.descEn}</span>
										</li>
									))}
								</ul>
							</div>

							<div className="sig-anatomy-col sig-anatomy-how">
								<div className="sig-anatomy-label">{lang === 'zh' ? anatomy.howTitleZh : anatomy.howTitleEn}</div>
								<p className="sig-how-summary">{lang === 'zh' ? anatomy.howSummaryZh : anatomy.howSummaryEn}</p>
								<div className="sig-how-code-wrap">
									<div className="sig-how-code-head">{anatomy.codeTitle}</div>
									<pre className="sig-how-code">
										<code>{anatomy.codeSnippet}</code>
									</pre>
								</div>
								<a className="sig-inline-link sig-how-doc" href={link(anatomy.docHref, lang)}>
									<span>{lang === 'zh' ? `阅读 ${anatomy.docLabelZh}` : `Read ${anatomy.docLabelEn}`}</span>
									<ArrowRightIcon size={13} />
								</a>
							</div>
						</div>
					</div>
				);
			})()}

			{/* Single Clean Full-Width Metadata & Copy Strip */}
			<div className="sig-meta-strip">
				<div className="sig-meta-left">
					<span className="sig-meta-label">{lang === 'zh' ? '接口' : 'Contract'}</span>
					<code>{activeContract}</code>
					<span className="sig-meta-sep">·</span>
					<span className="sig-meta-label">{lang === 'zh' ? '代表基准' : 'Representative'}</span>
					<strong>{activeRecipe.name}</strong>
				</div>
				<div className="sig-meta-right">
					{activeRecipe.run_cmd && (
						<button type="button" className="sig-inline-action" onClick={copyCmd}>
							{copied ? <CheckIcon size={13} /> : <CopyIcon size={13} />}
							<span>{copied ? t.start.copied : lang === 'zh' ? '复制运行命令' : 'Copy run cmd'}</span>
						</button>
					)}
					<a className="sig-inline-link" href={link('arch/interfaces/', lang)}>
						<span>{lang === 'zh' ? '完整接口文档' : 'Full spec'}</span>
						<ArrowRightIcon size={13} />
					</a>
				</div>
			</div>
		</div>
	);
}

/** Geometry of the compact rail: `sm` (legacy drawer / tooltip size) and `lg` (detail-page recipe section). */
const MINI_GEOMETRY = {
	sm: { w: 408, h: 82, xs: [44, 108, 172, 236, 300, 364], y: 40, r: 15, step: 9, label: 9.5, labelDy: 30, sub: 0, lift: 23 },
	lg: { w: 760, h: 128, xs: [70, 194, 318, 442, 566, 690], y: 46, r: 22, step: 11, label: 12.5, labelDy: 42, sub: 10.5, lift: 30 },
} as const;

/** Compact 6-slot horizontal rail (canonical order: 数据 / 模型 / Harness / 容器底座 / 任务环境 / 评分器). */
export function MiniSignatureRail({ slots, lang, size = 'sm' }: { slots: RecipeSlot[]; lang: Lang; size?: 'sm' | 'lg' }) {
	const g = MINI_GEOMETRY[size];
	const slotById = Object.fromEntries(slots.map((s) => [s.id, s]));
	const { xs, y, r } = g;
	const activeIdx = LAYERS.map((l, i) => (slotById[l.id]?.active ? i : -1)).filter((i) => i >= 0);

	const segs: string[] = [];
	for (let k = 0; k < activeIdx.length - 1; k++) {
		const a = activeIdx[k];
		const b = activeIdx[k + 1];
		const x1 = xs[a] + r;
		const x2 = xs[b] - r;
		if (b === a + 1) {
			segs.push(`M ${x1} ${y} L ${x2} ${y}`);
		} else {
			const mid = (x1 + x2) / 2;
			const top = y - g.lift;
			segs.push(`M ${x1} ${y} C ${x1 + 12} ${y}, ${mid - 18} ${top}, ${mid} ${top} C ${mid + 18} ${top}, ${x2 - 12} ${y}, ${x2} ${y}`);
		}
	}

	return (
		<svg viewBox={`0 0 ${g.w} ${g.h}`} className={`mini-sig-svg mini-sig-${size}`} role="img" aria-label={lang === 'zh' ? '六层执行轨道' : 'Six-layer execution rail'}>
			<line x1={20} y1={y} x2={g.w - 20} y2={y} stroke="var(--db-rule)" strokeWidth={1} strokeDasharray="2 3" />
			<g fill="none" stroke="var(--db-ink-strong)" strokeWidth={size === 'lg' ? 2.2 : 1.8} strokeLinecap="round">
				{segs.map((d, i) => (
					<path key={i} d={d} />
				))}
			</g>
			{LAYERS.map((layer, idx) => {
				const cx = xs[idx];
				const slot = slotById[layer.id];
				const active = Boolean(slot?.active);
				const ad = slot?.adapters?.[0];
				const shortName = ad ? shortAdapterName(ad.id, ad.name, lang) : '';
				return (
					<g key={layer.id}>
						<title>{`${lang === 'zh' ? layer.zh : layer.en}${shortName ? ` · ${shortName}` : ''}`}</title>
						{active ? (
							<rect x={cx - r} y={y - r} width={r * 2} height={r * 2} rx={size === 'lg' ? 9 : 6} fill={layer.color} stroke="var(--db-ink-strong)" strokeWidth={1.1} />
						) : (
							<rect x={cx - r} y={y - r} width={r * 2} height={r * 2} rx={size === 'lg' ? 9 : 6} fill="var(--ui-bg)" stroke="var(--db-line)" strokeWidth={1.2} strokeDasharray="3 2" />
						)}
						<text x={cx} y={y + g.step * 0.38} textAnchor="middle" fontSize={g.step} fontWeight="700" fontFamily="var(--db-mono)" fill={active ? '#FFFFFF' : 'var(--db-muted)'}>
							{layer.step}
						</text>
						<text x={cx} y={y + g.labelDy} textAnchor="middle" fontSize={g.label} fontWeight="600" fill={active ? 'var(--db-ink-strong)' : 'var(--db-muted)'}>
							{lang === 'zh' ? layer.zh : layer.en}
						</text>
						{g.sub > 0 && shortName && (
							<text x={cx} y={y + g.labelDy + 17} textAnchor="middle" fontSize={g.sub} fontWeight="500" fill="var(--db-muted)">
								{shortName.length > 18 ? `${shortName.slice(0, 17)}…` : shortName}
							</text>
						)}
					</g>
				);
			})}
		</svg>
	);
}
