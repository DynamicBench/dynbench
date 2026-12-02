import { useMemo, useState } from 'react';
import { ui } from '../i18n/ui';
import { link, numberFmt } from './data';
import type { DomainDotGroup, OverviewFeed, TierSummaryRow } from './dataClient';
import { ArrowRightIcon } from './Icons';

const DOT_SLOTS = 40;

function DomainDots({
	group,
	tierFilter,
	lang,
}: {
	group: DomainDotGroup;
	tierFilter: string;
	lang: 'zh' | 'en';
}) {
	const counts = useMemo(() => {
		if (tierFilter === 'all' || !group.by_tier?.[tierFilter]) {
			return {
				active: (group.certified || 0) + (group.aligned || 0) + (group.runnable || 0),
				blocked: group.blocked || 0,
				researched: group.researched || 0,
				total: group.total,
			};
		}
		const t = group.by_tier[tierFilter];
		return { active: t.active, blocked: t.blocked, researched: t.researched, total: t.total };
	}, [group, tierFilter]);

	const dots: { cls: string; key: string }[] = [];
	const targetDots = counts.total > DOT_SLOTS ? DOT_SLOTS : counts.total;
	const scale = counts.total > 0 ? targetDots / counts.total : 1;
	const actN = counts.active === 0 ? 0 : Math.min(targetDots, Math.max(1, Math.round(counts.active * scale)));
	const blkN = counts.blocked === 0 ? 0 : Math.min(targetDots - actN, Math.max(1, Math.round(counts.blocked * scale)));
	const resN = Math.max(0, targetDots - actN - blkN);
	for (let i = 0; i < actN; i++) dots.push({ cls: 'cdot-t0-active', key: `a-${i}` });
	for (let i = 0; i < blkN; i++) dots.push({ cls: 'cdot-t0-blocked', key: `b-${i}` });
	for (let i = 0; i < resN; i++) dots.push({ cls: 'cdot-other-tracked', key: `r-${i}` });

	const href =
		tierFilter === 'all'
			? link(`benchmarks/?area=${encodeURIComponent(group.id)}`, lang)
			: link(`benchmarks/?tier=${encodeURIComponent(tierFilter)}&area=${encodeURIComponent(group.id)}`, lang);

	return (
		<a className="dot-cluster" href={href}>
			<div className="dot-cluster-head">
				<span className="dot-cluster-name">{group.label}</span>
				<span className="dom-nums">
					{counts.active > 0 && <b className="dom-num-active">{counts.active}</b>}
					{counts.active > 0 && counts.blocked > 0 && <span className="dom-sep">·</span>}
					{counts.blocked > 0 && <b className="dom-num-blocked">{counts.blocked}</b>}
					<span className="dom-num-total">/ {counts.total}</span>
				</span>
			</div>
			<div className="dot-field" aria-hidden="true">
				{dots.map((d) => (
					<i key={d.key} className={`cdot ${d.cls}`} />
				))}
			</div>
		</a>
	);
}

/**
 * Multi-Tier Benchmark Landscape:
 * Lightweight single-select segmented slider (All / T0 / T1 / T2 / T3) + compact status bar + borderless domain dot matrix.
 * Zero heavy selection cards. Reads 100% dynamically from `overview.{zh,en}.json`.
 */
