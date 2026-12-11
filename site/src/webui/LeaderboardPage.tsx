import { useEffect, useMemo, useState } from 'react';
import { ui, type Lang } from '../i18n/ui';
import {
	useLeaderboardData,
	type CrossBenchmarkRadar,
	type IssueRecord,
	type IssueTask,
	type LeaderboardCollection,
	type PageBootstrap,
	type StatusFlowItem,
	type TileStatus,
} from './dataClient';
import { ArrowRightIcon, SearchIcon } from './Icons';
import { PeekingMascot } from './PeekingMascot';

type CollectionKey = 'sota-fail' | 'evolving';
// High-contrast 3-model categorical palette: Terracotta Rose, Observatory Cobalt, Ochre Gold
const MODEL_COLORS = ['#B84F58', '#2F5A82', '#B97D14'];

function pct(v: number): string {
	return `${Math.round(v * 1000) / 10}%`;
}

const SHORT_AREA_ZH: Record<string, string> = {
	knowledge: '科学',
	swe: 'SWE',
	code: '代码',
	math: '数学',
	multimodal: '多模态',
	factual: '事实',
	instruction: '指令',
	gui: 'GUI',
	agent: '智能体',
};

const SHORT_AREA_EN: Record<string, string> = {
	knowledge: 'Science',
	swe: 'SWE',
	code: 'Code',
	math: 'Math',
	multimodal: 'Vision',
	factual: 'Factual',
	instruction: 'Instruct',
	gui: 'GUI',
	agent: 'Agent',
};

function shortArea(area: string, lang: Lang): string {
	return (lang === 'zh' ? SHORT_AREA_ZH[area] : SHORT_AREA_EN[area]) || area;
}

function localizeVerdict(v: string, lang: Lang): string {
	const mapZh: Record<string, string> = { verified: '核验通过', rejected: '核验未通过', disputed: '存在争议', submitted: '待核验' };
	const mapEn: Record<string, string> = { verified: 'Verified', rejected: 'Rejected', disputed: 'Disputed', submitted: 'Submitted' };
	return (lang === 'zh' ? mapZh[v] : mapEn[v]) || v;
}

