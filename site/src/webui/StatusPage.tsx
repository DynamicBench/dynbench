import { useCallback, useEffect, useMemo, useState, type FocusEvent, type MouseEvent } from 'react';
import { ui } from '../i18n/ui';
import { BENCH_ID_RE, benchmarkHref, numberFmt, writeQueryParams } from './data';
import {
	LIFECYCLE_ORDER,
	OUTCOME_BUCKET_ORDER,
	SOTA_STAGES,
	lifecycleFurthest,
	lifecycleReached,
	useBenchmarksIndexData,
	usePipeline,
	type BenchmarkIndexItem,
	type LifecycleStageId,
	type OpsConfig,
	type OutcomeBucketKey,
	type PageBootstrap,
} from './dataClient';
import { formatBlocker, shortDate } from './format';
import { SearchIcon } from './Icons';
import { PeekingMascot } from './PeekingMascot';
import { LifecyclePips, pipStatesFromMask, reachedCount } from './shared/LifecyclePips';
import { OutcomeTaxonomyBand } from './shared/OutcomeTaxonomyBand';
import { EvolutionBand } from './status/EvolutionBand';
import { LedgerStrip } from './status/LedgerStrip';
import { PipelineRail, type CountUnit } from './status/PipelineRail';

type ColorBy = 'rung' | 'lifecycle' | 'sota';

const VALID_TIERS = new Set(['T0', 'T1', 'T2', 'T3', 'S0']);
const VALID_RUNGS = new Set(['certified', 'aligned', 'runnable', 'blocked', 'researched']);
const VALID_STAGES = new Set<string>(LIFECYCLE_ORDER);
const VALID_BUCKETS = new Set<string>(OUTCOME_BUCKET_ORDER);
const VALID_COLORS = new Set<string>(['rung', 'lifecycle', 'sota']);
const VALID_HEALTH = new Set<string>(['unscored', 'stale']);
const TABLE_CAP = 120;

/** True for plain left clicks that should be handled in-page (modifier / middle clicks open new tabs natively). */
function isPlainClick(e: MouseEvent): boolean {
	return e.button === 0 && !e.metaKey && !e.ctrlKey && !e.shiftKey && !e.altKey;
}

function tileToneClass(it: BenchmarkIndexItem, colorBy: ColorBy): string {
	if (colorBy === 'lifecycle') {
		const f = lifecycleFurthest(it.lc);
		return f >= 0 ? `ops-tile-lc-${f + 1}` : 'ops-tile-lc-0';
	}
	if (colorBy === 'sota') {
		const [open, grad] = it.sf ?? [0, 0];
		if (open > 0) return 'ops-tile-sf-open';
		if (grad > 0) return 'ops-tile-sf-grad';
		return 'ops-tile-sf-none';
	}
	return `ops-tile-${it.rung || 'researched'}`;
}

