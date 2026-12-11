import { useEffect, useRef, useState, type KeyboardEvent } from 'react';
import { ui, type Lang } from '../i18n/ui';
import { link } from './data';
import { ArrowRightIcon, CheckIcon, CopyIcon } from './Icons';
import { PeekingMascot } from './PeekingMascot';

interface UsageStep {
	id: string;
	step: string;
	zhTitle: string;
	enTitle: string;
	zhDesc: string;
	enDesc: string;
	cmd: string;
	docHref: string;
	docZh: string;
	docEn: string;
}

const STEPS: UsageStep[] = [
	{
		id: 'install',
		step: '01',
		zhTitle: '安装与凭据隔离',
		enTitle: 'Install & Isolate Keys',
		zhDesc: '本地安装 CLI 与数据依赖，API Key 仅留在 .env 中，严禁写入配置文件或提交到仓库。',
		enDesc: 'Install the CLI and data extras, keeping API keys strictly in .env and never inside committed configs.',
		cmd: `python -m pip install -e '.[data]'\nprintf 'OPENAI_API_KEY=your_key\\n' > .env && chmod 600 .env\ndynbench models scan --url https://api.openai.com/v1 \\\n  --key-env OPENAI_API_KEY --write-config .local/models.toml`,
		docHref: 'start/quickstart/',
		docZh: '完整快速开始',
		docEn: 'Full Quickstart',
	},
	{
		id: 'pull',
		step: '02',
		zhTitle: '按需选定与非侵入懒加载',
		enTitle: 'Select & Lazy Pull',
		zhDesc: '按关键词搜索基准，env pull 仅下载选中的 1 到 2 个 benchmark 切片与所需底座镜像，绝不污染框架源码。',
		enDesc: 'Search benchmarks and pull only your selected 1 to 2 datasets and required base images into isolated cache.',
		cmd: `dynbench bench search webarena swe\ndynbench env pull --select webarena-pro-upstream --limit 2\ndynbench bench controls --select webarena-pro-upstream --limit 2`,
		docHref: 'arch/on-demand-data/',
		docZh: '按需数据与缓存说明',
		docEn: 'On-Demand Data Guide',
	},
	{
		id: 'run',
		step: '03',
		zhTitle: '统一运行与外部 Harness 注入',
		enTitle: 'Run & Inject Harness',
		zhDesc: '一套命令跑通任意题型，支持断点续跑、本地缓存复放，以及通过 --harness 热插拔外部 Agent。',
		enDesc: 'One command runs every kind with journal resume, local response caching, and hot-swappable --harness agents.',
		cmd: `dynbench bench run --select supergpqa-upstream \\\n  --config .local/models.toml --models <model_id> \\\n  --limit 2 --journal .local/run.jsonl --resume --cache v1\ndynbench bench run --select terminal-bench-2-0-upstream \\\n  --config .local/models.toml --models <model_id> \\\n  --harness examples/harnesses/mini-agent/harness.example.json \\\n  --journal .local/agent.jsonl`,
		docHref: 'arch/harnesses/',
		docZh: 'Harness 注入协议',
		docEn: 'Harness Protocol',
	},
	{
		id: 'sota',
		step: '04',
		zhTitle: '冻结面板与 SOTA-Fail 筛选',
		enTitle: 'Frozen Panel & SOTA-Fail',
		zhDesc: '按统一协议冻结模型面板，筛出全员未通过的 SOTA-Fail 候选并附带 95% 置信区间供维护者审核。',
		enDesc: 'Freeze panel protocol fingerprints and screen unanimous SOTA-Fail candidates with 95% Wilson intervals.',
		cmd: `dynbench sota panel --journal .local/run.jsonl \\\n  --panel <m1> <m2> --min-attempts 2 --output .local/panel.json\ndynbench sota screen --journal .local/run.jsonl \\\n  --frozen-panel .local/panel.json`,
		docHref: 'arch/sota-fail-sop/',
		docZh: 'SOTA-Fail 构建 SOP',
		docEn: 'SOTA-Fail SOP',
	},
];

