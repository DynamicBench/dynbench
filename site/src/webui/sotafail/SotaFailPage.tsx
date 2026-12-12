// `/sota-fail/` and `/en/sota-fail/` island: cross-benchmark SOTA-Fail task library with facets, search, sort,
// URL state (`?status=&bench=&area=&mode=&lic=&q=&sort=&task=`) and the shared TaskDrawer.
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ui, type Lang } from '../../i18n/ui';
import { benchmarkHref, readQueryParam, writeQueryParams } from '../data';
import { useSotaShowcase, type PageBootstrap, type ShowcaseTask } from '../dataClient';
import { TaskDrawer } from '../shared/TaskDrawer';
import { failedModels, isPermissive, localText, showcaseCounts, statusRank } from '../showcase';
import { SotaFailFilters, type FacetKey, type FacetOption, type SotaFilterState } from './SotaFailFilters';
import { SotaTaskCard } from './SotaTaskCard';
import '../shared/v6.css';
import './sotafail.css';

const DEFAULT_STATUS = ['active', 'candidate_verified', 'graduated'];
const STATUS_FACETS = ['active', 'candidate_verified', 'graduated', 'disputed', 'retired'];
const SORTS = ['bench', 'recent', 'failed'] as const;

function listParam(key: string): string[] {
	const raw = readQueryParam(key);
	return raw ? raw.split(',').map((x) => x.trim()).filter(Boolean) : [];
}

function sameSet(a: string[], b: string[]) {
	return a.length === b.length && a.every((x) => b.includes(x));
}

function initialState(): SotaFilterState {
	const sort = readQueryParam('sort');
	const status = listParam('status');
	return {
		status: status.length ? status : DEFAULT_STATUS,
		bench: listParam('bench'),
		area: listParam('area'),
		mode: listParam('mode'),
		lic: listParam('lic'),
		q: readQueryParam('q') ?? '',
		sort: (SORTS as readonly string[]).includes(sort ?? '') ? (sort as SotaFilterState['sort']) : 'bench',
	};
}

const EMPTY_STATE: SotaFilterState = { status: DEFAULT_STATUS, bench: [], area: [], mode: [], lic: [], q: '', sort: 'bench' };

function lastAudit(t: ShowcaseTask): string {
	const a = t.audit ?? {};
	return a.graduated_at || a.activated_at || a.audited_at || a.screened_at || '';
}