/** 8-Axis Interactive SVG Radar Chart for cross-benchmark real scores. */
/** Dual-Mode SVG Radar: 8-Domain Aggregate OR Fine-Grained Per-Benchmark Multi-Dimension Radar (24 spokes). */
function RadarChart({
	radar,
	lang,
	hiddenModels,
	toggleModel,
}: {
	radar: CrossBenchmarkRadar;
	lang: Lang;
	hiddenModels: Set<string>;
	toggleModel: (m: string) => void;
}) {
	const [granularity, setGranularity] = useState<'area' | 'benchmark'>('area');
	const [hoveredSpoke, setHoveredSpoke] = useState<string | null>(null);

	const benchDims = radar.benchmark_dimensions || [];
	const isFine = granularity === 'benchmark' && benchDims.length >= 6;
	const dims = isFine ? benchDims : radar.dimensions;
	const n = dims.length;
	if (n < 3) return null;

	const cx = 215;
	const cy = 178;
	const radius = isFine ? 104 : 112;
	const rings = [0.25, 0.5, 0.75, 1.0];

	const angleOf = (idx: number) => -Math.PI / 2 + (2 * Math.PI * idx) / n;
	const pointOf = (idx: number, ratio: number) => {
		const a = angleOf(idx);
		return { x: cx + Math.cos(a) * radius * ratio, y: cy + Math.sin(a) * radius * ratio };
	};
	const ringPolygon = (r: number) => dims.map((_, i) => `${pointOf(i, r).x.toFixed(1)},${pointOf(i, r).y.toFixed(1)}`).join(' ');

	const activeDim = hoveredSpoke ? dims.find((d) => d.id === hoveredSpoke) : dims[0];

	return (
		<div className="viz-surface radar-card-wrap">
			<div className="radar-mode-bar">
				<span className="radar-mode-label">
					{isFine
						? lang === 'zh'
							? `单基准细粒度雷达 · ${n} 维`
							: `Per-Benchmark Radar · ${n} axes`
						: lang === 'zh'
							? `能力领域聚合雷达 · ${n} 维`
							: `Domain Radar · ${n} axes`}
				</span>
				{benchDims.length >= 6 && (
					<div className="lb2-sub-tabs" role="tablist" aria-label={lang === 'zh' ? '雷达维度粒度' : 'Radar granularity'}>
						<button
							type="button"
							role="tab"
							aria-selected={!isFine}
							className={`lb2-sub-tab${!isFine ? ' active' : ''}`}
							onClick={() => {
								setGranularity('area');
								setHoveredSpoke(null);
							}}
						>
							{lang === 'zh' ? '能力领域' : 'Domains'}
						</button>
						<button
							type="button"
							role="tab"
							aria-selected={isFine}
							className={`lb2-sub-tab${isFine ? ' active' : ''}`}
							onClick={() => {
								setGranularity('benchmark');
								setHoveredSpoke(benchDims[0]?.id || null);
							}}
						>
							{lang === 'zh' ? `细粒度 ${benchDims.length} 维` : `${benchDims.length} Benches`}
						</button>
					</div>
				)}
			</div>

			<svg viewBox="0 0 430 356" width="100%" style={{ maxWidth: 432, height: 'auto', display: 'block', margin: '0 auto' }} role="img" aria-label={ui[lang].lb2.radarTitle}>
				{rings.map((r) => {
					const tickAngle = -Math.PI / 2 + 0.24;
					const tx = cx + Math.cos(tickAngle) * radius * r;
					const ty = cy + Math.sin(tickAngle) * radius * r;
					return (
						<g key={r}>
							<polygon
								points={ringPolygon(r)}
								fill="none"
								stroke="var(--db-rule)"
								strokeWidth={r === 1 ? 1.1 : 0.75}
								strokeDasharray={r === 1 ? undefined : '3 3'}
							/>
							<text
								x={tx}
								y={ty + 3}
								textAnchor="middle"
								fontSize="8.0"
								fontFamily="var(--db-mono)"
								fill="var(--db-muted)"
								style={{ paintOrder: 'stroke', stroke: 'var(--db-tonal)', strokeWidth: 4.5, strokeLinejoin: 'round' }}
							>
								{Math.round(r * 100)}%
							</text>
						</g>
					);
				})}
				{dims.map((d, i) => {
					const end = pointOf(i, 1);
					const lbl = pointOf(i, isFine ? 1.21 : 1.24);
					const anchor = Math.abs(lbl.x - cx) < 14 ? 'middle' : lbl.x > cx ? 'start' : 'end';
					const isHot = hoveredSpoke === d.id;
					const cleanLbl = d.label.replace(/\s*[（(]([^）)]+)[）)]/g, ' · $1').trim();
					const shortLbl = isFine && cleanLbl.length > 13 ? `${cleanLbl.slice(0, 12)}…` : cleanLbl;
					return (
						<g
							key={d.id}
							role="button"
							tabIndex={0}
							style={{ cursor: 'pointer', outline: 'none' }}
							onMouseEnter={() => setHoveredSpoke(d.id)}
							onClick={() => setHoveredSpoke(d.id)}
							onKeyDown={(e) => {
								if (e.key === 'Enter' || e.key === ' ') {
									e.preventDefault();
									setHoveredSpoke(d.id);
								}
							}}
						>
							<line
								x1={cx}
								y1={cy}
								x2={end.x}
								y2={end.y}
								stroke={isHot ? 'var(--db-primary)' : 'var(--db-rule)'}
								strokeWidth={isHot ? 1.6 : isFine ? 0.65 : 0.85}
							/>
							<text
								x={lbl.x}
								y={lbl.y + 3}
								textAnchor={anchor}
								fontSize={isFine ? '8.0' : '10.5'}
								fontWeight={isHot ? '750' : isFine ? '560' : '600'}
								fill={isHot ? 'var(--db-primary)' : 'var(--db-ink)'}
							>
								{shortLbl}
							</text>
						</g>
					);
				})}
				{radar.models.map((m, mi) => {
					if (hiddenModels.has(m.model)) return null;
					const color = MODEL_COLORS[mi % MODEL_COLORS.length];
					const lowCov = m.benchmarks_count < 30;
					const pts = dims.map((d, i) => {
						const s = isFine ? m.benchmark_scores?.[d.id] : m.scores[d.id];
						const measured = Boolean(s && s.tasks > 0);
						return { p: measured && s ? pointOf(i, Math.max(0.04, s.rate)) : null, measured };
					});
					const allMeasured = pts.every((x) => x.measured && x.p);
					// Build contiguous measured runs (never plunge unmeasured N/A axes to 0%)
					const runs: { x: number; y: number }[][] = [];
					if (!allMeasured) {
						let cur: { x: number; y: number }[] = [];
						for (let i = 0; i < pts.length; i++) {
							if (pts[i].measured && pts[i].p) {
								cur.push(pts[i].p!);
							} else if (cur.length > 0) {
								runs.push(cur);
								cur = [];
							}
						}
						if (cur.length > 0) runs.push(cur);
						if (runs.length > 1 && pts[0].measured && pts[pts.length - 1].measured) {
							runs[0] = [...runs[runs.length - 1], ...runs[0]];
							runs.pop();
						}
					}
					return (
						<g key={m.model}>
							{allMeasured ? (
								<polygon
									points={pts.map((x) => `${x.p!.x.toFixed(1)},${x.p!.y.toFixed(1)}`).join(' ')}
									fill={color}
									fillOpacity={lowCov ? 0.04 : 0.09}
									stroke={color}
									strokeWidth={lowCov ? 1.6 : isFine ? 1.75 : 2.1}
									strokeDasharray={lowCov ? '4 3' : undefined}
								/>
							) : (
								runs
									.filter((run) => run.length >= 2)
									.map((run, ri) => (
										<polyline
											key={ri}
											points={run.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(' ')}
											fill="none"
											stroke={color}
											strokeWidth={lowCov ? 1.65 : isFine ? 1.8 : 2.0}
											strokeDasharray={lowCov ? '4 3' : undefined}
											strokeLinecap="round"
											strokeLinejoin="round"
										/>
									))
							)}
							{pts.map((x, idx) =>
								x.measured && x.p ? (
									<circle
										key={dims[idx].id}
										cx={x.p.x}
										cy={x.p.y}
										r={isFine ? 2.6 : lowCov ? 3.2 : 3.4}
										fill={lowCov ? 'var(--db-tonal)' : color}
										stroke={lowCov ? color : 'var(--ui-bg)'}
										strokeWidth={lowCov ? 1.6 : 1.1}
									/>
								) : null,
							)}
						</g>
					);
				})}
			</svg>

			{isFine && (
				<div className="viz-footnote" style={{ textAlign: 'center', marginTop: '0.15rem', marginBottom: '0.45rem' }}>
					{lang === 'zh' ? '仅绘制实测基准，未测维度留空不记作 0%' : 'Only measured benchmarks plotted, unmeasured axes omitted'}
				</div>
			)}

			{isFine && activeDim && (
				<div className="radar-spoke-readout">
					<strong>{activeDim.label.replace(/\s*[（(]([^）)]+)[）)]/g, ' · $1').trim()}</strong>
					<div className="radar-spoke-vals">
						{radar.models.map((m, mi) => {
							if (hiddenModels.has(m.model)) return null;
							const s = m.benchmark_scores?.[activeDim.id];
							const color = MODEL_COLORS[mi % MODEL_COLORS.length];
							return (
								<span key={m.model}>
									<i className="db-dot" style={{ background: color, marginRight: 0 }} />
									<span>{m.model}</span>
									<b>{s ? `${Math.round(s.rate * 100)}%` : '—'}</b>
								</span>
							);
						})}
					</div>
				</div>
			)}

			<div className="viz-legend">
				{radar.models.map((m, mi) => {
					const color = MODEL_COLORS[mi % MODEL_COLORS.length];
					const hidden = hiddenModels.has(m.model);
					const lowCov = m.benchmarks_count < 30;
					return (
						<button
							key={m.model}
							type="button"
							className={`viz-legend-btn${hidden ? ' off' : ''}`}
							onClick={() => toggleModel(m.model)}
						>
							<span
								className="db-dot"
								style={
									lowCov
										? { background: 'transparent', border: `2px solid ${color}`, marginRight: 0 }
										: { background: color, marginRight: 0 }
								}
							/>
							<span>{m.model}</span>
						</button>
					);
				})}
			</div>
		</div>
	);
}