export function QuickstartSection({ lang }: { lang: Lang }) {
	const t = ui[lang];
	const [activeId, setActiveId] = useState<string>('install');
	const [copied, setCopied] = useState(false);
	const copyTimer = useRef<number | null>(null);

	useEffect(() => {
		return () => {
			if (copyTimer.current) window.clearTimeout(copyTimer.current);
		};
	}, []);

	const active = STEPS.find((s) => s.id === activeId) || STEPS[0];

	const copyCmd = () => {
		navigator.clipboard?.writeText(active.cmd);
		setCopied(true);
		if (copyTimer.current) window.clearTimeout(copyTimer.current);
		copyTimer.current = window.setTimeout(() => setCopied(false), 1600);
	};

	const onTabKeyDown = (e: KeyboardEvent<HTMLElement>) => {
		const idx = STEPS.findIndex((s) => s.id === active.id);
		let next = -1;
		if (e.key === 'ArrowRight' || e.key === 'ArrowDown') next = (idx + 1) % STEPS.length;
		else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') next = (idx - 1 + STEPS.length) % STEPS.length;
		else if (e.key === 'Home') next = 0;
		else if (e.key === 'End') next = STEPS.length - 1;
		if (next >= 0) {
			e.preventDefault();
			const nextStep = STEPS[next];
			setActiveId(nextStep.id);
			setCopied(false);
			document.getElementById(`qs-tab-${nextStep.id}`)?.focus();
		}
	};

	return (
		<section className="ed-section qs-section" aria-labelledby="qs-title">
			<div className="ed-head-row">
				<div>
					<span className="db-eyebrow">{lang === 'zh' ? '使用指南 · 本地复现' : 'Quickstart · Local Usage'}</span>
					<h2 id="qs-title" className="ed-h2">
						{lang === 'zh' ? '四步上手，在本地跑通任意前沿基准' : 'Four steps to run any frontier benchmark locally'}
					</h2>
					<p className="ed-lead">
						{lang === 'zh'
							? '只拉取你关心的基准数据与构建层，凭据与原始回答严格留在本地，所有公开命令均输出结构化 JSON，人类与 Coding Agent 共用同一入口。'
							: 'Pull only the benchmarks you need, keep keys and raw answers strictly local, and share one structured JSON CLI between humans and coding agents.'}
					</p>
				</div>
				<a className="ed-more-link" href={link('arch/onboarding-sop/', lang)}>
					<span>{lang === 'zh' ? '查看接入与贡献 SOP' : 'Read Onboarding SOP'}</span>
					<ArrowRightIcon size={14} />
				</a>
			</div>

			<div className="qs-grid">
				<div className="qs-steps" role="tablist" aria-label={lang === 'zh' ? '使用步骤' : 'Usage steps'} onKeyDown={onTabKeyDown}>
					{STEPS.map((st) => {
						const isSel = st.id === active.id;
						return (
							<button
								key={st.id}
								id={`qs-tab-${st.id}`}
								type="button"
								role="tab"
								aria-selected={isSel}
								aria-controls="qs-tabpanel"
								tabIndex={isSel ? 0 : -1}
								className={`qs-step-btn${isSel ? ' active' : ''}`}
								onClick={() => {
									setActiveId(st.id);
									setCopied(false);
								}}
							>
								<span className="qs-step-num">{st.step}</span>
								<div>
									<div className="qs-step-title">{lang === 'zh' ? st.zhTitle : st.enTitle}</div>
									<div className="qs-step-desc">{lang === 'zh' ? st.zhDesc : st.enDesc}</div>
								</div>
							</button>
						);
					})}
				</div>

				<div className="qs-terminal-wrap">
					<PeekingMascot id="gpt" size="md" align="right" className="qs-peeking-mascot" />
					<div id="qs-tabpanel" className="qs-terminal" role="tabpanel" aria-labelledby={`qs-tab-${active.id}`}>
						<div className="qs-term-head">
							<span className="qs-term-label">
								{active.step} · {lang === 'zh' ? active.zhTitle : active.enTitle}
							</span>
							<button type="button" className="sig-inline-action" onClick={copyCmd}>
								{copied ? <CheckIcon size={13} /> : <CopyIcon size={13} />}
								<span>{copied ? t.start.copied : t.start.copy}</span>
							</button>
						</div>
						<pre className="qs-code">
							<code>{active.cmd}</code>
						</pre>
						<div className="qs-term-foot">
							<a href={link(active.docHref, lang)}>
								<span>{lang === 'zh' ? active.docZh : active.docEn}</span>
								<ArrowRightIcon size={13} />
							</a>
							<a href={link('arch/site-data-contract/', lang)}>
								<span>{lang === 'zh' ? '公私配置边界说明' : 'Public vs Private Boundary'}</span>
								<ArrowRightIcon size={13} />
							</a>
							<a href={link('contribute/agent-native/', lang)}>
								<span>{lang === 'zh' ? '如何贡献新基准' : 'How to Contribute'}</span>
								<ArrowRightIcon size={13} />
							</a>
						</div>
					</div>
				</div>
			</div>
		</section>
	);
}