export function SotaFailPage({ boot }: { boot: PageBootstrap }) {
	const lang: Lang = boot.lang;
	const s = ui[lang].sf;
	const { data: feed, mode, error, loading } = useSotaShowcase(boot);
	const [state, setState] = useState<SotaFilterState>(EMPTY_STATE);
	const [openKey, setOpenKey] = useState<string | null>(null);
	const [ready, setReady] = useState(false);
	const [sheetOpen, setSheetOpen] = useState(false);
	const sheetToggleRef = useRef<HTMLButtonElement>(null);
	const closeSheet = useCallback(() => {
		setSheetOpen(false);
		window.requestAnimationFrame(() => {
			sheetToggleRef.current?.focus();
			document.getElementById('sf-results-title')?.scrollIntoView({ block: 'start' });
		});
	}, []);
	useEffect(() => {
		if (!sheetOpen) return;
		window.requestAnimationFrame(() => (document.querySelector('#sf-filter-sheet input') as HTMLInputElement | null)?.focus());
		const onKey = (e: KeyboardEvent) => {
			if (e.key === 'Escape') closeSheet();
		};
		document.addEventListener('keydown', onKey);
		return () => document.removeEventListener('keydown', onKey);
	}, [sheetOpen, closeSheet]);
	const qTimer = useRef<number | null>(null);

	useEffect(() => {
		setState(initialState());
		setOpenKey(readQueryParam('task'));
		setReady(true);
	}, []);

	// Before any task is signed off (0 active / graduated), open on the disputed set instead of an empty grid.
	const autoWidened = useRef(false);
	useEffect(() => {
		if (!ready || !feed || autoWidened.current || readQueryParam('status')) return;
		autoWidened.current = true;
		const c = showcaseCounts(feed);
		if (c.active + c.candidate_verified + c.graduated === 0 && c.disputed > 0) {
			setState((prev) => (sameSet(prev.status, DEFAULT_STATUS) ? { ...prev, status: [...DEFAULT_STATUS, 'disputed'] } : prev));
		}
	}, [ready, feed]);

	// Mirror filter state into the URL (defaults are omitted so shared links stay short).
	useEffect(() => {
		if (!ready) return;
		if (qTimer.current) window.clearTimeout(qTimer.current);
		qTimer.current = window.setTimeout(() => {
			writeQueryParams({
				status: sameSet(state.status, DEFAULT_STATUS) ? null : state.status.join(',') || 'none',
				bench: state.bench.join(',') || null,
				area: state.area.join(',') || null,
				mode: state.mode.join(',') || null,
				lic: state.lic.join(',') || null,
				q: state.q.trim() || null,
				sort: state.sort === 'bench' ? null : state.sort,
				task: openKey,
			});
		}, 180);
		return () => {
			if (qTimer.current) window.clearTimeout(qTimer.current);
		};
	}, [ready, state, openKey]);

	const benchNames = useMemo(() => {
		const map = new Map<string, string>();
		for (const b of feed?.facets?.benchmarks ?? []) {
			const nm = b.name_i18n?.[lang] || b.name;
			if (nm) map.set(b.id, nm);
		}
		return map;
	}, [feed, lang]);

	const tasks = useMemo<ShowcaseTask[]>(
		() =>
			(feed?.tasks ?? []).map((t) => ({
				...t,
				benchmark_name: t.benchmark_name || benchNames.get(t.family_id) || t.family_id,
			})),
		[feed, benchNames],
	);

	const counts = useMemo(() => showcaseCounts(feed), [feed]);

	const matchesExceptStatus = useCallback(
		(t: ShowcaseTask, skip?: FacetKey) => {
			if (skip !== 'bench' && state.bench.length && !state.bench.includes(t.family_id)) return false;
			if (skip !== 'area' && state.area.length && !state.area.includes(t.area || 'unknown')) return false;
			if (skip !== 'mode' && state.mode.length && !state.mode.includes(t.failure_mode || 'unknown')) return false;
			if (skip !== 'lic' && state.lic.length && !state.lic.includes(isPermissive(t) ? 'preview' : 'pointer')) return false;
			const q = state.q.trim().toLowerCase();
			if (q) {
				const hay = [t.task_id, t.key, t.benchmark_name, localText(t.diagnosis, 'zh'), localText(t.diagnosis, 'en')]
					.join(' ')
					.toLowerCase();
				if (!hay.includes(q)) return false;
			}
			return true;
		},
		[state],
	);

	const filtered = useMemo(
		() => tasks.filter((t) => state.status.includes(t.status) && matchesExceptStatus(t)),
		[tasks, state.status, matchesExceptStatus],
	);

	const facets = useMemo<Record<FacetKey, FacetOption[]>>(() => {
		const tally = (key: FacetKey, pick: (t: ShowcaseTask) => string, label: (id: string) => string) => {
			const base = tasks.filter((t) => (key === 'status' ? matchesExceptStatus(t) : state.status.includes(t.status) && matchesExceptStatus(t, key)));
			const m = new Map<string, number>();
			for (const t of base) m.set(pick(t), (m.get(pick(t)) ?? 0) + 1);
			// Keep selected options visible even when the current filters leave them empty.
			for (const id of state[key] as string[]) if (!m.has(id)) m.set(id, 0);
			return [...m.entries()].map(([id, n]) => ({ id, n, label: label(id) }));
		};
		const status = tally('status', (t) => t.status, (id) => s.status[id] || id)
			.filter((o) => o.n > 0 || o.id === 'active' || o.id === 'disputed')
			.sort((a, b) => STATUS_FACETS.indexOf(a.id) - STATUS_FACETS.indexOf(b.id));
		const bench = tally('bench', (t) => t.family_id, (id) => benchNames.get(id) || tasks.find((t) => t.family_id === id)?.benchmark_name || id).sort(
			(a, b) => b.n - a.n || a.label.localeCompare(b.label),
		);
		const area = tally('area', (t) => t.area || 'unknown', (id) => ui[lang].areas[id] || id).sort((a, b) => b.n - a.n);
		const modeF = tally('mode', (t) => t.failure_mode || 'unknown', (id) => s.failureMode[id] || id).sort((a, b) => b.n - a.n);
		const lic = tally('lic', (t) => (isPermissive(t) ? 'preview' : 'pointer'), (id) => (id === 'preview' ? s.license.preview : s.license.pointer));
		return { status, bench, area, mode: modeF.length > 1 || state.mode.length ? modeF : [], lic: lic.length > 1 || state.lic.length ? lic : [] };
	}, [tasks, state, matchesExceptStatus, benchNames, lang, s]);

	const groups = useMemo(() => {
		if (state.sort !== 'bench') {
			const list = [...filtered].sort((a, b) =>
				state.sort === 'recent'
					? lastAudit(b).localeCompare(lastAudit(a)) || a.task_id.localeCompare(b.task_id)
					: failedModels(b.models) - failedModels(a.models) || statusRank(a.status) - statusRank(b.status) || a.task_id.localeCompare(b.task_id),
			);
			return [{ id: '', name: '', tasks: list }];
		}
		const m = new Map<string, ShowcaseTask[]>();
		for (const t of filtered) {
			const arr = m.get(t.family_id) ?? [];
			arr.push(t);
			m.set(t.family_id, arr);
		}
		return [...m.entries()]
			.map(([id, list]) => ({
				id,
				name: list[0]?.benchmark_name || id,
				tasks: list.sort((a, b) => statusRank(a.status) - statusRank(b.status) || a.task_id.localeCompare(b.task_id, undefined, { numeric: true })),
			}))
			.sort((a, b) => b.tasks.length - a.tasks.length || a.name.localeCompare(b.name));
	}, [filtered, state.sort]);

	const openTask = useMemo(() => (openKey ? tasks.find((t) => t.key === openKey) ?? null : null), [tasks, openKey]);

	const toggle = (key: FacetKey, id: string) =>
		setState((prev) => {
			const cur = prev[key] as string[];
			return { ...prev, [key]: cur.includes(id) ? cur.filter((x) => x !== id) : [...cur, id] };
		});

	const dirty =
		!sameSet(state.status, DEFAULT_STATUS) || state.bench.length + state.area.length + state.mode.length + state.lic.length > 0 || state.q.trim() !== '';

	const hrefFor = useCallback(
		(key: string) => {
			if (typeof window === 'undefined') return `?task=${encodeURIComponent(key)}`;
			const params = new URLSearchParams(window.location.search);
			params.set('task', key);
			return `${window.location.pathname}?${params.toString()}`;
		},
		// eslint-disable-next-line react-hooks/exhaustive-deps
		[state, openKey],
	);

	const shareUrl =
		typeof window !== 'undefined' && openTask
			? `${window.location.origin}${window.location.pathname}?task=${encodeURIComponent(openTask.key)}`
			: '';

	const activeFilterCount = state.bench.length + state.area.length + state.mode.length + state.lic.length + (sameSet(state.status, DEFAULT_STATUS) ? 0 : 1);
	const ribbon: { id: string; n: number }[] = [
		{ id: 'active', n: counts.active },
		...(counts.candidate_verified > 0 ? [{ id: 'candidate_verified', n: counts.candidate_verified }] : []),
		{ id: 'graduated', n: counts.graduated },
		{ id: 'disputed', n: counts.disputed },
	];
	const panelModels = feed?.panel?.models ?? [];

	return (
		<div className="sf-page">
			<div className="sf-ribbon" aria-busy={loading}>
				<ul className="sf-counts" aria-label={s.filterStatus}>
					{ribbon.map((r) => {
						const only = state.status.length === 1 && state.status[0] === r.id;
						return (
							<li key={r.id}>
								<button
									type="button"
									className={`sf-count sf-count-${r.id}${only ? ' is-on' : ''}`}
									aria-pressed={only}
									title={s.statusHint[r.id]}
									onClick={() => setState((prev) => ({ ...prev, status: only ? DEFAULT_STATUS : [r.id] }))}
								>
									<strong>{loading ? '–' : r.n}</strong>
									<span>{s.status[r.id]}</span>
								</button>
							</li>
						);
					})}
				</ul>
				{panelModels.length > 0 && (
					<p className="sf-panel">
						<span>{s.panelLabel}</span>
						{panelModels.map((m) => (
							<code key={m}>{m}</code>
						))}
					</p>
				)}
			</div>

			{error && !feed && (
				<p className="error-note" role="alert">
					{s.loadError}: {error}
				</p>
			)}
			{feed?.derived && <p className="sf-note">{s.derivedNote}</p>}

			<div className="sf-layout">
				<aside className={`sf-rail${sheetOpen ? ' is-open' : ''}`} aria-label={s.filters}>
					<SotaFailFilters
						id="sf-filter-sheet"
						lang={lang}
						state={state}
						facets={facets}
						onToggle={toggle}
						onQuery={(q) => setState((prev) => ({ ...prev, q }))}
						onClear={() => setState(EMPTY_STATE)}
						dirty={dirty}
					/>
					<button type="button" className="sf-sheet-done" onClick={closeSheet}>
						{s.showResults(filtered.length)}
					</button>
				</aside>

				<section className="sf-results" aria-labelledby="sf-results-title" aria-busy={loading}>
					<div className="sf-results-head">
						<h2 id="sf-results-title" className="sf-results-title" aria-live="polite">
							{loading ? s.loading : s.results(filtered.length)}
						</h2>
						<div className="sf-results-tools">
							<button
								ref={sheetToggleRef}
								type="button"
								className="sf-sheet-toggle"
								aria-expanded={sheetOpen}
								aria-controls="sf-filter-sheet"
								onClick={() => (sheetOpen ? closeSheet() : setSheetOpen(true))}
							>
								{sheetOpen ? s.hideFilters : activeFilterCount > 0 ? `${s.showFilters} · ${activeFilterCount}` : s.showFilters}
							</button>
							<label className="sf-sort">
								<span>{s.sortLabel}</span>
								<select
									value={state.sort}
									onChange={(e) => setState((prev) => ({ ...prev, sort: e.target.value as SotaFilterState['sort'] }))}
								>
									{SORTS.map((k) => (
										<option key={k} value={k}>
											{s.sort[k]}
										</option>
									))}
								</select>
							</label>
						</div>
					</div>

					{loading ? (
						<div className="sf-skel" aria-hidden="true">
							{Array.from({ length: 6 }, (_, i) => (
								<span key={i} className="sf-skel-card" />
							))}
						</div>
					) : filtered.length === 0 ? (
						<div className="sf-empty">
							<p>{s.noResults}</p>
							<p className="v6-muted">{s.noResultsHint}</p>
							{dirty && (
								<button type="button" className="sf-clear" onClick={() => setState(EMPTY_STATE)}>
									{s.clear}
								</button>
							)}
						</div>
					) : (
						groups.map((g) => (
							<div key={g.id || 'flat'} className="sf-group">
								{g.id && (
									<div className="sf-group-head">
										<h3>
											<a href={benchmarkHref(g.id, lang)}>{g.name}</a>
										</h3>
										<span className="sf-group-n">{s.groupCount(g.tasks.length)}</span>
									</div>
								)}
								<div className="sf-grid">
									{g.tasks.map((t) => (
										<SotaTaskCard
											key={t.key}
											task={t}
											lang={lang}
											href={hrefFor(t.key)}
											onOpen={(task) => setOpenKey(task.key)}
											showBenchmark={!g.id}
											selected={t.key === openKey}
										/>
									))}
								</div>
							</div>
						))
					)}
				</section>
			</div>

			<TaskDrawer task={openTask} lang={lang} mode={mode} panel={feed?.panel} onClose={() => setOpenKey(null)} shareUrl={shareUrl} />
		</div>
	);
}

export default SotaFailPage;
