import { useEffect, useMemo, useState } from 'react';
import { ui, type Lang } from '../i18n/ui';
import { BENCH_ID_RE, benchmarkHref, link, numberFmt, writeQueryParams } from './data';
import {
	lifecycleReached,
	useBenchmarksIndexData,
	useSotaShowcase,
	type BenchmarkIndexItem,
	type PageBootstrap,
	type ShowcaseTask,
} from './dataClient';
import { SearchIcon } from './Icons';
import { localText, showcaseCounts } from './showcase';
import './status/overview.css';

type StatusKey = 'sota_fail' | 'audited' | 'evaluated' | 'onboarded' | 'tracked';
const STATUS_RANK: Record<StatusKey, number> = { sota_fail: 0, audited: 1, evaluated: 2, onboarded: 3, tracked: 4 };
const PAGE_SIZE = 150;

/** v3 index rows ship `best_rate` (best panel model with n); `bp: [passed, n]` is the compact variant. Both fall back to the aggregate models summary. */
type IndexRow = BenchmarkIndexItem & {
	best_rate?: { model?: string | null; rate?: number | null; passed: number; n: number } | null;
	bp?: [number, number] | null;
};

interface Row {
	it: IndexRow;
	areaLabel: string;
	sf: number;
	status: StatusKey;
	pass: { k: number; n: number } | null;
	t0: boolean;
	audited: boolean;
	haystack: string;
}

interface Spot {
	familyId: string;
	name: string;
	active: number;
	example: ShowcaseTask;
}

function passOf(it: IndexRow): { k: number; n: number } | null {
	const br = it.best_rate;
	if (br && typeof br.passed === 'number' && typeof br.n === 'number' && br.n > 0) return { k: br.passed, n: br.n };
	if (Array.isArray(it.bp) && it.bp.length === 2 && it.bp[1] > 0) return { k: it.bp[0], n: it.bp[1] };
	const ms = it.models_summary;
	if (ms && ms.tasks > 0) return { k: ms.passed, n: ms.tasks };
	return null;
}

function pct(k: number, n: number, lang: Lang): string {
	return `${((k / n) * 100).toLocaleString(lang === 'zh' ? 'zh-CN' : 'en-US', { minimumFractionDigits: 1, maximumFractionDigits: 1 })}%`;
}

function statusOf(it: IndexRow, sf: number): StatusKey {
	if (it.stage !== 'onboarded') return 'tracked';
	if (sf > 0 || lifecycleReached(it.lc, 'sota_fail')) return 'sota_fail';
	if (lifecycleReached(it.lc, 'audited')) return 'audited';
	if (lifecycleReached(it.lc, 'evaluated')) return 'evaluated';
	return 'onboarded';
}

