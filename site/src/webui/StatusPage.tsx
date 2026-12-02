import { useEffect, useMemo, useState } from 'react';
import { ui, type Lang } from '../i18n/ui';
import { numberFmt } from './data';
import {
	useBenchmarkDetail,
	useBenchmarksIndexData,
	type BenchmarkDetailFeed,
	type BenchmarkIndexItem,
	type OpsAreaConfig,
	type OpsConfig,
	type OpsRungConfig,
	type OpsTierConfig,
	type PageBootstrap,
} from './dataClient';
import { CheckIcon, CloseIcon, CopyIcon, SearchIcon } from './Icons';
import { PeekingMascot } from './PeekingMascot';
import { MiniSignatureRail } from './SignatureRail';

const LAYER_COLORS: Record<string, string> = {
	data: '#2F5A82',
	model: '#B84F58',
	harness: '#1D7274',
	container: '#B97D14',
	environment: '#665886',
	judge: '#1F845A',
};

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

function RecipeDrawer({
	item,
	detail,
	loading,
	lang,
	rungMap,
	areaMap,
	tierMap,
	onClose,
}: {
	item: BenchmarkIndexItem;
	detail: BenchmarkDetailFeed | null;
	loading: boolean;
	lang: Lang;
	rungMap: Record<string, OpsRungConfig>;
	areaMap: Record<string, OpsAreaConfig>;
	tierMap: Record<string, OpsTierConfig>;
	onClose: () => void;
}) {
	const t = ui[lang];
	const [copied, setCopied] = useState(false);

	const rungId = detail?.rung || item.rung || 'researched';
	const rungLabel = rungMap[rungId]?.label || rungId;
	const blockerText = formatBlocker(detail?.blocker_reason, lang) || formatBlocker(item.blocker_reason, lang);
	const recipeSlots = detail?.recipe ? detail.recipe[lang] || detail.recipe.zh : null;
	const runCmd = detail?.run_cmd || null;
	const noteText =
		detail?.note && typeof detail.note === 'object'
			? detail.note[lang] || detail.note.zh || detail.note.en || ''
			: typeof detail?.note === 'string'
				? detail.note
				: item.note_short;

	const copyCmd = () => {
		if (!runCmd) return;
		navigator.clipboard?.writeText(runCmd);
		setCopied(true);
		window.setTimeout(() => setCopied(false), 1500);
	};

	const testedModels = useMemo(() => {
		if (!detail?.entries) return [];
		const agg = new Map<string, { passed: number; tasks: number }>();
		for (const e of detail.entries) {
			for (const m of e.tested_models || []) {
				const prev = agg.get(m.model) || { passed: 0, tasks: 0 };
				agg.set(m.model, { passed: prev.passed + (m.passed || 0), tasks: prev.tasks + (m.tasks || 0) });
			}
		}
		return Array.from(agg.entries()).map(([model, v]) => ({ model, ...v }));
	}, [detail]);

	return (
		<aside className="tonal-drawer" aria-label={t.ops.drawerTitle}>
			<div className="tonal-drawer-head">
				<div>
					<div className="drawer-tags">
						<span className="db-tier-chip">{tierMap[item.tier || 'T2']?.label || item.tier || 'T2'}</span>
						<span className={`ops-rung-pill ops-rung-${rungId}`}>{rungLabel}</span>
					</div>
					<h3 className="tonal-drawer-title">{item.name}</h3>
					<div className="tonal-drawer-sub">
						<code>{item.id}</code> · {areaMap[item.area]?.label || t.areas[item.area] || item.area}
						{item.tasks
							? ` · ${item.tested > 0 ? (item.tested < item.tasks ? (lang === 'zh' ? `已测 ${item.tested}/${numberFmt(item.tasks, lang)} 题` : `${item.tested}/${numberFmt(item.tasks, lang)} scored`) : lang === 'zh' ? `已测 ${numberFmt(item.tasks, lang)} 题` : `${numberFmt(item.tasks, lang)} scored`) : lang === 'zh' ? `共 ${numberFmt(item.tasks, lang)} 题` : `${numberFmt(item.tasks, lang)} tasks`}`
							: ''}
					</div>
				</div>
				<button type="button" className="db-icon-btn" onClick={onClose} aria-label={t.ops.drawerClose}>
					<CloseIcon size={15} />
				</button>
			</div>

			{blockerText && (
				<div className="drawer-blocker">
					<strong>{t.ops.drawerBlocker}</strong> · {blockerText}
				</div>
			)}

			{noteText && <p className="tonal-muted" style={{ marginTop: '0.65rem' }}>{noteText}</p>}

			{/* Unified Mini 6-Slot Signature Rail Visualization */}
			<div className="tonal-drawer-block">
				<div className="tonal-label">{t.ops.drawerRecipe}</div>
				{loading ? (
					<p className="tonal-muted">{t.status.loadingDetail}</p>
				) : recipeSlots && recipeSlots.length > 0 ? (
					<>
						<MiniSignatureRail slots={recipeSlots} lang={lang} />
						<div className="mini-slot-list">
							{recipeSlots
								.filter((s) => s.active)
								.map((s) => (
									<div key={s.id} className="mini-slot-row">
										<span className="mini-slot-step" style={{ color: LAYER_COLORS[s.id] || 'var(--db-primary)' }}>
											{s.step}
										</span>
										<strong>{s.title}</strong>
										<span>{s.adapters.map((a) => a.name).join(' · ')}</span>
									</div>
								))}
						</div>
					</>
				) : (
					<p className="tonal-muted">{t.ops.drawerNotOnboarded}</p>
				)}
			</div>

			{runCmd && (
				<div className="tonal-drawer-block">
					<div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
						<span className="tonal-label">{t.ops.drawerRunCmd}</span>
						<button type="button" className="sig-inline-action" onClick={copyCmd}>
							{copied ? <CheckIcon size={13} /> : <CopyIcon size={13} />}
							<span>{copied ? t.start.copied : t.start.copy}</span>
						</button>
					</div>
					<pre className="db-cmd-pre">{runCmd}</pre>
				</div>
			)}

			{testedModels.length > 0 && (
				<div className="tonal-drawer-block">
					<div className="tonal-label">{t.ops.drawerModels}</div>
					<div className="hbar-list" style={{ marginTop: '0.5rem' }}>
						{testedModels.map((m) => {
							const rate = m.tasks > 0 ? (m.passed / m.tasks) * 100 : 0;
							return (
								<div key={m.model} className="hbar-row">
									<div className="hbar-top">
										<code style={{ fontSize: '0.78rem' }}>{m.model}</code>
										<span className="hbar-val">
											{m.passed} / {m.tasks}
										</span>
									</div>
									<div className="db-bar-track">
										<div className="db-bar-fill" style={{ width: `${Math.max(4, rate)}%` }} />
									</div>
								</div>
							);
						})}
					</div>
				</div>
			)}

			<details className="tonal-fold">
				<summary>{t.ops.drawerSecondary}</summary>
				<div className="tonal-fold-body">
					<div>
						{t.status.col.stage}: <strong>{item.stage}</strong> · {t.status.col.level}: <strong>L{Math.max(0, item.level)}</strong> ·{' '}
						{t.status.col.coverage}: <strong>{item.coverage}</strong>
					</div>
					{detail?.upstream && (
						<div>
							{t.ops.drawerUpstream}:{' '}
							<a href={detail.upstream} target="_blank" rel="noreferrer">
								{detail.upstream}
							</a>
						</div>
					)}
				</div>
			</details>
		</aside>
	);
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
	const [selectedId, setSelectedId] = useState<string | null>(null);
	const [drawerDismissed, setDrawerDismissed] = useState<boolean>(false);
	const [overlayOpen, setOverlayOpen] = useState<boolean>(false);
	const [hoverTip, setHoverTip] = useState<{ item: BenchmarkIndexItem; x: number; y: number; below: boolean } | null>(null);

	useEffect(() => {
		if (typeof window === 'undefined') return;
		const params = new URLSearchParams(window.location.search);
		const area = params.get('area');
		const tier = params.get('tier');
		const bench = params.get('bench') || params.get('id');
		if (area) setAreaFilter(area);
		if (tier && ['T0', 'T1', 'T2', 'T3', 'S0'].includes(tier)) setTierFilter(tier);
		if (bench) {
			setSelectedId(bench);
			setOverlayOpen(true);
		}
	}, []);

	useEffect(() => {
		if (!overlayOpen) return;
		const onKey = (e: KeyboardEvent) => {
			if (e.key === 'Escape') setOverlayOpen(false);
		};
		document.addEventListener('keydown', onKey);
		return () => document.removeEventListener('keydown', onKey);
	}, [overlayOpen]);

	const selectTile = (id: string) => {
		setHoverTip(null);
		setSelectedId(id);
		setDrawerDismissed(false);
		setOverlayOpen(true);
	};

	const showTip = (item: BenchmarkIndexItem, el: HTMLElement) => {
		const rect = el.getBoundingClientRect();
		const clampedX = Math.max(130, Math.min(window.innerWidth - 130, rect.left + rect.width / 2));
		const below = rect.top <= 240;
		const topY = below ? rect.bottom + 10 : rect.top - 10;
		setHoverTip({ item, x: clampedX, y: topY, below });
	};

	const opsConfig: OpsConfig = useMemo(() => {
		if (index?.ops_config) return index.ops_config;
		return { tiers: [], rungs: [], areas: [] };
	}, [index]);

	const rungMap = useMemo(() => Object.fromEntries(opsConfig.rungs.map((r) => [r.id, r])), [opsConfig]);
	const tierMap = useMemo(() => Object.fromEntries(opsConfig.tiers.map((tr) => [tr.id, tr])), [opsConfig]);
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

	const effectiveSelectedId = drawerDismissed ? null : selectedId || prominentItems[0]?.id || items[0]?.id || null;
	const selectedItem = useMemo(() => items.find((i) => i.id === effectiveSelectedId) || null, [items, effectiveSelectedId]);
	const { data: selectedDetail, loading: detailLoading } = useBenchmarkDetail(boot, selectedItem?.id || null);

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
					<div className="ops-t0-tiles">
						{prominentItems.map((it) => {
							const r = it.rung || 'researched';
							const matched = !hasActiveFilter || matchesFilter(it);
							const isSel = selectedItem?.id === it.id;
							return (
									<button
									key={it.id}
									type="button"
									aria-label={`${it.name} ${rungMap[r]?.label || r}`}
									className={`ops-tile ops-tile-t0 ops-tile-${r}${isSel ? ' selected' : ''}${!matched ? ' dimmed' : ''}`}
									onClick={() => selectTile(it.id)}
									onMouseEnter={(e) => showTip(it, e.currentTarget)}
									onMouseLeave={() => setHoverTip(null)}
									onFocus={(e) => showTip(it, e.currentTarget)}
									onBlur={() => setHoverTip(null)}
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

			{/* Full Visual Matrix + Sticky Borderless Recipe Drawer */}
			<div className="ops-workspace">
				<div>
					{viewMode === 'matrix' ? (
						<div className="ops-area-list">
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
											const isSel = selectedItem?.id === it.id;
											const isProm = prominentTierIds.has(it.tier || '');
											return (
												<button
													key={it.id}
													type="button"
													aria-label={`${it.name} ${rungMap[r]?.label || r}`}
													className={`ops-tile ops-tile-${r}${isProm ? ' ops-tile-t0' : ''}${isSel ? ' selected' : ''}${!matched ? ' dimmed' : ''}`}
													onClick={() => selectTile(it.id)}
													onMouseEnter={(e) => showTip(it, e.currentTarget)}
													onMouseLeave={() => setHoverTip(null)}
													onFocus={(e) => showTip(it, e.currentTarget)}
													onBlur={() => setHoverTip(null)}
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
											return (
												<tr
													key={it.id}
													onClick={() => selectTile(it.id)}
													style={{ cursor: 'pointer', background: selectedItem?.id === it.id ? 'var(--db-primary-soft)' : undefined }}
												>
													<td>
														<strong>{it.name}</strong>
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

				{selectedItem && (
					<>
						{overlayOpen && (
							<div
								className="ops-drawer-backdrop"
								aria-hidden="true"
								onClick={() => setOverlayOpen(false)}
							/>
						)}
						<div className={`ops-drawer-shell${overlayOpen ? ' overlay-open' : ''}`}>
							<RecipeDrawer
								item={selectedItem}
								detail={selectedDetail}
								loading={detailLoading}
								lang={lang}
								rungMap={rungMap}
								areaMap={areaMap}
								tierMap={tierMap}
								onClose={() => {
									setOverlayOpen(false);
									setSelectedId(null);
									setDrawerDismissed(true);
								}}
							/>
						</div>
					</>
				)}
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