export function BenchComposition({ summary }: { summary: OverviewFeed }) {
	const lang = summary.lang;
	const t = ui[lang];
	const domains = summary.domain_dots || [];
	const tiers: TierSummaryRow[] = summary.tier_summary || [];
	const [tierFilter, setTierFilter] = useState<string>('all');

	const totalTracked = Number(summary.counts.tracked ?? 0);
	const allRungs = summary.rungs?.all || {};
	const activeAll = (allRungs.certified || 0) + (allRungs.aligned || 0) + (allRungs.runnable || 0);
	const blockedAll = allRungs.blocked || 0;
	const researchedAll = Math.max(0, totalTracked - activeAll - blockedAll);

	const activeTierStats = useMemo(() => {
		if (tierFilter === 'all') {
			return {
				label: lang === 'zh' ? '全部优先级' : 'All Tiers',
				total: totalTracked,
				active: activeAll,
				blocked: blockedAll,
				researched: researchedAll,
			};
		}
		const found = tiers.find((tr) => tr.id === tierFilter);
		if (!found) {
			return {
				label: tierFilter,
				total: 0,
				active: 0,
				blocked: 0,
				researched: 0,
			};
		}
		return {
			label: found.label,
			total: found.total,
			active: found.certified + found.aligned + found.runnable,
			blocked: found.blocked,
			researched: found.researched,
		};
	}, [tierFilter, tiers, totalTracked, activeAll, blockedAll, researchedAll, lang]);

	const visibleDomains = useMemo(() => {
		if (tierFilter === 'all') return domains;
		return domains.filter((d) => (d.by_tier?.[tierFilter]?.total || 0) > 0);
	}, [domains, tierFilter]);

	const pctAct = activeTierStats.total ? (activeTierStats.active / activeTierStats.total) * 100 : 0;
	const pctBlk = activeTierStats.total ? (activeTierStats.blocked / activeTierStats.total) * 100 : 0;

	return (
		<section className="ed-section" aria-labelledby="comp-title">
			<div className="ed-head-row">
				<div>
					<span className="db-eyebrow">{lang === 'zh' ? '分层基准版图 · 不止于 T0' : 'Multi-Tier Benchmark Landscape'}</span>
					<h2 id="comp-title" className="ed-h2">
						{lang === 'zh'
							? `按优先级分层覆盖 ${numberFmt(totalTracked, lang)} 个前沿基准，真实呈现接入与受阻状态`
							: `Priority-tiered coverage across ${numberFmt(totalTracked, lang)} frontier benchmarks`}
					</h2>
					<p className="ed-lead">
						{lang === 'zh'
							? `框架面向 T0 至 T3 分层与 S0（私有特级追踪）设计：当前已有 ${activeAll} 个基准实际跑通，${blockedAll} 个如实标注受阻原因，其余纳入持续追踪队列。`
							: `Built across T0–T3 priority tiers and S0 (special private tracking): ${activeAll} live benchmarks, ${blockedAll} transparently marked blocked with reasons, and the rest tracked continuously.`}
					</p>
				</div>
				<a className="ed-more-link" href={link('benchmarks/', lang)}>
					<span>{lang === 'zh' ? '查看完整接入矩阵' : 'Open Status Matrix'}</span>
					<ArrowRightIcon size={14} />
				</a>
			</div>

			{/* Lightweight Segmented Single-Select Slider (Zero Bulky Tier Cards!) */}
			{tiers.length > 0 && (
				<div className="tier-slider-bar">
					<div className="tier-slider-track" role="radiogroup" aria-label={lang === 'zh' ? '按优先级层级筛选' : 'Filter by priority tier'}>
						<button
							type="button"
							role="radio"
							aria-checked={tierFilter === 'all'}
							className={`tier-seg-opt${tierFilter === 'all' ? ' active' : ''}`}
							onClick={() => setTierFilter('all')}
						>
							<span>{lang === 'zh' ? '全部' : 'All'}</span>
							<em>{numberFmt(totalTracked, lang)}</em>
						</button>
						{tiers.map((tr) => {
							const isSel = tierFilter === tr.id;
							return (
								<button
									key={tr.id}
									type="button"
									role="radio"
									aria-checked={isSel}
									className={`tier-seg-opt${isSel ? ' active' : ''}`}
									onClick={() => setTierFilter(tr.id)}
								>
									<span>{tr.label}</span>
									<em>{numberFmt(tr.total, lang)}</em>
								</button>
							);
						})}
					</div>

					<div className="tier-inline-summary">
						<div className="tier-inline-meta">
							<span className="tier-inline-stat">
								<i className="cdot cdot-t0-active" />
								{lang === 'zh' ? `已通 ${activeTierStats.active}` : `${activeTierStats.active} live`}
							</span>
							<span className="tier-inline-stat">
								<i className="cdot cdot-t0-blocked" />
								{lang === 'zh' ? `受阻 ${activeTierStats.blocked}` : `${activeTierStats.blocked} blocked`}
							</span>
							<span className="tier-inline-stat">
								<i className="cdot cdot-other-tracked" />
								{lang === 'zh' ? `调研 ${activeTierStats.researched}` : `${activeTierStats.researched} tracked`}
							</span>
							<span className="tier-inline-scale">
								{lang === 'zh' ? '· 单域 40 点按比例归一' : '· 40-dot proportional scale'}
							</span>
						</div>
						<div className="tier-bar tier-bar-wide" aria-hidden="true">
							{pctAct > 0 && <span className="tb-active" style={{ width: `${Math.max(1.5, pctAct)}%` }} />}
							{pctBlk > 0 && <span className="tb-blocked" style={{ width: `${Math.max(1.5, pctBlk)}%` }} />}
						</div>
					</div>
				</div>
			)}

			<div className="dot-constellation">
				{visibleDomains.map((d) => (
					<DomainDots key={d.id} group={d} tierFilter={tierFilter} lang={lang} />
				))}
			</div>
		</section>
	);
}