export function StatusPage({ boot }: { boot: PageBootstrap }) {
	const lang = boot.lang;
	const t = ui[lang];
	const o = t.overview;
	const { data: index, error, refresh } = useBenchmarksIndexData(boot);
	const { data: showcase, loading: showcaseLoading } = useSotaShowcase(boot);

	const [search, setSearch] = useState('');
	const [area, setArea] = useState('all');
	const [t0Only, setT0Only] = useState(false);
	const [sfOnly, setSfOnly] = useState(false);
	const [auditedOnly, setAuditedOnly] = useState(false);
	const [includeAll, setIncludeAll] = useState(false);
	const [limit, setLimit] = useState(PAGE_SIZE);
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
		const a = params.get('area');
		const q = params.get('q');
		if (a && BENCH_ID_RE.test(a)) setArea(a);
		if (q) setSearch(q);
		if (params.get('t0') === '1' || params.get('tier') === 'T0') setT0Only(true);
		if (params.get('sf') === '1') setSfOnly(true);
		if (params.get('audited') === '1') setAuditedOnly(true);
		if (params.get('all') === '1') setIncludeAll(true);
		setUrlReady(true);
	}, [lang]);

	useEffect(() => {
		if (!urlReady) return;
		writeQueryParams({
			area: area !== 'all' ? area : null,
			q: search.trim() || null,
			t0: t0Only ? '1' : null,
			sf: sfOnly ? '1' : null,
			audited: auditedOnly ? '1' : null,
			all: includeAll ? '1' : null,
			// Retired v5 params: drop them so shared links stay clean.
			tier: null,
			rung: null,
			stage: null,
			bucket: null,
			health: null,
			color: null,
			view: null,
			unit: null,
		});
	}, [urlReady, area, search, t0Only, sfOnly, auditedOnly, includeAll]);

	useEffect(() => setLimit(PAGE_SIZE), [area, search, t0Only, sfOnly, auditedOnly, includeAll]);

	const items = (index?.items || []) as IndexRow[];
	const areaMap = useMemo(() => new Map((index?.ops_config?.areas ?? []).map((a) => [a.id, a.label])), [index]);
	const areaLabel = (id: string) => areaMap.get(id) || t.areas[id] || id;

	// Active SOTA-Fail tasks per family, from the showcase feed (the index `sf[0]` is the fallback).
	const activeByFamily = useMemo(() => {
		const map = new Map<string, ShowcaseTask[]>();
		for (const task of showcase?.tasks ?? []) {
			if (task.status !== 'active') continue;
			const list = map.get(task.family_id) || [];
			list.push(task);
			map.set(task.family_id, list);
		}
		return map;
	}, [showcase]);

	const rows: Row[] = useMemo(() => {
		const out: Row[] = items.map((it) => {
			const sfCount = activeByFamily.get(it.id)?.length ?? it.sf?.[0] ?? 0;
			return {
				it,
				areaLabel: areaMap.get(it.area) || t.areas[it.area] || it.area,
				sf: sfCount,
				status: statusOf(it, sfCount),
				pass: passOf(it),
				t0: it.tier === 'T0',
				audited: lifecycleReached(it.lc, 'audited'),
				haystack: `${it.name} ${it.id}`.toLowerCase(),
			};
		});
		return out.sort(
			(a, b) =>
				STATUS_RANK[a.status] - STATUS_RANK[b.status] ||
				b.sf - a.sf ||
				Number(b.t0) - Number(a.t0) ||
				a.it.name.localeCompare(b.it.name, lang === 'zh' ? 'zh-CN' : 'en'),
		);
	}, [items, activeByFamily, areaMap, t.areas, lang]);

	const baseRows = useMemo(() => (includeAll ? rows : rows.filter((r) => r.it.stage === 'onboarded')), [rows, includeAll]);

	const areaOptions = useMemo(() => {
		const counts = new Map<string, number>();
		for (const r of baseRows) counts.set(r.it.area, (counts.get(r.it.area) ?? 0) + 1);
		const order = [...(index?.ops_config?.areas ?? []).map((a) => a.id), ...counts.keys()];
		const seen = new Set<string>();
		const opts: { id: string; label: string; n: number }[] = [];
		for (const id of order) {
			if (seen.has(id) || !counts.has(id)) continue;
			seen.add(id);
			opts.push({ id, label: areaLabel(id), n: counts.get(id) ?? 0 });
		}
		// Keep a deep-linked area selectable even when it has no rows under the current scope.
		if (area !== 'all' && !seen.has(area)) opts.push({ id: area, label: areaLabel(area), n: 0 });
		return opts;
		// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [baseRows, index, area, areaMap]);

	const filtered = useMemo(() => {
		const q = search.trim().toLowerCase();
		return baseRows.filter(
			(r) =>
				(area === 'all' || r.it.area === area) &&
				(!t0Only || r.t0) &&
				(!sfOnly || r.sf > 0) &&
				(!auditedOnly || r.audited) &&
				(!q || r.haystack.includes(q)),
		);
	}, [baseRows, area, t0Only, sfOnly, auditedOnly, search]);

	const hasFilter = area !== 'all' || t0Only || sfOnly || auditedOnly || search.trim() !== '';
	const clearFilters = () => {
		setArea('all');
		setT0Only(false);
		setSfOnly(false);
		setAuditedOnly(false);
		setSearch('');
	};

	// Three-number strip.
	const nOnboarded = useMemo(() => items.filter((it) => it.stage === 'onboarded').length, [items]);
	const nAudited = useMemo(() => items.filter((it) => lifecycleReached(it.lc, 'audited')).length, [items]);
	const kActive = showcaseCounts(showcase).active;
	const sotaHref = link('sota-fail/', lang);

	// Spotlight: the three families with the most active SOTA-Fail tasks.
	const spots: Spot[] = useMemo(() => {
		const itemById = new Map(items.map((it) => [it.id, it]));
		const facetName = new Map((showcase?.facets?.benchmarks ?? []).map((f) => [f.id, f.name || '']));
		return [...activeByFamily.entries()]
			.map(([familyId, tasks]) => {
				const sorted = [...tasks].sort(
					(a, b) => Number(!localText(a.diagnosis, lang)) - Number(!localText(b.diagnosis, lang)) || a.task_id.localeCompare(b.task_id),
				);
				return {
					familyId,
					name: itemById.get(familyId)?.name || facetName.get(familyId) || tasks[0]?.benchmark_name || familyId,
					active: tasks.length,
					example: sorted[0],
				};
			})
			.sort((a, b) => b.active - a.active || a.name.localeCompare(b.name))
			.slice(0, 3);
	}, [activeByFamily, items, showcase, lang]);

	const loadingIndex = !index && !error;
	const fmt = (n: number) => numberFmt(n, lang);
	const visible = filtered.slice(0, limit);

	return (
		<div className="ov-page">
			<section className="ov-head" aria-labelledby="ov-title">
				<span className="db-eyebrow">{o.eyebrow}</span>
				<h1 id="ov-title" className="page-display">
					{o.title}
				</h1>
				<p className="ed-lead">{o.lead}</p>
				<p className="ov-strip">
					<span className="ov-stat">
						{o.stripOnboardedPre} <strong className="ov-num">{loadingIndex ? '…' : fmt(nOnboarded)}</strong>
						{o.stripOnboardedUnit ? ` ${o.stripOnboardedUnit}` : ''}
					</span>
					<span className="ov-sep" aria-hidden="true">
						·
					</span>
					<span className="ov-stat">
						{o.stripAuditedPre} <strong className="ov-num">{loadingIndex ? '…' : fmt(nAudited)}</strong>
						{o.stripAuditedUnit ? ` ${o.stripAuditedUnit}` : ''}
					</span>
					<span className="ov-sep" aria-hidden="true">
						·
					</span>
					<a className="ov-stat ov-stat-link" href={sotaHref} title={showcaseLoading ? undefined : o.stripSotaLink(fmt(kActive))}>
						{o.stripSotaPre} <strong className="ov-num ov-num-accent">{showcaseLoading ? '…' : fmt(kActive)}</strong>
						{o.stripSotaUnit ? ` ${o.stripSotaUnit}` : ''}
					</a>
				</p>
			</section>

			{error && (
				<p className="error-note">
					{t.status.loadError}: {error}{' '}
					<button type="button" className="db-btn db-btn-plain" onClick={refresh}>
						{t.status.retry}
					</button>
				</p>
			)}

			{kActive > 0 && spots.length > 0 && (
				<section className="ov-section" aria-labelledby="ov-spot-title">
					<div className="ov-section-head">
						<div>
							<span className="db-eyebrow">{o.spotEyebrow}</span>
							<h2 id="ov-spot-title" className="ov-h2">
								{o.spotTitle}
							</h2>
							<p className="ov-sub">{o.spotLead}</p>
						</div>
						<a className="ed-more-link ov-more" href={sotaHref}>
							{o.spotAll} <span aria-hidden="true">→</span>
						</a>
					</div>
					<ul className="ov-spot-grid">
						{spots.map((s) => {
							const diag = localText(s.example.diagnosis, lang);
							const benchUrl = `${sotaHref}?bench=${encodeURIComponent(s.familyId)}`;
							const taskUrl = `${benchmarkHref(s.familyId, lang)}?task=${encodeURIComponent(s.example.key)}`;
							return (
								<li key={s.familyId} className="ov-spot">
									<h3 className="ov-spot-name">
										<a className="ov-spot-link" href={benchUrl} aria-label={o.spotOpenBench(s.name, fmt(s.active))}>
											{s.name}
										</a>
									</h3>
									<p className="ov-spot-count">{o.spotCount(fmt(s.active))}</p>
									<p className="ov-spot-example">
										<span className="ov-spot-label">{o.spotExample}</span>
										<a className="ov-spot-task" href={taskUrl} title={s.example.task_id} aria-label={o.spotOpenTask(s.example.task_id)}>
											{s.example.task_id}
										</a>
									</p>
									<p className={`ov-spot-diag${diag ? '' : ' pending'}`} title={diag || undefined}>
										{diag || t.sf.diagnosisPending}
									</p>
								</li>
							);
						})}
					</ul>
				</section>
			)}

			<section className="ov-section" aria-labelledby="ov-table-title">
				<div className="ov-section-head ov-section-head-tight">
					<h2 id="ov-table-title" className="ov-h2">
						{o.tableTitle}
					</h2>
					<span className="ov-count" aria-live="polite">
						{loadingIndex ? '' : o.count(fmt(filtered.length), fmt(baseRows.length))}
					</span>
				</div>

				<div className="ov-filters" role="group" aria-label={o.filtersLabel}>
					<label className="ov-search">
						<SearchIcon size={14} />
						<input
							type="search"
							placeholder={o.searchPlaceholder}
							aria-label={o.searchPlaceholder}
							value={search}
							onChange={(e) => setSearch(e.target.value)}
						/>
					</label>
					<label className="ov-select">
						<span className="sr-only">{o.areaLabel}</span>
						<select value={area} onChange={(e) => setArea(e.target.value)} aria-label={o.areaLabel}>
							<option value="all">{o.areaAll}</option>
							{areaOptions.map((a) => (
								<option key={a.id} value={a.id}>
									{a.label} · {fmt(a.n)}
								</option>
							))}
						</select>
					</label>
					<div className="ov-chips">
						<button type="button" className="ov-chip" aria-pressed={t0Only} title={o.chipT0Title} onClick={() => setT0Only((v) => !v)}>
							{o.chipT0}
						</button>
						<button type="button" className="ov-chip" aria-pressed={sfOnly} onClick={() => setSfOnly((v) => !v)}>
							{o.chipSf}
						</button>
						<button type="button" className="ov-chip" aria-pressed={auditedOnly} onClick={() => setAuditedOnly((v) => !v)}>
							{o.chipAudited}
						</button>
						<button type="button" className="ov-chip ov-chip-scope" aria-pressed={includeAll} title={o.chipAllTitle} onClick={() => setIncludeAll((v) => !v)}>
							{o.chipAll}
						</button>
						{hasFilter && (
							<button type="button" className="ov-clear" onClick={clearFilters}>
								{o.clear}
							</button>
						)}
					</div>
				</div>

				{loadingIndex ? (
					<p className="ov-empty">{o.loading}</p>
				) : filtered.length === 0 && !error ? (
					<div className="ov-empty">
						<p>{o.empty}</p>
						<p className="ov-sub">{o.emptyHint}</p>
						{hasFilter && (
							<button type="button" className="ov-clear" onClick={clearFilters}>
								{o.clear}
							</button>
						)}
					</div>
				) : (
					<>
						<div className="ov-table-wrap">
							<table className="ov-table">
								<thead>
									<tr>
										<th scope="col">{o.col.name}</th>
										<th scope="col">{o.col.area}</th>
										<th scope="col" className="num">
											{o.col.tasks}
										</th>
										<th scope="col" className="num" title={o.passHint}>
											{o.col.pass}
										</th>
										<th scope="col" className="num">
											{o.col.sf}
										</th>
										<th scope="col">{o.col.status}</th>
									</tr>
								</thead>
								<tbody>
									{visible.map((r) => {
										const it = r.it;
										return (
											<tr key={it.id}>
												<th scope="row" className="ov-name">
													<a href={benchmarkHref(it.id, lang)}>
														{it.name}
													</a>
													{r.t0 && <span className="ov-t0">T0</span>}
												</th>
												<td className="ov-muted">{r.areaLabel}</td>
												<td className="num">{it.tasks ? fmt(it.tasks) : <span className="ov-dash">—</span>}</td>
												<td className="num">
													{r.pass ? (
														<span className="ov-pass">
															<span className="ov-rate">{pct(r.pass.k, r.pass.n, lang)}</span>
															<span className="ov-n">
																{' · '}
																{fmt(r.pass.k)}/{fmt(r.pass.n)}
															</span>
														</span>
													) : (
														<span className="ov-dash">—</span>
													)}
												</td>
												<td className="num">
													{r.sf > 0 ? (
														<a className="ov-sf" href={`${sotaHref}?bench=${encodeURIComponent(it.id)}`} aria-label={o.sfAria(it.name, fmt(r.sf))}>
															{fmt(r.sf)}
														</a>
													) : (
														<span className="ov-dash">—</span>
													)}
												</td>
												<td>
													<span className={`ov-status ov-status-${r.status}`}>{o.status[r.status]}</span>
												</td>
											</tr>
										);
									})}
								</tbody>
							</table>
						</div>
						{filtered.length > limit && (
							<button type="button" className="ov-more-btn" onClick={() => setLimit((n) => n + PAGE_SIZE)}>
								{o.showMore(fmt(Math.min(PAGE_SIZE, filtered.length - limit)))}
							</button>
						)}
					</>
				)}
			</section>
		</div>
	);
}

export default StatusPage;