/** Visual 95% Wilson CI Forest / Lollipop Range Chart with coverage transparency & non-occluding domain dots. */
function CiRangeChart({
	radar,
	lang,
	hiddenModels,
}: {
	radar: CrossBenchmarkRadar;
	lang: Lang;
	hiddenModels: Set<string>;
}) {
	const visibleModels = radar.models.filter((m) => !hiddenModels.has(m.model));
	const ticks = [0, 0.25, 0.5, 0.75, 1];
	const maxBenches = Math.max(162, ...radar.models.map((m) => m.benchmarks_count));

	return (
		<div className="viz-surface">
			{/* Overall Pass Rate + 95% Wilson CI + Benchmark Coverage Bar (prevents Simpson's paradox misreading) */}
			<div className="ci-block">
				<div className="ci-head">
					<span>{lang === 'zh' ? '综合通过率与 95% 置信区间' : 'Overall Pass Rate & 95% Wilson CI'}</span>
					<span className="ci-axis-label">0% — 100%</span>
				</div>
				<div className="ci-rows">
					{radar.models.map((m, mi) => {
						if (hiddenModels.has(m.model)) return null;
						const color = MODEL_COLORS[mi % MODEL_COLORS.length];
						const leftPct = m.ci95[0] * 100;
						const widthPct = Math.max(1.2, (m.ci95[1] - m.ci95[0]) * 100);
						const ratePct = m.overall_rate * 100;
						const covPct = Math.min(100, (m.benchmarks_count / maxBenches) * 100);
						const lowCov = m.benchmarks_count < 30;
						return (
							<div key={m.model} className="ci-row">
								<div className="ci-row-meta">
									<span className="ci-model-name">
										<i
											className="db-dot"
											style={
												lowCov
													? { background: 'transparent', border: `2px solid ${color}` }
													: { background: color }
											}
										/>
										{m.model}
										{lowCov && (
											<span className="ci-cov-warn">
												{lang === 'zh' ? '低覆盖切片' : 'Small slice'}
											</span>
										)}
									</span>
									<span className="ci-model-stat">
										<strong>{pct(m.overall_rate)}</strong> · {m.passed}/{m.tasks} ·{' '}
										<span title={lang === 'zh' ? '已覆盖基准占 T0 比例' : 'Benchmarks covered'}>
											{m.benchmarks_count}/{maxBenches} {lang === 'zh' ? '基准' : 'benches'}
										</span>
									</span>
								</div>
								<div className="ci-track">
									{ticks.map((tk) => (
										<span key={tk} className="ci-gridline" style={{ left: `calc(7px + (100% - 14px) * ${tk})` }} />
									))}
									<span
										className="ci-whisker"
										style={{
											left: `calc(7px + (100% - 14px) * ${leftPct / 100})`,
											width: `calc((100% - 14px) * ${widthPct / 100})`,
											background: color,
										}}
									/>
									<span
										className={`ci-dot${lowCov ? ' hollow' : ''}`}
										style={{
											left: `calc(7px + (100% - 14px) * ${ratePct / 100})`,
											background: lowCov ? 'var(--ui-bg)' : color,
											borderColor: color,
										}}
									/>
								</div>
								<div className="ci-cov-row">
									<div className="ci-cov-bar" title={`${m.benchmarks_count} / ${maxBenches}`}>
										<span style={{ width: `${Math.max(4, covPct)}%`, background: color }} />
									</div>
									<span className="ci-cov-pct">
										{lang === 'zh' ? '覆盖' : 'Cov'} {Math.round(covPct)}%
									</span>
								</div>
							</div>
						);
					})}
				</div>
			</div>

			{/* Per-Domain Visual Dot Strip Comparison (smart beeswarm vertical dodge + hollow rings for low-coverage slices) */}
			<div className="ci-block" style={{ marginTop: '1.4rem' }}>
				<div className="ci-head">
					<span>{lang === 'zh' ? '各能力领域实测分布' : 'Per-Domain Measured Distribution'}</span>
					<span className="ci-axis-label">{lang === 'zh' ? '区间范围' : 'Range'}</span>
				</div>
				<div className="ci-domain-list">
					{radar.dimensions.map((d) => {
						const rowPts = visibleModels
							.map((m) => {
								const s = m.scores[d.id];
								if (!s || s.tasks <= 0) return null;
								const mi = radar.models.findIndex((x) => x.model === m.model);
								return { m, mi, s, lowCov: m.benchmarks_count < 30 };
							})
							.filter((x): x is NonNullable<typeof x> => x !== null)
							.sort((a, b) => a.s.rate - b.s.rate);

						// Compute deterministic vertical dodge offsets ONLY when neighboring dots are within 4.5%
						const offsets = rowPts.map(() => 0);
						for (let i = 1; i < rowPts.length; i++) {
							if (Math.abs(rowPts[i].s.rate - rowPts[i - 1].s.rate) < 0.05) {
								if (offsets[i - 1] === 0) {
									offsets[i - 1] = -4.5;
									offsets[i] = 4.5;
								} else {
									offsets[i] = offsets[i - 1] > 0 ? -4.5 : 4.5;
								}
							}
						}

						const vals = rowPts.map((x) => x.s.rate);
						const rangeLabel =
							vals.length === 0
								? '—'
								: vals.length === 1 || Math.round(Math.min(...vals) * 100) === Math.round(Math.max(...vals) * 100)
									? `${Math.round(vals[0] * 100)}%`
									: `${Math.round(Math.min(...vals) * 100)}–${Math.round(Math.max(...vals) * 100)}%`;

						return (
							<div key={d.id} className="ci-domain-row">
								<span className="ci-domain-label">{d.label}</span>
								<div className="ci-track slim">
									{ticks.map((tk) => (
										<span key={tk} className="ci-gridline" style={{ left: `calc(7px + (100% - 14px) * ${tk})` }} />
									))}
									{rowPts.map((pt, idx) => {
										const color = MODEL_COLORS[pt.mi % MODEL_COLORS.length];
										return (
											<span
												key={pt.m.model}
												className={`ci-dot${pt.lowCov ? ' hollow' : ''}`}
												style={{
													left: `calc(7px + (100% - 14px) * ${pt.s.rate})`,
													top: `calc(50% + ${offsets[idx]}px)`,
													background: pt.lowCov ? 'var(--ui-bg)' : color,
													borderColor: color,
												}}
												title={`${pt.m.model} · ${d.label}: ${pct(pt.s.rate)} · ${pt.s.passed}/${pt.s.tasks}`}
											/>
										);
									})}
								</div>
								<span className="ci-domain-val">{rangeLabel}</span>
							</div>
						);
					})}
				</div>
				<div className="ci-axis-ticks" aria-hidden="true">
					<span />
					<div className="ci-axis-tick-row">
						<span>0%</span>
						<span>25%</span>
						<span>50%</span>
						<span>75%</span>
						<span>100%</span>
					</div>
					<span />
				</div>
			</div>
		</div>
	);
}

