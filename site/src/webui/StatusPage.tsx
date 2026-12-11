import { useCallback, useEffect, useMemo, useState, type FocusEvent, type MouseEvent } from 'react';
import { ui, type Lang } from '../i18n/ui';
import { BENCH_ID_RE, benchmarkHref, numberFmt } from './data';
import { useBenchmarksIndexData, type BenchmarkIndexItem, type OpsConfig, type PageBootstrap } from './dataClient';
import { SearchIcon } from './Icons';
import { PeekingMascot } from './PeekingMascot';

function shortDate(iso?: string | null): string {
	if (!iso) return '—';
	return iso.slice(0, 10);
}

function formatBlocker(b: unknown, lang: Lang): string | null {
	if (!b) return null;
	if (typeof b === 'string') return b;
	if (typeof b === 'object') {
		const obj = b as Record<string, unknown>;
		if (obj[lang] && typeof obj[lang] === 'object') return formatBlocker(obj[lang], lang);
		if (obj[lang] && typeof obj[lang] === 'string') return obj[lang] as string;
		const label = typeof obj.label === 'string' ? obj.label : '';
		const detail = typeof obj.detail === 'string' ? obj.detail : '';
		if (label && detail) return `${label} · ${detail}`;
		return detail || label || null;
	}
	return null;
}

/** True for plain left clicks that should be handled in-page (modifier / middle clicks open new tabs natively). */
function isPlainClick(e: MouseEvent): boolean {
	return e.button === 0 && !e.metaKey && !e.ctrlKey && !e.shiftKey && !e.altKey;
}