export function StatusPage({ boot }: { boot: PageBootstrap }) {
	const lang = boot.lang;
	const t = ui[lang];
	const o = t.ops;
	const { data: index, error, refresh } = useBenchmarksIndexData(boot);
	const { data: pipeline, error: pipelineError } = usePipeline(boot);
	const pipelineLoading = !pipeline && !pipelineError;

	const [search, setSearch] = useState('');
	const [tierFilter, setTierFilter] = useState<string>('all');
	const [rungFilter, setRungFilter] = useState<string>('all');
	const [areaFilter, setAreaFilter] = useState<string>('all');
	const [stageFilter, setStageFilter] = useState<LifecycleStageId | null>(null);
	const [bucketFilter, setBucketFilter] = useState<OutcomeBucketKey | null>(null);
	const [healthFilter, setHealthFilter] = useState<'none' | 'unscored' | 'stale'>('none');
	const [colorBy, setColorBy] = useState<ColorBy>('rung');
	const [countUnit, setCountUnit] = useState<CountUnit>('benchmarks');
	const [viewMode, setViewMode] = useState<'matrix' | 'table'>('matrix');
	const [hoverTip, setHoverTip] = useState<{ item: BenchmarkIndexItem; x: number; y: number; below: boolean } | null>(null);
	const [urlReady, setUrlReady] = useState(false);

	useEffect(() => {
		if (typeof window === 'undefined') return;
		const params = new URLSearchParams(window.location.search);
		// Legacy `?bench=<id>` / `?id=<id>` links (the retired recipe drawer) now live at /benchmarks/<id>/.
		const bench = params.get('bench') || params.get('id');
		if (bench && BENCH_ID_RE.test(bench)) {
			window.location.replace(`${benchmarkHref(bench, lang)}${window.location.hash}`);
			return;
		}
		const area = params.get('area');
		const tier = params.get('tier');
		const rung = params.get('rung');
		const stage = params.get('stage');
		const bucket = params.get('bucket');
		const healthParam = params.get('health');
		const color = params.get('color');
		const view = params.get('view');
		const unit = params.get('unit');
		const q = params.get('q');
		if (area) setAreaFilter(area);
		if (tier && VALID_TIERS.has(tier)) setTierFilter(tier);
		if (rung && VALID_RUNGS.has(rung)) setRungFilter(rung);
		if (stage && VALID_STAGES.has(stage)) setStageFilter(stage as LifecycleStageId);
		if (bucket && VALID_BUCKETS.has(bucket)) setBucketFilter(bucket as OutcomeBucketKey);
		if (healthParam && VALID_HEALTH.has(healthParam)) setHealthFilter(healthParam as 'unscored' | 'stale');
		if (color && VALID_COLORS.has(color)) setColorBy(color as ColorBy);
		if (view === 'table' || view === 'matrix') setViewMode(view);
		if (unit === 'tasks' || unit === 'benchmarks') setCountUnit(unit);
		if (q) setSearch(q);
		setUrlReady(true);
	}, [lang]);

	useEffect(() => {
		if (!urlReady) return;
		writeQueryParams({
			area: areaFilter !== 'all' ? areaFilter : null,
			tier: tierFilter !== 'all' ? tierFilter : null,
			rung: rungFilter !== 'all' ? rungFilter : null,
			stage: stageFilter,
			bucket: bucketFilter,
			health: healthFilter !== 'none' ? healthFilter : null,
			color: colorBy !== 'rung' ? colorBy : null,
			view: viewMode !== 'matrix' ? viewMode : null,
			unit: countUnit !== 'benchmarks' ? countUnit : null,
			q: search.trim() || null,
		});
	}, [urlReady, areaFilter, tierFilter, rungFilter, stageFilter, bucketFilter, healthFilter, colorBy, viewMode, countUnit, search]);

	useEffect(() => {
		if (!hoverTip) return;
		const dismiss = () => setHoverTip(null);
		window.addEventListener('scroll', dismiss, { passive: true });
		return () => window.removeEventListener('scroll', dismiss);
	}, [hoverTip]);

	const showTip = useCallback((item: BenchmarkIndexItem, el: HTMLElement) => {
		const rect = el.getBoundingClientRect();
		const clampedX = Math.max(135, Math.min(window.innerWidth - 135, rect.left + rect.width / 2));
		const below = rect.top <= 260;
		const topY = below ? rect.bottom + 10 : rect.top - 10;
		setHoverTip({ item, x: clampedX, y: topY, below });
	}, []);

	const opsConfig: OpsConfig = useMemo(() => {
		if (index?.ops_config) return index.ops_config;
		return { tiers: [], rungs: [], areas: [] };
	}, [index]);

	const rungMap = useMemo(() => Object.fromEntries(opsConfig.rungs.map((r) => [r.id, r])), [opsConfig]);
	const areaMap = useMemo(() => Object.fromEntries(opsConfig.areas.map((a) => [a.id, a])), [opsConfig]);
	const rungRank = useMemo(() => Object.fromEntries(opsConfig.rungs.map((r, i) => [r.id, i])), [opsConfig]);

	const items = index?.items || [];
	const health = index?.ops_health;
	const sotaPublished = Boolean(pipeline?.sota_published);
	const unscoredSet = useMemo(() => new Set((health?.never_scored || []).map((x) => x.id)), [health]);
	const staleEntrySet = useMemo(() => new Set((health?.stale_entries || []).map((x) => x.entry_id || x.id || '').filter(Boolean)), [health]);

	const prominentTierIds = useMemo(() => new Set(opsConfig.tiers.filter((tr) => tr.prominent).map((tr) => tr.id)), [opsConfig]);
	const prominentItems = useMemo(
		() =>
			items
				.filter((it) => prominentTierIds.has(it.tier || ''))
				.sort((a, b) => (rungRank[a.rung || 'researched'] ?? 9) - (rungRank[b.rung || 'researched'] ?? 9) || a.name.localeCompare(b.name)),
		[items, prominentTierIds, rungRank],
	);

	const itemById = useMemo(() => new Map(items.map((it) => [it.id, it])), [items]);

	// One delegated hover / focus handler for all ~1,160 tile links (zero per-tile closures).
	const tileFromEvent = (target: EventTarget | null): [BenchmarkIndexItem, HTMLElement] | null => {
		const el = (target as HTMLElement | null)?.closest?.('[data-bid]') as HTMLElement | null;
		const it = el ? itemById.get(el.dataset.bid || '') : undefined;
		return el && it ? [it, el] : null;
	};
	const onTileOver = (e: MouseEvent | FocusEvent) => {
		const hit = tileFromEvent(e.target);
		if (hit) showTip(hit[0], hit[1]);
	};
	const onTileOut = (e: MouseEvent | FocusEvent) => {
		if (tileFromEvent(e.target)) setHoverTip(null);
	};
	const tileEvents = { onMouseOver: onTileOver, onMouseOut: onTileOut, onFocus: onTileOver, onBlur: onTileOut };

	// Pre-sort area buckets ONCE when data loads so every filter/search edit does O(N) matching with zero sorting.
	const sortedAreaGroups = useMemo(() => {
		const grouped = new Map<string, BenchmarkIndexItem[]>();
		for (const it of items) {
			const list = grouped.get(it.area) || [];
			list.push(it);
			grouped.set(it.area, list);
		}
		const orderedIds = [...opsConfig.areas.map((a) => a.id), ...Array.from(grouped.keys()).filter((k) => !areaMap[k])];
		return orderedIds
			.filter((aid) => (grouped.get(aid) || []).length > 0)
			.map((aid) => ({
				id: aid,
				label: areaMap[aid]?.label || t.areas[aid] || aid,
				items: (grouped.get(aid) || []).sort(
					(a, b) => (rungRank[a.rung || 'researched'] ?? 9) - (rungRank[b.rung || 'researched'] ?? 9) || a.name.localeCompare(b.name),
				),
			}));
	}, [items, opsConfig.areas, areaMap, rungRank, t.areas]);

	const hasActiveFilter =
		search.trim() !== '' ||
		tierFilter !== 'all' ||
		rungFilter !== 'all' ||
		areaFilter !== 'all' ||
		stageFilter !== null ||
		bucketFilter !== null ||
		healthFilter !== 'none';

	const capHasPendingOnly =
		(pipeline?.outcome_taxonomy?.unsolved_capability.active ?? 0) === 0 &&
		(pipeline?.outcome_taxonomy?.unsolved_capability.pending_review ?? 0) > 0;

	const { matchedItems, matchedIds } = useMemo(() => {
		if (!hasActiveFilter) return { matchedItems: items, matchedIds: null as Set<string> | null };
		const q = search.trim().toLowerCase();
		const list: BenchmarkIndexItem[] = [];
		const ids = new Set<string>();
		for (const it of items) {
			if (tierFilter !== 'all' && (it.tier || 'T2') !== tierFilter) continue;
			if (rungFilter !== 'all' && (it.rung || 'researched') !== rungFilter) continue;
			if (areaFilter !== 'all' && it.area !== areaFilter) continue;
			if (stageFilter && !lifecycleReached(it.lc, stageFilter)) continue;
			if (bucketFilter) {
				const bucketBit = OUTCOME_BUCKET_ORDER.indexOf(bucketFilter);
				const matchesBucket =
					typeof it.ob === 'number'
						? Boolean(it.ob & (1 << bucketBit))
						: bucketFilter === 'solved'
							? (it.sf?.[1] ?? 0) > 0 ||
								(it.models_summary?.passed ?? 0) > 0 ||
								(it.stage === 'onboarded' && lifecycleReached(it.lc, 'audited'))
							: bucketFilter === 'unsolved_blocked'
								? it.rung === 'blocked' || Boolean(it.blocker_reason)
								: bucketFilter === 'unsolved_capability'
									? (it.sf?.[0] ?? 0) > 0 ||
										lifecycleReached(it.lc, 'sota_fail') ||
										(capHasPendingOnly && lifecycleReached(it.lc, 'audited'))
									: lifecycleReached(it.lc, 'archived') || lifecycleReached(it.lc, 'audited');
				if (!matchesBucket) continue;
			}
			if (healthFilter === 'unscored' && !unscoredSet.has(it.id)) continue;
			if (healthFilter === 'stale' && !it.entry_ids.some((eid) => staleEntrySet.has(eid))) continue;
			if (q && !it.name.toLowerCase().includes(q) && !it.id.toLowerCase().includes(q)) continue;
			list.push(it);
			ids.add(it.id);
		}
		return { matchedItems: list, matchedIds: ids };
	}, [items, hasActiveFilter, search, tierFilter, rungFilter, areaFilter, stageFilter, bucketFilter, capHasPendingOnly, healthFilter, unscoredSet, staleEntrySet]);

	const areaRows = useMemo(
		() =>
			sortedAreaGroups.map((grp) => ({
				...grp,
				matchedCount: matchedIds ? grp.items.reduce((acc, it) => acc + (matchedIds.has(it.id) ? 1 : 0), 0) : grp.items.length,
			})),
		[sortedAreaGroups, matchedIds],
	);

	const t0Rungs = index?.counts.t0_rungs || {};
	const t0Total = prominentItems.length;

	// Dynamic T0 breakdown for Lifecycle and SOTA-Fail color modes.
	const t0Breakdown = useMemo(() => {
		if (colorBy === 'lifecycle') {
			const counts = [0, 0, 0, 0, 0, 0, 0]; // 0 = unstarted, 1..6 = furthest stage
			for (const it of prominentItems) {
				const f = lifecycleFurthest(it.lc);
				counts[f >= 0 ? f + 1 : 0]++;
			}
			return counts;
		}
		if (colorBy === 'sota') {
			let open = 0;
			let grad = 0;
			let none = 0;
			for (const it of prominentItems) {
				const [op, gr] = it.sf ?? [0, 0];
				if (op > 0) open++;
				else if (gr > 0) grad++;
				else none++;
			}
			return [open, grad, none];
		}
		return null;
	}, [colorBy, prominentItems]);

	const resetFilters = () => {
		setSearch('');
		setTierFilter('all');
		setRungFilter('all');
		setAreaFilter('all');
		setStageFilter(null);
		setBucketFilter(null);
		setHealthFilter('none');
	};

	const tileAria = (it: BenchmarkIndexItem) => {
		const r = it.rung || 'researched';
		const pips = pipStatesFromMask(it.lc, sotaPublished);
		return `${it.name}, ${rungMap[r]?.label || r}, ${t.bench.lifecycleProgress(reachedCount(pips), pips.length)}`;
	};

	const stageCounts = useMemo(() => {
		const map = new Map<LifecycleStageId, number>();
		for (const s of pipeline?.stages ?? []) map.set(s.id, s.benchmarks);
		return map;
	}, [pipeline]);

	return (
		<>
			{/* Borderless Editorial Header */}
			<section className="page-head-clean" aria-labelledby="ops-title">
				<span className="db-eyebrow">{o.eyebrow}</span>
				<h1 id="ops-title" className="page-display">
					{o.title}
				</h1>
				<p className="ed-lead">{o.intro}</p>
			</section>

			{error && (
				<p className="error-note">
					{t.status.loadError}: {error}{' '}
					<button type="button" className="db-btn db-btn-plain" onClick={refresh}>
						{t.status.retry}
					</button>
				</p>
			)}

			{/* One Clean Borderless Horizontal Editorial Telemetry Bar */}
			{health && (
				<div className="ops-telemetry-bar" role="region" aria-label={o.healthTitle}>
					<div className="ops-tel-dates">
						<span>
							{o.healthCoverage} <strong>{shortDate(health.last_coverage_at)}</strong>
						</span>
						<span className="ops-tel-sep">·</span>
						<span>
							{o.healthCertify} <strong>{shortDate(health.last_certified_at)}</strong>
						</span>
						<span className="ops-tel-sep">·</span>
						<span>
							{o.healthSotaSync}{' '}
							<strong>{pipelineLoading ? '…' : sotaPublished ? shortDate(pipeline?.generated_at) : t.bench.notPublished}</strong>
						</span>
					</div>
					<div className="ops-tel-triage">
						<button
							type="button"
							aria-pressed={healthFilter === 'unscored'}
							className={`ops-triage-pill${healthFilter === 'unscored' ? ' active' : ''}`}
							onClick={() => setHealthFilter((h) => (h === 'unscored' ? 'none' : 'unscored'))}
						>
							<span>{o.healthNeverScored}</span>
							<strong className="warn">{health.never_scored_count}</strong>
						</button>
						<button
							type="button"
							aria-pressed={healthFilter === 'stale'}
							className={`ops-triage-pill${healthFilter === 'stale' ? ' active' : ''}`}
							onClick={() => setHealthFilter((h) => (h === 'stale' ? 'none' : 'stale'))}
						>
							<span>{o.healthStale}</span>
							<strong className="warn">{health.stale_count}</strong>
						</button>
						<span className="ops-triage-pill static">
							<span>{o.healthUntracked}</span>
							<strong>{health.untracked_count}</strong>
						</span>
					</div>
				</div>
			)}

			{/* Six-Stage Dynamic Lifecycle Pipeline */}
			<PipelineRail
				pipeline={pipeline}
				loading={pipelineLoading}
				lang={lang}
				unit={countUnit}
				onUnit={setCountUnit}
				selected={stageFilter}
				onSelect={setStageFilter}
			/>

			{/* Prominent 4-Bucket Problem/Solution Outcome Taxonomy Dashboard */}
			<OutcomeTaxonomyBand
				variant="overview"
				taxonomy={pipeline?.outcome_taxonomy}
				loading={pipelineLoading}
				lang={lang}
				selected={bucketFilter}
				onSelect={setBucketFilter}
			/>

			{/* Dynamic Resolution & Survival Band (honest unpublished state when sota_published === false) */}
			<EvolutionBand pipeline={pipeline} loading={pipelineLoading} lang={lang} />

			{/* Compact Errata & Acceleration Ledger Strip */}
			<LedgerStrip pipeline={pipeline} lang={lang} stageFilter={stageFilter} onFilterStage={setStageFilter} />

			{/* Prominent T0 Core Matrix Band (Soft Tonal Surface, Borderless + Peeking DeepSeek Chibi) */}
			{t0Total > 0 && (
				<section className="ops-t0-surface" aria-labelledby="t0-band-title">
					<PeekingMascot id="deepseek" size="md" align="right" className="ops-peeking-mascot" />
					<div className="ops-t0-head">
						<div>
							<span className="db-eyebrow" style={{ marginBottom: '0.2rem' }}>
								{o.t0Eyebrow}
							</span>
							<h2 id="t0-band-title" className="viz-title">
								{o.t0Title} · {t0Total}
							</h2>
						</div>
						<div className="db-rung-legend" style={{ marginTop: 0 }}>
							{colorBy === 'rung' &&
								opsConfig.rungs.map((r) => {
									const n = t0Rungs[r.id] || 0;
									if (!n) return null;
									return (
										<span key={r.id}>
											<i className={`db-dot db-dot-${r.id}`} />
											{r.label} {n}
										</span>
									);
								})}
							{colorBy === 'lifecycle' &&
								t0Breakdown &&
								[6, 5, 4, 3, 2, 1, 0].map((idx) => {
									const n = t0Breakdown[idx] || 0;
									if (!n) return null;
									const label = idx === 0 ? o.lcLegendNone : t.bench.stages[LIFECYCLE_ORDER[idx - 1]];
									return (
										<span key={idx}>
											<i className={`db-dot ${idx === 0 ? 'db-dot-gray' : `lc-dot-s${idx}`}`} />
											{label} {n}
										</span>
									);
								})}
							{colorBy === 'sota' && t0Breakdown && (
								<>
									<span>
										<i className="db-dot sf-dot-open" />
										{o.sotaLegendOpen} {t0Breakdown[0]}
									</span>
									<span>
										<i className="db-dot sf-dot-grad" />
										{o.sotaLegendGrad} {t0Breakdown[1]}
									</span>
									<span>
										<i className="db-dot db-dot-gray" />
										{o.sotaLegendNone} {t0Breakdown[2]}
									</span>
								</>
							)}
						</div>
					</div>
					<div className="db-rung-bar" style={{ marginTop: '0.8rem' }}>
						{colorBy === 'rung' &&
							opsConfig.rungs.map((r) => {
								const n = t0Rungs[r.id] || 0;
								if (!n) return null;
								return <div key={r.id} className={`db-rung-seg db-rung-seg-${r.id}`} style={{ width: `${(n / t0Total) * 100}%` }} />;
							})}
						{colorBy === 'lifecycle' &&
							t0Breakdown &&
							[6, 5, 4, 3, 2, 1, 0].map((idx) => {
								const n = t0Breakdown[idx] || 0;
								if (!n) return null;
								return <div key={idx} className={`db-rung-seg ${idx === 0 ? 'db-rung-seg-researched' : `lc-seg-s${idx}`}`} style={{ width: `${(n / t0Total) * 100}%` }} />;
							})}
						{colorBy === 'sota' && t0Breakdown && (
							<>
								{t0Breakdown[0] > 0 && <div className="db-rung-seg sf-seg-open" style={{ width: `${(t0Breakdown[0] / t0Total) * 100}%` }} />}
								{t0Breakdown[1] > 0 && <div className="db-rung-seg sf-seg-grad" style={{ width: `${(t0Breakdown[1] / t0Total) * 100}%` }} />}
								{t0Breakdown[2] > 0 && <div className="db-rung-seg db-rung-seg-researched" style={{ width: `${(t0Breakdown[2] / t0Total) * 100}%` }} />}
							</>
						)}
					</div>
					<div className="ops-t0-tiles" {...tileEvents}>
						{prominentItems.map((it) => {
							const matched = !matchedIds || matchedIds.has(it.id);
							return (
								<a
									key={it.id}
									href={benchmarkHref(it.id, lang)}
									data-bid={it.id}
									aria-label={tileAria(it)}
									className={`ops-tile ops-tile-t0 ${tileToneClass(it, colorBy)}${!matched ? ' dimmed' : ''}`}
								/>
							);
						})}
					</div>
				</section>
			)}

			{/* Clean Filter Toolbar (Search + Active Area Chip + ColorBy + View on Row 1; Grouped Tiers / Rungs / Stages on Row 2) */}
			<div className="ops-toolbar-clean">
				<div className="ops-toolbar-row">
					<div className="ops-search-box">
						<SearchIcon size={14} />
						<input
							type="search"
							placeholder={o.searchPlaceholder}
							value={search}
							onChange={(e) => setSearch(e.target.value)}
							aria-label={o.searchPlaceholder}
						/>
					</div>
					{areaFilter !== 'all' && (() => {
						const activeAreaLabel = areaMap[areaFilter]?.label || t.areas[areaFilter] || areaFilter;
						return (
							<button
								type="button"
								className="ops-area-chip"
								aria-label={o.clearAreaFilter(activeAreaLabel)}
								onClick={() => setAreaFilter('all')}
							>
								<span>{activeAreaLabel}</span>
								<span className="ops-area-chip-x" aria-hidden="true">×</span>
							</button>
						);
					})()}
					<div className="ops-toolbar-right">
						<span className="ops-count-text">{o.matchedCount(matchedItems.length, items.length)}</span>
						{hasActiveFilter && (
							<button type="button" className="db-ctrl-btn" onClick={resetFilters}>
								{o.clearFilters}
							</button>
						)}
						<div className="ops-color-by" role="group" aria-label={o.colorBy}>
							<span className="ops-color-label">{o.colorBy}</span>
							<div className="lb2-sub-tabs">
								{(
									[
										['rung', o.colorRung],
										['lifecycle', o.colorLifecycle],
										['sota', o.colorSota],
									] as const
								).map(([mode, label]) => (
									<button
										key={mode}
										type="button"
										aria-pressed={colorBy === mode}
										className={`lb2-sub-tab${colorBy === mode ? ' active' : ''}`}
										onClick={() => setColorBy(mode)}
									>
										{label}
									</button>
								))}
							</div>
						</div>
						<div className="lb2-sub-tabs" role="group" aria-label={o.viewMatrix}>
							<button
								type="button"
								aria-pressed={viewMode === 'matrix'}
								className={`lb2-sub-tab${viewMode === 'matrix' ? ' active' : ''}`}
								onClick={() => setViewMode('matrix')}
							>
								{o.viewMatrix}
							</button>
							<button
								type="button"
								aria-pressed={viewMode === 'table'}
								className={`lb2-sub-tab${viewMode === 'table' ? ' active' : ''}`}
								onClick={() => setViewMode('table')}
							>
								{o.viewTable}
							</button>
						</div>
					</div>
				</div>

				<div className="ops-toolbar-row ops-toolbar-filters">
					<div className="ops-chip-group ops-chip-cluster" role="group" aria-label={o.filterTier}>
						<button
							type="button"
							aria-pressed={tierFilter === 'all'}
							className={`ops-tab-btn${tierFilter === 'all' ? ' active' : ''}`}
							onClick={() => setTierFilter('all')}
						>
							{o.filterAll}
						</button>
						{opsConfig.tiers.map((tr) => (
							<button
								key={tr.id}
								type="button"
								aria-pressed={tierFilter === tr.id}
								className={`ops-tab-btn${tierFilter === tr.id ? ' active' : ''}`}
								onClick={() => setTierFilter((cur) => (cur === tr.id ? 'all' : tr.id))}
							>
								{tr.label}
							</button>
						))}
					</div>

					<div className="ops-chip-group ops-chip-cluster" role="group" aria-label={o.filterRung}>
						{opsConfig.rungs.map((r) => (
							<button
								key={r.id}
								type="button"
								aria-pressed={rungFilter === r.id}
								className={`ops-tab-btn${rungFilter === r.id ? ' active' : ''}`}
								onClick={() => setRungFilter((cur) => (cur === r.id ? 'all' : r.id))}
							>
								<i className={`db-dot db-dot-${r.id}`} />
								{r.label}
							</button>
						))}
					</div>

					<div className="ops-chip-group ops-chip-cluster" role="group" aria-label={o.filterStage}>
						{LIFECYCLE_ORDER.map((stage, i) => {
							const hidden = SOTA_STAGES.has(stage) && !sotaPublished;
							const count = stageCounts.get(stage);
							const disabled = hidden || count === 0;
							const active = stageFilter === stage;
							return (
								<button
									key={stage}
									type="button"
									disabled={disabled}
									aria-pressed={active}
									title={t.bench.stageHints[stage]}
									className={`ops-tab-btn ops-stage-chip lc-s${i + 1}${active ? ' active' : ''}`}
									onClick={() => setStageFilter((cur) => (cur === stage ? null : stage))}
								>
									<span className="ops-stage-idx">{String(i + 1).padStart(2, '0')}</span>
									{t.bench.stages[stage]}
								</button>
							);
						})}
					</div>
				</div>
			</div>

			{/* Full Visual Matrix or Enriched Table (tiles and rows link natively to /benchmarks/<id>/) */}
			<div className="ops-workspace ops-workspace-full">
				<div>
					{viewMode === 'matrix' ? (
						<div className="ops-area-list" {...tileEvents}>
							{areaRows.map((row) => (
								<div key={row.id} className="ops-area-clean">
									<div className="ops-area-head">
										<span>{row.label}</span>
										<span className="ops-area-num">
											{hasActiveFilter ? `${row.matchedCount} / ${row.items.length}` : row.items.length}
										</span>
									</div>
									<div className="ops-area-tiles">
										{row.items.map((it) => {
											const matched = !matchedIds || matchedIds.has(it.id);
											const isProm = prominentTierIds.has(it.tier || '');
											return (
												<a
													key={it.id}
													href={benchmarkHref(it.id, lang)}
													data-bid={it.id}
													aria-label={tileAria(it)}
													className={`ops-tile ${tileToneClass(it, colorBy)}${isProm ? ' ops-tile-t0' : ''}${!matched ? ' dimmed' : ''}`}
												/>
											);
										})}
									</div>
								</div>
							))}
						</div>
					) : (
						<div className="viz-surface">
							<div className="db-table-wrap" style={{ marginTop: 0 }}>
								<table className="db-table ops-table">
									<thead>
										<tr>
											<th>{t.status.col.name}</th>
											<th>{o.drawerTier}</th>
											<th>{o.drawerRung}</th>
											<th>{o.drawerArea}</th>
											<th>{o.drawerTasks}</th>
											<th>{o.colLifecycle}</th>
											<th>{o.colScreening}</th>
											<th>{o.colSota}</th>
										</tr>
									</thead>
									<tbody>
										{matchedItems.slice(0, TABLE_CAP).map((it) => {
											const r = it.rung || 'researched';
											const href = benchmarkHref(it.id, lang);
											const pips = pipStatesFromMask(it.lc, sotaPublished);
											const reached = reachedCount(pips);
											const sf = it.sf;
											return (
												<tr
													key={it.id}
													className="ops-table-row"
													onClick={(e) => {
														if ((e.target as HTMLElement).closest('a') || !isPlainClick(e)) return;
														window.location.assign(href);
													}}
												>
													<td>
														<a className="ops-row-link" href={href} aria-label={o.openDetail(it.name)}>
															{it.name}
														</a>
													</td>
													<td>
														<span className="db-tier-chip">{it.tier || 'T2'}</span>
													</td>
													<td>
														<span className={`ops-rung-pill ops-rung-${r}`}>{rungMap[r]?.label || r}</span>
													</td>
													<td style={{ color: 'var(--db-muted)' }}>{areaMap[it.area]?.label || t.areas[it.area] || it.area}</td>
													<td className="ops-mono-cell">{it.tasks ? numberFmt(it.tasks, lang) : '—'}</td>
													<td className="ops-lc-cell">
														<LifecyclePips states={pips} label={t.bench.lifecycleProgress(reached, pips.length)} />
														<span className="ops-lc-ratio">
															{reached}/{pips.length}
														</span>
													</td>
													<td className="ops-mono-cell">
														{it.tested > 0
															? `${numberFmt(it.tested, lang)}${it.tasks ? ` / ${numberFmt(it.tasks, lang)}` : ''}`
															: '—'}
													</td>
													<td className="ops-mono-cell">
														{sf ? (
															<span className="ops-sf-cell">
																<b className="evo-val-open">{sf[0]}</b> / <b className="evo-val-grad">{sf[1]}</b>
															</span>
														) : (
															'—'
														)}
													</td>
												</tr>
											);
										})}
									</tbody>
								</table>
							</div>
							{matchedItems.length > TABLE_CAP && <p className="ops-table-note">{o.tableCapNote(TABLE_CAP, matchedItems.length)}</p>}
						</div>
					)}
				</div>
			</div>

			{/* Instant Floating Hover Tooltip for Matrix Tiles */}
			{hoverTip && (() => {
				const it = hoverTip.item;
				const pips = pipStatesFromMask(it.lc, sotaPublished);
				const reached = reachedCount(pips);
				const blocker = formatBlocker(it.blocker_reason, lang);
				return (
					<div
						className={`ops-float-tip${hoverTip.below ? ' below' : ''}`}
						style={{ left: `${hoverTip.x}px`, top: `${hoverTip.y}px` }}
						role="tooltip"
					>
						<div className="ops-tip-top">
							<strong>{it.name}</strong>
							<span className="db-tier-chip">{it.tier || 'T2'}</span>
						</div>
						<div className="ops-tip-meta">
							<i className={`db-dot db-dot-${it.rung || 'researched'}`} />
							<span>{rungMap[it.rung || 'researched']?.label || it.rung || 'researched'}</span>
							<span>·</span>
							<span>{areaMap[it.area]?.label || t.areas[it.area] || it.area}</span>
							{it.tasks ? (
								<>
									<span>·</span>
									<span>{t.bench.tasks(numberFmt(it.tasks, lang))}</span>
								</>
							) : null}
						</div>
						<div className="ops-tip-lc">
							<LifecyclePips states={pips} label={t.bench.lifecycleProgress(reached, pips.length)} />
							<span>{t.bench.lifecycleProgress(reached, pips.length)}</span>
						</div>
						{it.sf && <div className="ops-tip-sf">{o.tipSota(it.sf[0], it.sf[1])}</div>}
						{blocker && <div className="ops-tip-blocker">{blocker}</div>}
					</div>
				);
			})()}
		</>
	);
}

export default StatusPage;