export function LeaderboardPage({ boot }: { boot: PageBootstrap }) {
	const lang = boot.lang;
	const t = ui[lang];
	const { data, error, refresh } = useLeaderboardData(boot);

	const [capView, setCapView] = useState<'radar' | 'ranking' | 'harness'>('radar');
	const [capSort, setCapSort] = useState<'rate' | 'solved' | 'coverage'>('rate');
	const [activeCol, setActiveCol] = useState<CollectionKey>('sota-fail');
	const [demoMode, setDemoMode] = useState(false);
	const [statusFilter, setStatusFilter] = useState<TileStatus | 'all'>('all');
	const [selectedIssueId, setSelectedIssueId] = useState<string>('');
	const [selectedTaskId, setSelectedTaskId] = useState<string>('');
	const [regView, setRegView] = useState<'org' | 'user'>('org');
	const [selView, setSelView] = useState<'area' | 'bench'>('area');
	const [hiddenModels, setHiddenModels] = useState<Set<string>>(new Set());
	const [harnessFilter, setHarnessFilter] = useState<string>('all');
	const [rankQuery, setRankQuery] = useState<string>('');
	const [rankExpanded, setRankExpanded] = useState<boolean>(false);
	const [taskQuery, setTaskQuery] = useState<string>('');
	const [taskPage, setTaskPage] = useState<number>(1);
	const PAGE_SIZE = 12;

	useEffect(() => {
		if (typeof window === 'undefined') return;
		const params = new URLSearchParams(window.location.search);
		const col = params.get('collection');
		if (col === 'sota-fail' || col === 'evolving') setActiveCol(col);
	}, []);

	const activeCollection: LeaderboardCollection | undefined = useMemo(() => {
		if (!data) return undefined;
		if (demoMode && data.demo) return data.demo[activeCol];
		return data.collections?.[activeCol];
	}, [data, activeCol, demoMode]);

	const issues: IssueRecord[] = activeCollection?.issues || [];
	const currentIssue: IssueRecord | undefined = useMemo(() => {
		if (issues.length === 0) return undefined;
		return issues.find((i) => i.issue_id === selectedIssueId) || issues[0];
	}, [issues, selectedIssueId]);

	const selectedTask: IssueTask | undefined = useMemo(() => {
		if (!currentIssue || currentIssue.tasks.length === 0) return undefined;
		return currentIssue.tasks.find((task) => task.task_id === selectedTaskId) || currentIssue.tasks[0];
	}, [currentIssue, selectedTaskId]);

	const statusFlow: StatusFlowItem[] = data?.status_flow || [
		{ id: 'unsolved', color: 'gray', label: lang === 'zh' ? '未解决' : 'Unsolved' },
		{ id: 'submitted', color: 'red', label: lang === 'zh' ? '待核验' : 'Submitted' },
		{ id: 'disputed', color: 'amber', label: lang === 'zh' ? '存在争议' : 'Disputed' },
		{ id: 'verified', color: 'green', label: lang === 'zh' ? '核验通过' : 'Verified' },
	];
	const statusLabel = (st: TileStatus) => statusFlow.find((s) => s.id === st)?.label || st;
	const areaLabels = data?.area_labels || t.areas;

	const toggleModel = (model: string) => {
		setHiddenModels((prev) => {
			const next = new Set(prev);
			if (next.has(model)) next.delete(model);
			else next.add(model);
			return next;
		});
	};

	const switchCollection = (col: CollectionKey) => {
		setActiveCol(col);
		setSelectedIssueId('');
		setSelectedTaskId('');
	};

	const totalIssueTasks = currentIssue?.total_tasks || 0;

	const sortedCapModels = useMemo(() => {
		const list = [...(data?.cross_benchmark?.models || [])];
		list.sort((a, b) => {
			if (capSort === 'solved') return b.passed - a.passed || b.overall_rate - a.overall_rate;
			if (capSort === 'coverage') return b.benchmarks_count - a.benchmarks_count || b.overall_rate - a.overall_rate;
			return b.overall_rate - a.overall_rate || b.benchmarks_count - a.benchmarks_count;
		});
		return list;
	}, [data?.cross_benchmark, capSort]);
	const maxCapBenches = useMemo(
		() => Math.max(162, ...(data?.cross_benchmark?.models || []).map((m) => m.benchmarks_count)),
		[data?.cross_benchmark],
	);

	return (
		<>
			{/* Borderless Editorial Header */}
			<section className="page-head-clean" aria-labelledby="lb-title">
				<div className="page-head-row">
					<div>
						<span className="db-eyebrow">{t.lb2.eyebrow}</span>
						<h1 id="lb-title" className="page-display">
							{t.lb2.title}
						</h1>
						<p className="ed-lead">
							{lang === 'zh'
								? '以模型跨基准真实能力为核心呈现，支持在能力雷达、综合能力排榜与 Harness 组合视角之间同级切换，下方持续追踪 SOTA-Fail 与 Evolving 动态榜单。'
								: 'Model capability comes first: compare frontier models across equal-level radar, capability ranking, and harness views, followed by live SOTA-Fail and Evolving tracks.'}
						</p>
					</div>
					<button
						type="button"
						role="switch"
						aria-checked={demoMode}
						className={`lb2-demo-switch${demoMode ? ' active' : ''}`}
						onClick={() => {
							setDemoMode((d) => !d);
							setHarnessFilter('all');
							setSelectedIssueId('');
							setSelectedTaskId('');
							setTaskPage(1);
						}}
					>
						<span>{t.lb2.demoToggle}</span>
						<span className="lb2-switch-pill" aria-hidden="true" />
					</button>
				</div>
			</section>

			{error && (
				<p className="error-note">
					{t.status.loadError}: {error}{' '}
					<button type="button" className="db-btn db-btn-plain" onClick={refresh}>
						{t.status.retry}
					</button>
				</p>
			)}

			{demoMode && (
				<div className="lb2-demo-banner" role="status">
					<span>
						<strong>{t.lb2.demoBadge}</strong> · {t.lb2.demoOnBanner}
					</span>
					<button
						type="button"
						className="db-ctrl-btn"
						onClick={() => {
							setDemoMode(false);
							setHarnessFilter('all');
							setTaskPage(1);
						}}
					>
						{t.lb2.demoExit}
					</button>
				</div>
			)}

			{/* PRIMARY SECTION (TOP): Model Capability Observatory — Equal-Level Peer Views (Radar / Capability Ranking / Harness) */}
			{data?.cross_benchmark && data.cross_benchmark.models.length > 0 && (
				<section className="lb2-primary-cap" aria-labelledby="radar-title">
					<div className="lb-cap-head">
						<div className="lb-view-switcher" role="tablist" aria-label={lang === 'zh' ? '能力对比视角' : 'Capability comparison view'}>
							<button
								type="button"
								role="tab"
								aria-selected={capView === 'radar'}
								className={`lb-view-tab${capView === 'radar' ? ' active' : ''}`}
								onClick={() => setCapView('radar')}
							>
								{lang === 'zh' ? '能力雷达与置信区间' : 'Radar & 95% CI'}
							</button>
							<button
								type="button"
								role="tab"
								aria-selected={capView === 'ranking'}
								className={`lb-view-tab${capView === 'ranking' ? ' active' : ''}`}
								onClick={() => setCapView('ranking')}
							>
								{lang === 'zh' ? '按通过率与解决数排榜' : 'Pass Rate & Solved'}
							</button>
							<button
								type="button"
								role="tab"
								aria-selected={capView === 'harness'}
								className={`lb-view-tab${capView === 'harness' ? ' active' : ''}`}
								onClick={() => setCapView('harness')}
							>
								{lang === 'zh' ? 'Harness 组合视角' : 'Harness View'}
							</button>
						</div>
						<span id="radar-title" className="lb-cap-meta">
							{demoMode && capView === 'harness'
								? lang === 'zh'
									? '示例演示数据 · 非正式结果'
									: 'Demo preview · non-official data'
								: capView === 'harness'
									? lang === 'zh'
										? '真实跨基准实测 · 按模型与 Harness 组合聚合'
										: 'Live cross-benchmark runs · grouped by model & harness'
									: lang === 'zh'
										? '真实跨基准实测 · 95% 威尔逊置信区间'
										: 'Live cross-benchmark runs · 95% Wilson CI'}
						</span>
					</div>

					<div className="lb2-radar-grid-wrap">
						<PeekingMascot id="gemini" size="md" align="right" className="lb2-peeking-mascot" />

						{capView === 'radar' && (
							<div className="lb2-radar-grid">
								<RadarChart radar={data.cross_benchmark} lang={lang} hiddenModels={hiddenModels} toggleModel={toggleModel} />
								<CiRangeChart radar={data.cross_benchmark} lang={lang} hiddenModels={hiddenModels} />
							</div>
						)}

						{capView === 'ranking' && (
							<div className="viz-surface">
								<div className="lb-sort-row">
									<span className="lb-sort-label">
										{lang === 'zh'
											? '真实跨基准实测汇总 · 点击切换排序维度，低覆盖切片已显式标注'
											: 'Real cross-benchmark measurements · switch sort key below, low-coverage slices flagged'}
									</span>
									<div className="lb2-sub-tabs" role="group" aria-label={lang === 'zh' ? '排序指标' : 'Sort metric'}>
										<button type="button" className={`lb2-sub-tab${capSort === 'rate' ? ' active' : ''}`} onClick={() => setCapSort('rate')}>
											{lang === 'zh' ? '按综合通过率' : 'Pass Rate'}
										</button>
										<button type="button" className={`lb2-sub-tab${capSort === 'solved' ? ' active' : ''}`} onClick={() => setCapSort('solved')}>
											{lang === 'zh' ? '按实测解决题数' : 'Solved Count'}
										</button>
										<button type="button" className={`lb2-sub-tab${capSort === 'coverage' ? ' active' : ''}`} onClick={() => setCapSort('coverage')}>
											{lang === 'zh' ? '按覆盖基准数' : 'Coverage'}
										</button>
									</div>
								</div>
								<div className="db-table-wrap">
									<table className="db-table">
										<thead>
											<tr>
												<th>#</th>
												<th>{lang === 'zh' ? '模型' : 'Model'}</th>
												<th>{lang === 'zh' ? '综合通过率' : 'Pass Rate'}</th>
												<th>{lang === 'zh' ? '95% 置信区间' : '95% Wilson CI'}</th>
												<th>{lang === 'zh' ? '实测解决 / 总题数' : 'Solved / Total'}</th>
												<th>{lang === 'zh' ? '覆盖基准' : 'Benchmarks'}</th>
											</tr>
										</thead>
										<tbody>
											{sortedCapModels.map((m, idx) => {
												const lowCov = m.benchmarks_count < 30;
												return (
													<tr key={m.model}>
														<td>#{idx + 1}</td>
														<td>
															<strong>{m.model}</strong>
															{lowCov && (
																<span className="ci-cov-warn" style={{ marginLeft: '0.45rem' }}>
																	{lang === 'zh' ? '低覆盖切片' : 'Low coverage'}
																</span>
															)}
														</td>
														<td>
															<div className="lb-rank-bar-cell">
																<strong>{pct(m.overall_rate)}</strong>
																<div className="db-bar-track">
																	<div
																		className={`db-bar-fill ${lowCov ? 'low-cov' : 'primary'}`}
																		style={{ width: `${m.overall_rate * 100}%` }}
																	/>
																</div>
															</div>
														</td>
														<td>
															<code>
																{pct(m.ci95[0])} – {pct(m.ci95[1])}
															</code>
														</td>
														<td>
															<strong>{m.passed}</strong> / {m.tasks}
														</td>
														<td>
															{m.benchmarks_count} / {maxCapBenches}
														</td>
													</tr>
												);
											})}
										</tbody>
									</table>
								</div>
							</div>
						)}

						{capView === 'harness' && (() => {
							const demoRows = data?.demo?.scalable_ranking || [];
							const activeRows = demoMode
								? demoRows
								: sortedCapModels.map((m) => ({
										model: m.model,
										harness: 'native',
										org: lang === 'zh' ? '真实协议实测' : 'Live protocol',
										passed: m.passed,
										tasks: m.tasks,
										rate: m.overall_rate,
										benchmarks_count: m.benchmarks_count,
										total_benchmarks: maxCapBenches,
									}));
							const harnesses = Array.from(new Set(activeRows.map((r) => r.harness)));
							const q = rankQuery.trim().toLowerCase();
							const filteredRows = activeRows
								.filter((r) => {
									if (harnessFilter !== 'all' && r.harness !== harnessFilter) return false;
									if (q && !r.model.toLowerCase().includes(q) && !r.harness.toLowerCase().includes(q) && !r.org.toLowerCase().includes(q)) return false;
									return true;
								})
								.sort((a, b) =>
									capSort === 'solved'
										? b.passed - a.passed || b.rate - a.rate
										: capSort === 'coverage'
											? b.benchmarks_count - a.benchmarks_count || b.rate - a.rate
											: b.rate - a.rate || b.passed - a.passed,
								);
							const shownRows = rankExpanded ? filteredRows : filteredRows.slice(0, 6);
							return (
								<div className="viz-surface">
									<div className="lb-sort-row">
										<div className="scalable-rank-controls">
											<div className="ops-search-box compact">
												<SearchIcon size={13} />
												<input
													type="search"
													placeholder={lang === 'zh' ? '筛选模型或 Harness' : 'Filter model or harness'}
													value={rankQuery}
													onChange={(e) => setRankQuery(e.target.value)}
													aria-label={lang === 'zh' ? '筛选模型或 Harness' : 'Filter model or harness'}
												/>
											</div>
											{harnesses.length > 1 && (
												<div className="lb2-sub-tabs" role="group" aria-label="Harness filter">
													<button
														type="button"
														className={`lb2-sub-tab${harnessFilter === 'all' ? ' active' : ''}`}
														onClick={() => setHarnessFilter('all')}
													>
														{lang === 'zh' ? '全部 Harness' : 'All'}
													</button>
													{harnesses.map((h) => (
														<button
															key={h}
															type="button"
															className={`lb2-sub-tab${harnessFilter === h ? ' active' : ''}`}
															onClick={() => setHarnessFilter(h)}
														>
															{h}
														</button>
													))}
												</div>
											)}
										</div>
										<div className="lb2-sub-tabs" role="group" aria-label={lang === 'zh' ? '排序指标' : 'Sort metric'}>
											<button type="button" className={`lb2-sub-tab${capSort === 'rate' ? ' active' : ''}`} onClick={() => setCapSort('rate')}>
												{lang === 'zh' ? '按通过率' : 'Pass Rate'}
											</button>
											<button type="button" className={`lb2-sub-tab${capSort === 'solved' ? ' active' : ''}`} onClick={() => setCapSort('solved')}>
												{lang === 'zh' ? '按解决数' : 'Solved'}
											</button>
										</div>
									</div>

									{!demoMode && (
										<p className="viz-sub" style={{ marginBottom: '0.85rem' }}>
											{lang === 'zh'
												? '当前已汇总实测均基于 native 协议运行，开启页面右上角「示例数据演示」可预览多 Harness 组合排榜形态。'
												: 'Current live measurements run under the native protocol. Toggle Demo Mode at top right to preview multi-harness comparisons.'}
										</p>
									)}

									<div className="db-table-wrap">
										<table className="db-table">
											<thead>
												<tr>
													<th>#</th>
													<th>{lang === 'zh' ? '模型' : 'Model'}</th>
													<th>{lang === 'zh' ? '执行框架' : 'Harness'}</th>
													<th>{lang === 'zh' ? '来源' : 'Source'}</th>
													<th>{lang === 'zh' ? '通过率' : 'Pass Rate'}</th>
													<th>{lang === 'zh' ? '解决题数' : 'Solved'}</th>
													<th>{lang === 'zh' ? '基准覆盖' : 'Coverage'}</th>
												</tr>
											</thead>
											<tbody>
												{shownRows.map((row, idx) => (
													<tr key={`${row.model}-${row.harness}`}>
														<td>#{idx + 1}</td>
														<td>
															<strong>{row.model}</strong>
														</td>
														<td>
															<code className="podium-harness">{row.harness}</code>
														</td>
														<td>{row.org}</td>
														<td>
															<div className="lb-rank-bar-cell">
																<strong>{pct(row.rate)}</strong>
																<div className="db-bar-track">
																	<div className="db-bar-fill primary" style={{ width: `${row.rate * 100}%` }} />
																</div>
															</div>
														</td>
														<td>
															{row.passed} / {row.tasks}
														</td>
														<td>
															{row.benchmarks_count} / {row.total_benchmarks}
														</td>
													</tr>
												))}
											</tbody>
										</table>
									</div>

									{filteredRows.length > 6 && (
										<div className="rank-fold-wrap">
											<button
												type="button"
												className="rank-fold-btn"
												aria-expanded={rankExpanded}
												onClick={() => setRankExpanded((v) => !v)}
											>
												{rankExpanded
													? lang === 'zh'
														? '收起其余组合'
														: 'Collapse remaining entries'
													: lang === 'zh'
														? `展开其余 ${filteredRows.length - 6} 项模型 × Harness 组合`
														: `Expand remaining ${filteredRows.length - 6} model × harness entries`}
											</button>
										</div>
									)}
								</div>
							);
						})()}
					</div>
					<p className="viz-footnote">
						{capView === 'radar'
							? t.lb2.radarNote
							: capView === 'ranking'
								? lang === 'zh'
									? '说明：各模型实测覆盖基准数不同，低覆盖切片已用琥珀色标注，请结合「95% 置信区间」与「覆盖基准」两列综合解读。'
									: 'Note: Models cover different benchmark subsets, and low-coverage slices are highlighted in amber. Interpret pass rates alongside 95% CI and coverage.'
								: demoMode
									? lang === 'zh'
										? '说明：当前为多 Harness 组合结构演示数据，与正式实测榜单严格隔离，仅用于展示可扩展筛选与折叠形态。'
										: 'Note: Multi-harness demo preview is strictly isolated from live measurements and illustrates scalable filtering and folding.'
									: lang === 'zh'
										? '说明：当前实测均在 native 协议下运行，支持按模型或 Harness 过滤，并与能力雷达及综合排榜保持同级切换。'
										: 'Note: Live runs currently execute under the native protocol and share equal-level sorting alongside the capability radar.'}
					</p>
				</section>
			)}

			{/* SECOND SECTION: Dynamic Frontier Tracks — Strictly SOTA-Fail & Evolving (ZERO Control!) */}
			<section className="ed-section" aria-labelledby="tracks-board-title">
				<div className="ed-head-row" style={{ marginBottom: '1.25rem' }}>
					<div>
						<span className="db-eyebrow">{lang === 'zh' ? '前沿挑战追踪 · 仅公开两条动态榜' : 'Frontier Challenge Tracks · Public Only'}</span>
						<h2 id="tracks-board-title" className="ed-h2">
							{lang === 'zh' ? 'SOTA-Fail 与 Evolving 周期榜单' : 'SOTA-Fail & Evolving Snapshots'}
						</h2>
						<p className="ed-lead">{t.lb2.intro}</p>
					</div>
				</div>

			<div className="lb2-seg-bar" role="tablist" aria-label={t.leaderboard.tracks}>
				<button
					type="button"
					role="tab"
					aria-selected={activeCol === 'sota-fail'}
					className={`lb2-seg-btn${activeCol === 'sota-fail' ? ' active' : ''}`}
					onClick={() => switchCollection('sota-fail')}
				>
					<strong>{t.lb2.colSota}</strong>
					<span>{t.lb2.colSotaSub}</span>
				</button>
				<button
					type="button"
					role="tab"
					aria-selected={activeCol === 'evolving'}
					className={`lb2-seg-btn${activeCol === 'evolving' ? ' active' : ''}`}
					onClick={() => switchCollection('evolving')}
				>
					<strong>{t.lb2.colEvolving}</strong>
					<span>{t.lb2.colEvolvingSub}</span>
				</button>
			</div>

			{/* Proportional 4-Color Status Visual Bar (clickable status pills filter/highlight matching tiles) */}
			<div className="lb2-flow-clean">
				<div className="lb2-flow-pills">
					{statusFlow.map((sf, idx) => {
						const count = currentIssue ? currentIssue.status_counts[sf.id] || 0 : activeCollection?.status_counts?.[sf.id] || 0;
						const active = statusFilter === sf.id;
						return (
							<span key={sf.id} className="lb2-flow-step">
								<button
									type="button"
									className={`lb2-flow-btn${active ? ' active' : ''}`}
									onClick={() => setStatusFilter((cur) => (cur === sf.id ? 'all' : sf.id))}
								>
									<i className={`db-dot db-dot-${sf.color}`} style={{ marginRight: 0 }} />
									<span>{sf.label}</span>
									<strong>{count}</strong>
								</button>
								{idx < statusFlow.length - 1 && <span className="lb2-flow-arrow">→</span>}
							</span>
						);
					})}
				</div>
				{totalIssueTasks > 0 && (
					<div className="lb2-prop-bar" aria-hidden="true">
						{statusFlow.map((sf) => {
							const n = currentIssue?.status_counts[sf.id] || 0;
							if (!n) return null;
							return <span key={sf.id} className={`lb2-prop-${sf.color}`} style={{ width: `${(n / totalIssueTasks) * 100}%` }} />;
						})}
					</div>
				)}
			</div>

			{/* Official Empty State OR Periodic Tile Mosaic */}
			{!currentIssue ? (
				<section className="lb2-empty-clean" aria-labelledby="empty-lb-title">
					<div>
						<span className="db-eyebrow">{t.lb2.officialBadge}</span>
						<h2 id="empty-lb-title" className="ed-h2" style={{ fontSize: '1.35rem' }}>
							{t.lb2.emptyTitle}
						</h2>
						<p className="ed-lead" style={{ fontSize: '0.92rem' }}>
							{t.lb2.emptyBody}
						</p>
						<div style={{ marginTop: '1.2rem' }}>
							<button type="button" className="db-btn db-btn-primary" onClick={() => setDemoMode(true)}>
								<span>{t.lb2.emptyTryDemo}</span>
								<ArrowRightIcon size={14} />
							</button>
						</div>
					</div>
					<div className="lb2-gate-visual">
						<div className="ci-head" style={{ marginBottom: '0.75rem' }}>
							<span>{t.lb2.emptyStepsTitle}</span>
						</div>
						<ul className="lb2-gate-list">
							{(data?.stage_e || []).map((st) => (
								<li key={st.id}>
									<span className={`lb2-gate-id${st.status === 'done' ? ' done' : ''}`}>{st.id}</span>
									<span>{st.title}</span>
								</li>
							))}
						</ul>
					</div>
				</section>
			) : (
				<div>
					{/* Issue Switcher */}
					<div className="lb2-issue-bar">
						<div className="lb2-issue-pills" role="tablist" aria-label={t.lb2.issueLabel}>
							{issues.map((iss) => (
								<button
									key={iss.issue_id}
									type="button"
									role="tab"
									aria-selected={iss.issue_id === currentIssue.issue_id}
									className={`lb2-issue-btn${iss.issue_id === currentIssue.issue_id ? ' active' : ''}`}
									onClick={() => {
										setSelectedIssueId(iss.issue_id);
										setSelectedTaskId('');
										setTaskPage(1);
									}}
								>
									{iss.label}
								</button>
							))}
						</div>
						<div className="lb2-issue-meta">
							<code>{currentIssue.protocol_version}</code>
							{currentIssue.published_at ? ` · ${currentIssue.published_at}` : ''}
						</div>
					</div>

					{/* Scalable Task Mosaic Filter & Pagination Strip (1,000-Task Ready) */}
					{(() => {
						const q = taskQuery.trim().toLowerCase();
						const filteredTasks = currentIssue.tasks.filter((task) => {
							if (statusFilter !== 'all' && task.status !== statusFilter) return false;
							if (q && !task.title.toLowerCase().includes(q) && !task.task_id.toLowerCase().includes(q) && !task.source_benchmark.toLowerCase().includes(q)) return false;
							return true;
						});
						const totalPages = Math.max(1, Math.ceil(filteredTasks.length / PAGE_SIZE));
						const safePage = Math.min(taskPage, totalPages);
						const pagedTasks = filteredTasks.slice((safePage - 1) * PAGE_SIZE, safePage * PAGE_SIZE);
						return (
							<>
								<div className="mosaic-toolbar">
									<div className="ops-search-box compact">
										<SearchIcon size={13} />
										<input
											type="search"
											placeholder={lang === 'zh' ? '按题号、标题或来源基准检索' : 'Search task ID, title, or benchmark'}
											value={taskQuery}
											onChange={(e) => {
												setTaskQuery(e.target.value);
												setTaskPage(1);
											}}
											aria-label={lang === 'zh' ? '检索题目' : 'Search tasks'}
										/>
									</div>
									<div className="mosaic-pager">
										<span>
											{lang === 'zh'
												? `显示 ${pagedTasks.length} / ${filteredTasks.length} 题 · 第 ${safePage}/${totalPages} 页`
												: `Showing ${pagedTasks.length} / ${filteredTasks.length} · Page ${safePage}/${totalPages}`}
										</span>
										{totalPages > 1 && (
											<>
												<button type="button" className="db-ctrl-btn" disabled={safePage <= 1} onClick={() => setTaskPage(Math.max(1, safePage - 1))}>
													{lang === 'zh' ? '上一页' : 'Prev'}
												</button>
												<button type="button" className="db-ctrl-btn" disabled={safePage >= totalPages} onClick={() => setTaskPage(Math.min(totalPages, safePage + 1))}>
													{lang === 'zh' ? '下一页' : 'Next'}
												</button>
											</>
										)}
									</div>
								</div>

								{/* 4-Color Clean Tile Mosaic + Borderless Tonal Audit Drawer */}
								<div className="lb2-grid-layout">
									<div className="lb2-tile-grid">
										{pagedTasks.map((task) => {
											const isSel = selectedTask?.task_id === task.task_id;
											return (
												<button
													key={task.task_id}
													type="button"
													aria-pressed={isSel}
													className={`lb2-tile-clean s-${task.status}${isSel ? ' selected' : ''}`}
													onClick={() => setSelectedTaskId(task.task_id)}
												>
													<div className="lb2-tile-id">
														<span>{task.task_id}</span>
														<span className={`lb2-status-micro lb2-status-${task.status}`}>
															<i className={`db-dot db-dot-${task.status === 'verified' ? 'green' : task.status === 'submitted' ? 'red' : task.status === 'disputed' ? 'amber' : 'gray'}`} style={{ marginRight: 0 }} />
															{statusLabel(task.status)}
														</span>
													</div>
													<div className="lb2-tile-title">{task.title}</div>
													<div className="lb2-tile-foot">
														<span className="lb2-tile-bench">{task.source_benchmark}</span>
														<span className="lb2-tile-area">{shortArea(task.area, lang)}</span>
													</div>
												</button>
											);
										})}
									</div>

						{selectedTask && (
							<aside className="tonal-drawer" aria-label={t.lb2.drawerTitle}>
								<div className="tonal-drawer-head">
									<div>
										<span className="db-eyebrow" style={{ marginBottom: '0.2rem' }}>
											{selectedTask.task_id}
										</span>
										<h3 className="tonal-drawer-title">{selectedTask.title}</h3>
										<div className="tonal-drawer-sub">
											{selectedTask.source_benchmark} · {areaLabels[selectedTask.area] || selectedTask.area}
										</div>
									</div>
									<span className={`lb2-status-pill lb2-status-${selectedTask.status}`}>{statusLabel(selectedTask.status)}</span>
								</div>

								<div className="tonal-drawer-block">
									<div className="tonal-label">{t.lb2.drawerSubmissions}</div>
									{selectedTask.submissions.length === 0 ? (
										<p className="tonal-muted">{t.lb2.drawerNoSub}</p>
									) : (
										selectedTask.submissions.map((sub) => (
											<div key={sub.id} className="tonal-log">
												<div className="tonal-log-top">
													<strong>
														{sub.org} · {sub.submitter}
													</strong>
													<code>{sub.model}</code>
												</div>
												<p>{sub.summary}</p>
												<div className="tonal-log-foot">
													<span>{sub.submitted_at}</span>
													{sub.evidence_url && (
														<a href={sub.evidence_url} target="_blank" rel="noreferrer">
															{t.lb2.drawerEvidence} →
														</a>
													)}
												</div>
											</div>
										))
									)}
								</div>

								<div className="tonal-drawer-block">
									<div className="tonal-label">{t.lb2.drawerVerifications}</div>
									{selectedTask.verifications.length === 0 ? (
										<p className="tonal-muted">—</p>
									) : (
										selectedTask.verifications.map((ver) => (
											<div key={ver.id} className="tonal-log">
												<div className="tonal-log-top">
													<strong>{ver.verifier}</strong>
													<span style={{ color: ver.verdict === 'verified' ? 'var(--db-status-green)' : ver.verdict === 'rejected' ? 'var(--db-status-red)' : 'var(--db-status-amber)', fontWeight: 700 }}>
														{localizeVerdict(ver.verdict, lang)}
													</span>
												</div>
												<p>{ver.note}</p>
												<div className="tonal-log-foot">{ver.verified_at}</div>
											</div>
										))
									)}
								</div>
							</aside>
						)}
					</div>
							</>
						);
					})()}

					{/* Visual Horizontal Bar Charts: Solve Registry + Selection Composition */}
					<div className="lb2-two-col">
						<section className="viz-surface" aria-labelledby="reg-title">
							<div className="viz-head-row">
								<div>
									<h2 id="reg-title" className="viz-title">
										{t.lb2.registryTitle}
									</h2>
									<p className="viz-sub">{t.lb2.registrySub}</p>
								</div>
								<div className="lb2-sub-tabs">
									<button type="button" className={`lb2-sub-tab${regView === 'org' ? ' active' : ''}`} onClick={() => setRegView('org')}>
										{t.lb2.regByOrg}
									</button>
									<button type="button" className={`lb2-sub-tab${regView === 'user' ? ' active' : ''}`} onClick={() => setRegView('user')}>
										{t.lb2.regByUser}
									</button>
								</div>
							</div>

							<div className="hbar-list">
								{regView === 'org'
									? (activeCollection?.registry.by_org || []).map((row) => {
											const maxV = Math.max(1, ...(activeCollection?.registry.by_org || []).map((x) => x.solved));
											return (
												<div key={row.org} className="hbar-row">
													<div className="hbar-top">
														<strong>{row.org}</strong>
														<span className="hbar-val">{row.solved}</span>
													</div>
													<div className="db-bar-track">
														<div className="db-bar-fill" style={{ width: `${(row.solved / maxV) * 100}%` }} />
													</div>
													<div className="hbar-meta">{row.models.join(' · ')}</div>
												</div>
											);
										})
									: (activeCollection?.registry.by_submitter || []).map((row) => {
											const maxV = Math.max(1, ...(activeCollection?.registry.by_submitter || []).map((x) => x.solved));
											return (
												<div key={row.submitter} className="hbar-row">
													<div className="hbar-top">
														<strong>{row.submitter}</strong>
														<span className="hbar-val">{row.solved}</span>
													</div>
													<div className="db-bar-track">
														<div className="db-bar-fill" style={{ width: `${(row.solved / maxV) * 100}%` }} />
													</div>
													<div className="hbar-meta">{row.org}</div>
												</div>
											);
										})}
							</div>
						</section>

						<section className="viz-surface" aria-labelledby="sel-title">
							<div className="viz-head-row">
								<div>
									<h2 id="sel-title" className="viz-title">
										{t.lb2.selTitle}
									</h2>
									<p className="viz-sub">{t.lb2.selSub}</p>
								</div>
								<div className="lb2-sub-tabs">
									<button type="button" className={`lb2-sub-tab${selView === 'area' ? ' active' : ''}`} onClick={() => setSelView('area')}>
										{t.lb2.selByArea}
									</button>
									<button type="button" className={`lb2-sub-tab${selView === 'bench' ? ' active' : ''}`} onClick={() => setSelView('bench')}>
										{t.lb2.selByBench}
									</button>
								</div>
							</div>

							<div className="hbar-list">
								{selView === 'area'
									? (activeCollection?.selection_stats.by_area || []).map((row) => {
											const maxV = Math.max(1, ...(activeCollection?.selection_stats.by_area || []).map((x) => x.tasks));
											return (
												<div key={row.area} className="hbar-row">
													<div className="hbar-top">
														<strong>{areaLabels[row.area] || row.area}</strong>
														<span className="hbar-val">{row.tasks}</span>
													</div>
													<div className="db-bar-track">
														<div className="db-bar-fill primary" style={{ width: `${(row.tasks / maxV) * 100}%` }} />
													</div>
												</div>
											);
										})
									: (activeCollection?.selection_stats.by_benchmark || []).map((row) => {
											const maxV = Math.max(1, ...(activeCollection?.selection_stats.by_benchmark || []).map((x) => x.tasks));
											return (
												<div key={row.benchmark} className="hbar-row">
													<div className="hbar-top">
														<strong>{row.benchmark}</strong>
														<span className="hbar-val">
															{row.verified} / {row.tasks}
														</span>
													</div>
													<div className="db-bar-track">
														<div className="db-bar-fill" style={{ width: `${(row.tasks / maxV) * 100}%` }} />
													</div>
												</div>
											);
										})}
							</div>
						</section>
					</div>
				</div>
			)}
			</section>
		</>
	);
}

export default LeaderboardPage;