export function StatusPage({ boot }: { boot: PageBootstrap }) {
	const lang = boot.lang;
	const t = ui[lang];
	const { data: index, error, refresh } = useBenchmarksIndexData(boot);

	const [search, setSearch] = useState('');
	const [tierFilter, setTierFilter] = useState<string>('all');
	const [rungFilter, setRungFilter] = useState<string>('all');
	const [areaFilter, setAreaFilter] = useState<string>('all');
	const [healthFilter, setHealthFilter] = useState<'none' | 'unscored' | 'stale'>('none');
	const [viewMode, setViewMode] = useState<'matrix' | 'table'>('matrix');
	const [hoverTip, setHoverTip] = useState<{ item: BenchmarkIndexItem; x: number; y: number; below: boolean } | null>(null);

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
		if (area) setAreaFilter(area);
		if (tier && ['T0', 'T1', 'T2', 'T3', 'S0'].includes(tier)) setTierFilter(tier);
	}, [lang]);

	const showTip = useCallback((item: BenchmarkIndexItem, el: HTMLElement) => {
		const rect = el.getBoundingClientRect();
		const clampedX = Math.max(130, Math.min(window.innerWidth - 130, rect.left + rect.width / 2));
		const below = rect.top <= 240;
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

	// One delegated hover / focus handler for all ~1,160 tile links (no per-tile closures to re-create).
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

	const matchesFilter = useMemo(() => {
		const q = search.trim().toLowerCase();
		return (it: BenchmarkIndexItem) => {
			if (tierFilter !== 'all' && (it.tier || 'T2') !== tierFilter) return false;
			if (rungFilter !== 'all' && (it.rung || 'researched') !== rungFilter) return false;
			if (areaFilter !== 'all' && it.area !== areaFilter) return false;
			if (healthFilter === 'unscored' && !unscoredSet.has(it.id)) return false;
			if (healthFilter === 'stale' && !it.entry_ids.some((eid) => staleEntrySet.has(eid))) return false;
			if (q && !it.name.toLowerCase().includes(q) && !it.id.toLowerCase().includes(q)) return false;
			return true;
		};
	}, [search, tierFilter, rungFilter, areaFilter, healthFilter, unscoredSet, staleEntrySet]);

	const hasActiveFilter = search.trim() !== '' || tierFilter !== 'all' || rungFilter !== 'all' || areaFilter !== 'all' || healthFilter !== 'none';
	const matchedItems = useMemo(() => items.filter(matchesFilter), [items, matchesFilter]);

	const areaRows = useMemo(() => {
		const grouped = new Map<string, BenchmarkIndexItem[]>();
		for (const it of items) {
			const list = grouped.get(it.area) || [];
			list.push(it);
			grouped.set(it.area, list);
		}
		const orderedIds = [...opsConfig.areas.map((a) => a.id), ...Array.from(grouped.keys()).filter((k) => !areaMap[k])];
		return orderedIds
			.filter((aid) => (grouped.get(aid) || []).length > 0)
			.map((aid) => {
				const list = (grouped.get(aid) || []).sort(
					(a, b) => (rungRank[a.rung || 'researched'] ?? 9) - (rungRank[b.rung || 'researched'] ?? 9) || a.name.localeCompare(b.name),
				);
				return {
					id: aid,
					label: areaMap[aid]?.label || t.areas[aid] || aid,
					items: list,
					matchedCount: list.filter(matchesFilter).length,
				};
			});
	}, [items, opsConfig.areas, areaMap, rungRank, t.areas, matchesFilter]);

	const t0Rungs = index?.counts.t0_rungs || {};
	const t0Total = prominentItems.length;

	const resetFilters = () => {
		setSearch('');
		setTierFilter('all');
		setRungFilter('all');
		setAreaFilter('all');
		setHealthFilter('none');
	};

	return (
		<>
			{/* Borderless Editorial Header */}
			<section className="page-head-clean" aria-labelledby="ops-title">
				<span className="db-eyebrow">{t.ops.eyebrow}</span>
				<h1 id="ops-title" className="page-display">
					{t.ops.title}
				</h1>
				<p className="ed-lead">{t.ops.intro}</p>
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
				<div className="ops-telemetry-bar" role="region" aria-label={t.ops.healthTitle}>
					<div className="ops-tel-dates">
						<span>
							{t.ops.healthCoverage} <strong>{shortDate(health.last_coverage_at)}</strong>
						</span>
						<span className="ops-tel-sep">·</span>
						<span>
							{t.ops.healthCertify} <strong>{shortDate(health.last_certified_at)}</strong>
						</span>
					</div>
					<div className="ops-tel-triage">
						<button
							type="button"
							className={`ops-triage-pill${healthFilter === 'unscored' ? ' active' : ''}`}
							onClick={() => setHealthFilter((h) => (h === 'unscored' ? 'none' : 'unscored'))}
						>
							<span>{t.ops.healthNeverScored}</span>
							<strong className="warn">{health.never_scored_count}</strong>
						</button>
						<button
							type="button"
							className={`ops-triage-pill${healthFilter === 'stale' ? ' active' : ''}`}
							onClick={() => setHealthFilter((h) => (h === 'stale' ? 'none' : 'stale'))}
						>
							<span>{t.ops.healthStale}</span>
							<strong className="warn">{health.stale_count}</strong>
						</button>
						<span className="ops-triage-pill static">
							<span>{t.ops.healthUntracked}</span>
							<strong>{health.untracked_count}</strong>
						</span>
					</div>
				</div>
			)}

			{/* Prominent T0 Core Matrix Band (Soft Tonal Surface, Borderless + Peeking DeepSeek Chibi) */}
			{t0Total > 0 && (
				<section className="ops-t0-surface" aria-labelledby="t0-band-title">
					<PeekingMascot id="deepseek" size="md" align="right" className="ops-peeking-mascot" />
					<div className="ops-t0-head">
						<div>
							<span className="db-eyebrow" style={{ marginBottom: '0.2rem' }}>
								{t.ops.t0Eyebrow}
							</span>
							<h2 id="t0-band-title" className="viz-title">
								{t.ops.t0Title} · {t0Total}
							</h2>
						</div>
						<div className="db-rung-legend" style={{ marginTop: 0 }}>
							{opsConfig.rungs.map((r) => {
								const n = t0Rungs[r.id] || 0;
								if (!n) return null;
								return (
									<span key={r.id}>
										<i className={`db-dot db-dot-${r.id}`} />
										{r.label} {n}
									</span>
								);
							})}
						</div>
					</div>
					<div className="db-rung-bar" style={{ marginTop: '0.8rem' }}>
						{opsConfig.rungs.map((r) => {
							const n = t0Rungs[r.id] || 0;
							if (!n) return null;
							return <div key={r.id} className={`db-rung-seg db-rung-seg-${r.id}`} style={{ width: `${(n / t0Total) * 100}%` }} />;
						})}
					</div>
					<div className="ops-t0-tiles" {...tileEvents}>
						{prominentItems.map((it) => {
							const r = it.rung || 'researched';
							const matched = !hasActiveFilter || matchesFilter(it);
							return (
								<a
									key={it.id}
									href={benchmarkHref(it.id, lang)}
									data-bid={it.id}
									aria-label={`${it.name} ${rungMap[r]?.label || r}`}
									className={`ops-tile ops-tile-t0 ops-tile-${r}${!matched ? ' dimmed' : ''}`}
								/>
							);
						})}
					</div>
				</section>
			)}

			{/* Clean 2-Row Filter Toolbar (Search + View on Row 1; Tiers | Divider | Rungs on Row 2) */}
			<div className="ops-toolbar-clean">
				<div className="ops-toolbar-row">
					<div className="ops-search-box">
						<SearchIcon size={14} />
						<input
							type="search"
							placeholder={t.ops.searchPlaceholder}
							value={search}
							onChange={(e) => setSearch(e.target.value)}
							aria-label={t.ops.searchPlaceholder}
						/>
					</div>
					<div className="ops-toolbar-right">
						<span className="ops-count-text">{t.ops.matchedCount(matchedItems.length, items.length)}</span>
						{hasActiveFilter && (
							<button type="button" className="db-ctrl-btn" onClick={resetFilters}>
								{t.ops.clearFilters}
							</button>
						)}
						<div className="lb2-sub-tabs">
							<button type="button" className={`lb2-sub-tab${viewMode === 'matrix' ? ' active' : ''}`} onClick={() => setViewMode('matrix')}>
								{t.ops.viewMatrix}
							</button>
							<button type="button" className={`lb2-sub-tab${viewMode === 'table' ? ' active' : ''}`} onClick={() => setViewMode('table')}>
								{t.ops.viewTable}
							</button>
						</div>
					</div>
				</div>

				<div className="ops-toolbar-row">
					<div className="ops-chip-group" role="group" aria-label={t.ops.filterTier}>
						<button type="button" className={`ops-tab-btn${tierFilter === 'all' ? ' active' : ''}`} onClick={() => setTierFilter('all')}>
							{t.ops.filterAll}
						</button>
						{opsConfig.tiers.map((tr) => (
							<button
								key={tr.id}
								type="button"
								className={`ops-tab-btn${tierFilter === tr.id ? ' active' : ''}`}
								onClick={() => setTierFilter((cur) => (cur === tr.id ? 'all' : tr.id))}
							>
								{tr.label}
							</button>
						))}
					</div>

					<span className="ops-filter-divider" aria-hidden="true" />

					<div className="ops-chip-group" role="group" aria-label={t.ops.filterRung}>
						{opsConfig.rungs.map((r) => (
							<button
								key={r.id}
								type="button"
								className={`ops-tab-btn${rungFilter === r.id ? ' active' : ''}`}
								onClick={() => setRungFilter((cur) => (cur === r.id ? 'all' : r.id))}
							>
								<i className={`db-dot db-dot-${r.id}`} />
								{r.label}
							</button>
						))}
					</div>
				</div>
			</div>

			{/* Full Visual Matrix (tiles and rows link to /benchmarks/<id>/) */}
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
											const r = it.rung || 'researched';
											const matched = !hasActiveFilter || matchesFilter(it);
											const isProm = prominentTierIds.has(it.tier || '');
											return (
												<a
													key={it.id}
													href={benchmarkHref(it.id, lang)}
													data-bid={it.id}
													aria-label={`${it.name} ${rungMap[r]?.label || r}`}
													className={`ops-tile ops-tile-${r}${isProm ? ' ops-tile-t0' : ''}${!matched ? ' dimmed' : ''}`}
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
								<table className="db-table">
									<thead>
										<tr>
											<th>Benchmark</th>
											<th>{t.ops.drawerTier}</th>
											<th>{t.ops.drawerRung}</th>
											<th>{t.ops.drawerArea}</th>
											<th>{t.ops.drawerTasks}</th>
										</tr>
									</thead>
									<tbody>
										{matchedItems.slice(0, 120).map((it) => {
											const r = it.rung || 'researched';
											const href = benchmarkHref(it.id, lang);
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
														<a className="ops-row-link" href={href} aria-label={t.ops.openDetail(it.name)}>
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
													<td>{it.tasks ? numberFmt(it.tasks, lang) : '—'}</td>
												</tr>
											);
										})}
									</tbody>
								</table>
							</div>
						</div>
					)}
				</div>

			</div>

			{/* Instant Floating Hover Tooltip for Matrix Tiles */}
			{hoverTip && (
				<div
					className={`ops-float-tip${hoverTip.below ? ' below' : ''}`}
					style={{ left: `${hoverTip.x}px`, top: `${hoverTip.y}px` }}
					role="tooltip"
				>
					<div className="ops-tip-top">
						<strong>{hoverTip.item.name}</strong>
						<span className="db-tier-chip">{hoverTip.item.tier || 'T2'}</span>
					</div>
					<div className="ops-tip-meta">
						<i className={`db-dot db-dot-${hoverTip.item.rung || 'researched'}`} />
						<span>{rungMap[hoverTip.item.rung || 'researched']?.label || hoverTip.item.rung || 'researched'}</span>
						<span>·</span>
						<span>{areaMap[hoverTip.item.area]?.label || t.areas[hoverTip.item.area] || hoverTip.item.area}</span>
					</div>
					{formatBlocker(hoverTip.item.blocker_reason, lang) && (
						<div className="ops-tip-blocker">{formatBlocker(hoverTip.item.blocker_reason, lang)}</div>
					)}
				</div>
			)}
		</>
	);
}

export default StatusPage;
