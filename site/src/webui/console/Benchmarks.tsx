import { useEffect, useMemo, useState, type ReactNode } from 'react';
import { ui } from '../../i18n/ui';
import { AREA_ORDER, DISPATCH_ORDER, LICENSE_ORDER, link, readQueryParam, writeQueryParams } from '../data';
import { localizedNote, type BenchmarkDetailFeed } from '../dataClient';
import { STAGE_FLOW, type Bench, type Cell, type ConsoleData } from './model';
import { Chip, Drawer, Inline, Section, certifyTone, stamp, tc, workerTone } from './parts';

const COLUMN_PAGE = 40;
const MATRIX_PAGE = 50;

function Pips({ level }: { level: number }) {
	if (level < 0) return null;
	return (
		<span className="level" title={`L${level}`}>
			<span className="pips" aria-hidden="true">
				{[1, 2, 3, 4].map((i) => (
					<span key={i} className={i <= level ? 'on' : ''} />
				))}
			</span>
			L{level}
		</span>
	);
}

function dispatchLabel(key: string, d: ConsoleData) {
	const st = ui[d.lang].status.dispatch;
	if (key.startsWith('needs:')) return `${st.needs}${d.newKinds[key.slice(6)]?.label ?? key.slice(6)}`;
	return st[key as 'ready'] ?? key;
}

function Card({ b, d, open }: { b: Bench; d: ConsoleData; open: (b: Bench) => void }) {
	const t = tc(d.lang);
	const u = ui[d.lang];
	const worker = b.workers[b.workers.length - 1];
	return (
		<li>
			<button type="button" className={`kcard stage-${b.stage}`} onClick={() => open(b)} aria-label={`${b.name} (${b.id}) · ${t.bench.details}`}>
				<span className="kcard-top">
					<span className="kcard-title">{b.name}</span>
					{b.priority && <span className="prio">P{b.priority}</span>}
				</span>
				<code className="kcard-id">{b.id}</code>
				<span className="kcard-meta">
					<span className="muted">{u.areas[b.area] ?? b.area}</span>
					{b.stage === 'onboarded' ? (
						<>
							<Pips level={b.level} />
							{b.entry_count > 1 && <span className="muted">{u.status.entries(b.entry_count)}</span>}
						</>
					) : (
						<span className={`tag dispatch-${b.dispatch.split(':')[0]}`}>
							{b.dispatch.startsWith('needs:') ? u.status.dispatch.needsShort : dispatchLabel(b.dispatch, d)}
						</span>
					)}
					{worker && (
						<Chip tone={workerTone(worker.state)} dot title={`${worker.wave} · ${worker.id}`}>
							{t.dispatch.states[worker.state] ?? worker.state}
						</Chip>
					)}
				</span>
			</button>
		</li>
	);
}

function Column({ title, items, d, open, hint }: { title: string; items: Bench[]; d: ConsoleData; open: (b: Bench) => void; hint?: string }) {
	const t = tc(d.lang);
	const st = ui[d.lang].status;
	const [limit, setLimit] = useState(COLUMN_PAGE);
	const shown = items.slice(0, limit);
	const remaining = items.length - shown.length;
	return (
		<div className="kcol">
			<h3 className="kcol-head" title={hint}>
				{title} <span className="count">{items.length}</span>
			</h3>
			<ul className="kcol-list">
				{shown.map((b) => (
					<Card key={b.id} b={b} d={d} open={open} />
				))}
			</ul>
			{items.length > COLUMN_PAGE && (
				<div className="more-actions">
					{remaining > 0 && (
						<button type="button" className="more-btn" onClick={() => setLimit((n) => n + COLUMN_PAGE)}>
							{t.bench.more(Math.min(COLUMN_PAGE, remaining))} ▾
						</button>
					)}
					{remaining > COLUMN_PAGE && (
						<button type="button" className="more-btn" onClick={() => setLimit(items.length)}>
							{st.showAll(items.length)}
						</button>
					)}
					{limit > COLUMN_PAGE && (
						<button type="button" className="more-btn" onClick={() => setLimit(COLUMN_PAGE)}>
							{st.showLess} ▴
						</button>
					)}
				</div>
			)}
			{items.length === 0 && <p className="kcol-empty">{t.dispatch.empty}</p>}
		</div>
	);
}

function Detail({
	b,
	d,
	detail,
	loading,
	error,
	retry,
	close,
}: {
	b: Bench;
	d: ConsoleData;
	detail?: BenchmarkDetailFeed;
	loading: boolean;
	error?: string;
	retry: () => void;
	close: () => void;
}) {
	const t = tc(d.lang);
	const u = ui[d.lang];
	const st = u.status;
	const note = detail ? localizedNote(detail.note, d.lang) : b.note_short;
	const workers = detail?.workers?.length ? detail.workers : b.workers;
	const plan = detail?.plan;
	const facts: [string, ReactNode][] = [
		[st.col.stage, d.stages[b.stage] ?? b.stage],
		[t.bench.kind, plan?.kind ?? b.kind],
		[t.bench.tasks, (detail?.tasks ?? b.tasks)?.toLocaleString('en-US')],
		[st.col.level, b.level >= 0 ? `L${b.level} ${st.levels[b.level]}` : null],
		[st.col.coverage, b.stage === 'onboarded' ? `${st.coverage[b.coverage]} · ${b.tested}${b.tasks ? `/${b.tasks}` : ''}` : null],
		[st.plan.dispatch, b.stage === 'onboarded' ? null : dispatchLabel(b.dispatch, d)],
		[t.bench.access, (plan?.access ?? b.access) ? d.access[(plan?.access ?? b.access)!] ?? (plan?.access ?? b.access) : null],
		[t.bench.priority, (plan?.priority ?? b.priority) ? `P${plan?.priority ?? b.priority}` : null],
		[t.bench.year, plan?.year ?? b.year],
		[st.plan.license, plan?.license ?? null],
		[st.plan.location, plan?.location ? <code>{plan.location}</code> : null],
	];
	return (
		<Drawer title={b.name} sub={<code>{b.id}</code>} onClose={close} closeLabel={t.close}>
			{loading && !detail ? (
				<div className="skel-detail" aria-busy="true">
					<span className="muted">{st.loadingDetail}</span>
					<div className="skel skel-line" />
					<div className="skel skel-line short" />
				</div>
			) : error && !detail ? (
				<p className="error-note">
					{st.loadError}: {error}{' '}
					<button type="button" className="ghost small" onClick={retry}>
						{st.retry}
					</button>
				</p>
			) : null}
			{note && (
				<p className="detail-note">
					<Inline text={note} />
				</p>
			)}
			<dl className="dfacts">
				{facts
					.filter(([, v]) => v !== null && v !== undefined && v !== '')
					.map(([k, v]) => (
						<div key={k}>
							<dt>{k}</dt>
							<dd>{v}</dd>
						</div>
					))}
			</dl>
			{detail?.upstream && (
				<p>
					<a href={detail.upstream} target="_blank" rel="noreferrer">
						{t.bench.upstream} ↗
					</a>
				</p>
			)}
			{workers.length > 0 && (
				<>
					<h3>{t.bench.workers}</h3>
					<ul className="plain">
						{workers.map((w) => (
							<li key={`${w.wave}/${w.id}`}>
								<Chip tone={workerTone(w.state)} dot>
									{t.dispatch.states[w.state] ?? w.state}
								</Chip>{' '}
								{w.wave} · <code>{w.id}</code>
								{w.certify && (
									<>
										{' '}
										<Chip tone={certifyTone(w.certify)}>
											{d.lang === 'zh' ? '认证' : 'certify'} {w.certify}
										</Chip>
									</>
								)}
							</li>
						))}
					</ul>
				</>
			)}
			{detail && detail.entries.length > 0 && (
				<>
					<h3>{t.bench.entries}</h3>
					<div className="table-wrap">
						<table className="compact">
							<thead>
								<tr>
									<th scope="col">{d.lang === 'zh' ? '条目编号' : 'ID'}</th>
									<th scope="col" className="num">
										{t.bench.tasks}
									</th>
									<th scope="col">{st.col.level}</th>
									<th scope="col">{t.bench.state}</th>
									<th scope="col">{t.bench.models}</th>
								</tr>
							</thead>
							<tbody>
								{detail.entries.map((e) => (
									<tr key={e.id}>
										<td>
											<code>{e.id}</code>
											<span className="sub">{e.kind}</span>
										</td>
										<td className="num">{e.tasks ?? '—'}</td>
										<td>
											<Pips level={e.level} />
										</td>
										<td>
											<span className={`tag rec-${e.state}`} title={e.reasons.join('; ')}>
												{st.records[e.state]}
											</span>
											{e.certified_at && <span className="sub">{stamp(e.certified_at, d.lang)}</span>}
										</td>
										<td className="wrap">
											{e.tested_models.length ? e.tested_models.map((m) => `${m.model} ${m.passed}/${m.tasks}`).join(' · ') : '—'}
										</td>
									</tr>
								))}
							</tbody>
						</table>
					</div>
				</>
			)}
		</Drawer>
	);
}

type MatrixSort = 'name' | 'rate-desc' | 'rate-asc' | 'tasks';

/** Scalable benchmark × model heatmap: filters by active benchmark list, supports model chips, sorting, and 50-row windowing. */
export function Matrix({
	cells,
	d,
	allowedEntryIds,
	loading,
}: {
	cells: Cell[];
	d: ConsoleData;
	allowedEntryIds?: Set<string> | null;
	loading?: boolean;
}) {
	const t = tc(d.lang);
	const st = ui[d.lang].status;
	const [selectedModels, setSelectedModels] = useState<Set<string>>(new Set());
	const [sortBy, setSortBy] = useState<MatrixSort>('name');
	const [limit, setLimit] = useState(MATRIX_PAGE);

	const allModels = useMemo(() => [...new Set(cells.map((c) => c.model))].sort(), [cells]);
	const activeModels = useMemo(
		() => (selectedModels.size ? allModels.filter((m) => selectedModels.has(m)) : allModels),
		[allModels, selectedModels],
	);

	const filteredCells = useMemo(() => {
		const modelSet = new Set(activeModels);
		const byFilter = cells.filter((c) => modelSet.has(c.model) && (!allowedEntryIds || allowedEntryIds.has(c.benchmark)));
		return byFilter;
	}, [cells, activeModels, allowedEntryIds]);

	const at = useMemo(() => new Map(filteredCells.map((c) => [`${c.benchmark}\u0000${c.model}`, c])), [filteredCells]);

	const benches = useMemo(() => {
		const stats = new Map<string, { passed: number; scored: number }>();
		for (const c of filteredCells) {
			const cur = stats.get(c.benchmark) ?? { passed: 0, scored: 0 };
			cur.passed += c.passed;
			cur.scored += c.passed + c.failed;
			stats.set(c.benchmark, cur);
		}
		const names = [...stats.keys()];
		return names.sort((a, b) => {
			const sa = stats.get(a)!;
			const sb = stats.get(b)!;
			const ra = sa.scored ? sa.passed / sa.scored : -1;
			const rb = sb.scored ? sb.passed / sb.scored : -1;
			if (sortBy === 'rate-desc') return rb - ra || sb.scored - sa.scored || a.localeCompare(b);
			if (sortBy === 'rate-asc') return ra - rb || sb.scored - sa.scored || a.localeCompare(b);
			if (sortBy === 'tasks') return sb.scored - sa.scored || rb - ra || a.localeCompare(b);
			return a.localeCompare(b);
		});
	}, [filteredCells, sortBy]);

	const toggleModel = (m: string) => {
		setSelectedModels((prev) => {
			const next = new Set(prev);
			if (!next.delete(m)) next.add(m);
			return next;
		});
	};

	if (loading && !cells.length) {
		return (
			<div className="skel-detail" aria-busy="true">
				<span className="muted">{st.loading}</span>
				<div className="skel skel-line" />
			</div>
		);
	}
	if (!cells.length) return <p className="empty-note">{t.bench.noMatrix}</p>;

	const visibleBenches = benches.slice(0, limit);
	const remaining = benches.length - visibleBenches.length;

	return (
		<>
			<div className="matrix-controls">
				<div className="seg" role="group" aria-label={t.bench.matrixSort}>
					<span className="seg-label">{t.bench.matrixSort}</span>
					{(
						[
							['name', t.bench.sortName],
							['rate-desc', t.bench.sortRateDesc],
							['rate-asc', t.bench.sortRateAsc],
							['tasks', t.bench.sortTasks],
						] as [MatrixSort, string][]
					).map(([key, label]) => (
						<button key={key} type="button" aria-pressed={sortBy === key} onClick={() => setSortBy(key)}>
							{label}
						</button>
					))}
				</div>
				{allModels.length > 1 && (
					<div className="model-chips" role="group" aria-label={t.bench.matrixModels}>
						<button type="button" className="model-chip" aria-pressed={selectedModels.size === 0} onClick={() => setSelectedModels(new Set())}>
							{t.bench.matrixAllModels}
						</button>
						{allModels.map((m) => (
							<button key={m} type="button" className="model-chip" aria-pressed={selectedModels.has(m)} onClick={() => toggleModel(m)}>
								{m}
							</button>
						))}
					</div>
				)}
				<span className="muted matrix-count">{t.bench.matrixShowing(visibleBenches.length, benches.length)}</span>
			</div>

			{benches.length === 0 ? (
				<p className="empty-note">{t.bench.noMatrix}</p>
			) : (
				<>
					<div className="table-wrap matrix-wrap">
						<table className="matrix">
							<thead>
								<tr>
									<th scope="col">{t.runs.col.benchmark}</th>
									{activeModels.map((m) => (
										<th key={m} scope="col" className="mcol">
											<span>{m}</span>
										</th>
									))}
								</tr>
							</thead>
							<tbody>
								{visibleBenches.map((b) => (
									<tr key={b}>
										<th scope="row">
											<code>{b}</code>
										</th>
										{activeModels.map((m) => {
											const c = at.get(`${b}\u0000${m}`);
											if (!c) return <td key={m} className="hm-empty" aria-label="—" />;
											const scored = c.passed + c.failed;
											const rate = scored ? c.passed / scored : 0;
											const band = scored ? Math.min(4, Math.floor(rate * 5)) : -1;
											return (
												<td
													key={m}
													className={`hm hm-${band}`}
													title={`${b} × ${m}: ${c.passed}/${scored}${c.unscored ? ` · ${t.bench.unscored(c.unscored)}` : ''}`}
												>
													<span className="hm-val">
														{scored ? `${c.passed}/${scored}` : '—'}
														{c.unscored > 0 && <span className="hm-un">+{c.unscored}?</span>}
													</span>
												</td>
											);
										})}
									</tr>
								))}
							</tbody>
						</table>
					</div>
					{benches.length > MATRIX_PAGE && (
						<div className="more-actions matrix-more">
							{remaining > 0 && (
								<button type="button" className="ghost small" onClick={() => setLimit((n) => n + MATRIX_PAGE)}>
									{t.bench.matrixMore(Math.min(MATRIX_PAGE, remaining))} ▾
								</button>
							)}
							{remaining > MATRIX_PAGE && (
								<button type="button" className="ghost small" onClick={() => setLimit(benches.length)}>
									{st.showAll(benches.length)}
								</button>
							)}
							{limit > MATRIX_PAGE && (
								<button type="button" className="ghost small" onClick={() => setLimit(MATRIX_PAGE)}>
									{st.showLess} ▴
								</button>
							)}
						</div>
					)}
				</>
			)}
		</>
	);
}

export function Benchmarks({
	d,
	stageFilter,
	setStageFilter,
	details,
	detailLoading,
	detailErrors,
	fetchDetail,
	ensureMatrix,
	matrixLoading,
}: {
	d: ConsoleData;
	stageFilter: string | null;
	setStageFilter: (s: string | null) => void;
	details: Record<string, BenchmarkDetailFeed>;
	detailLoading: Record<string, boolean>;
	detailErrors: Record<string, string>;
	fetchDetail: (id: string) => Promise<BenchmarkDetailFeed | null>;
	ensureMatrix: () => void;
	matrixLoading: boolean;
}) {
	const t = tc(d.lang);
	const u = ui[d.lang];
	const st = u.status;

	const [view, setView] = useState<'stage' | 'dispatch'>(() => (readQueryParam('view') === 'dispatch' ? 'dispatch' : 'stage'));
	const [query, setQuery] = useState(() => readQueryParam('q') ?? '');
	const [area, setArea] = useState(() => readQueryParam('area') ?? '');
	const [levelFilter, setLevelFilter] = useState(() => readQueryParam('level') ?? '');
	const [covFilter, setCovFilter] = useState(() => readQueryParam('coverage') ?? '');
	const [licFilter, setLicFilter] = useState(() => readQueryParam('license') ?? '');
	const [dispFilter, setDispFilter] = useState(() => readQueryParam('dispatch') ?? '');
	const [open, setOpen] = useState<Bench | null>(null);
	const [source, setSource] = useState<'coverage' | 'runs'>('coverage');

	// Lazily load matrix.json / /api/matrix when the Benchmarks tab renders.
	useEffect(() => {
		ensureMatrix();
	}, [ensureMatrix]);

	// Persist active filters & view in URL query params so reload/sharing keeps exact state.
	useEffect(() => {
		writeQueryParams({
			view: view === 'stage' ? null : view,
			stage: stageFilter,
			area: area || null,
			level: levelFilter || null,
			coverage: covFilter || null,
			license: licFilter || null,
			dispatch: dispFilter || null,
			q: query.trim() || null,
		});
	}, [view, stageFilter, area, levelFilter, covFilter, licFilter, dispFilter, query]);

	const openDrawer = (b: Bench) => {
		setOpen(b);
		if (!details[b.id]) {
			fetchDetail(b.id);
		}
	};

	const q = query.trim().toLowerCase();
	const hasFilters = Boolean(stageFilter || area || levelFilter || covFilter || licFilter || dispFilter || q);
	const clearFilters = () => {
		setStageFilter(null);
		setArea('');
		setLevelFilter('');
		setCovFilter('');
		setLicFilter('');
		setDispFilter('');
		setQuery('');
	};

	const areaOptions = useMemo(() => {
		const present = new Set(d.benchmarks.map((b) => b.area));
		return [...AREA_ORDER.filter((a) => present.has(a)), ...[...present].filter((a) => !AREA_ORDER.includes(a)).sort()];
	}, [d.benchmarks]);

	const shown = useMemo(
		() =>
			d.benchmarks.filter((b) => {
				if (stageFilter) {
					if (stageFilter === 'certified') {
						if (b.certified_count <= 0) return false;
					} else if (b.stage !== stageFilter) {
						return false;
					}
				}
				if (area && b.area !== area) return false;
				if (levelFilter) {
					if (levelFilter === 'none') {
						if (b.level >= 0) return false;
					} else if (String(b.level) !== levelFilter) {
						return false;
					}
				}
				if (covFilter && b.coverage !== covFilter) return false;
				if (licFilter && b.license_class !== licFilter) return false;
				if (dispFilter && b.dispatch.split(':')[0] !== dispFilter) return false;
				if (q) {
					const haystack = [b.id, b.name, ...b.entry_ids, b.note_short];
					if (!haystack.some((x) => x && x.toLowerCase().includes(q))) return false;
				}
				return true;
			}),
		[d.benchmarks, stageFilter, area, levelFilter, covFilter, licFilter, dispFilter, q],
	);

	const columns = useMemo(() => {
		const rank = (b: Bench) => (b.priority ?? 4) * 10 - b.level;
		const sort = (list: Bench[]) => [...list].sort((a, b) => rank(a) - rank(b) || a.name.localeCompare(b.name));
		if (view === 'stage') {
			const keys = [...STAGE_FLOW, ...new Set(shown.map((b) => b.stage).filter((s) => !STAGE_FLOW.includes(s)))];
			return keys.map((k) => ({ key: k, title: d.stages[k] ?? k, items: sort(shown.filter((b) => b.stage === k)) }));
		}
		const needs = [...new Set(shown.map((b) => b.dispatch).filter((k) => k.startsWith('needs:')))].sort(
			(a, b) => shown.filter((x) => x.dispatch === b).length - shown.filter((x) => x.dispatch === a).length,
		);
		const keys = ['ready', ...needs, 'research', 'unavailable', 'done', 'rejected'];
		return keys
			.map((k) => ({ key: k, title: dispatchLabel(k, d), items: sort(shown.filter((b) => b.dispatch === k)) }))
			.filter((c) => c.items.length || ['ready', 'research', 'done'].includes(c.key));
	}, [shown, view, d]);

	const cells = source === 'runs' && d.live ? d.runCells : d.coverageCells;
	const allowedEntryIds = useMemo(() => {
		if (!hasFilters) return null;
		return new Set(shown.flatMap((b) => [b.id, ...b.entry_ids]));
	}, [hasFilters, shown]);

	return (
		<>
			<div className="toolbar">
				<div className="seg" role="group" aria-label={t.bench.view}>
					<span className="seg-label">{t.bench.view}</span>
					<button type="button" aria-pressed={view === 'stage'} onClick={() => setView('stage')}>
						{t.bench.byStage}
					</button>
					<button type="button" aria-pressed={view === 'dispatch'} onClick={() => setView('dispatch')}>
						{t.bench.byDispatch}
					</button>
				</div>
				<input
					type="search"
					className="search"
					placeholder={t.bench.search}
					aria-label={t.bench.search}
					value={query}
					onChange={(e) => setQuery(e.target.value)}
				/>
				{stageFilter && (
					<button type="button" className="filter-pill" onClick={() => setStageFilter(null)}>
						{t.funnelStages[stageFilter] ?? stageFilter} <span aria-hidden="true">✕</span>
						<span className="sr-only">{t.close}</span>
					</button>
				)}
			</div>

			<div className="facets">
				<label className="facet">
					<span>{st.filters.area}</span>
					<select value={area} onChange={(e) => setArea(e.target.value)}>
						<option value="">{st.filters.all}</option>
						{areaOptions.map((a) => (
							<option key={a} value={a}>
								{u.areas[a] ?? a}
							</option>
						))}
					</select>
				</label>
				<label className="facet">
					<span>{st.filters.level}</span>
					<select value={levelFilter} onChange={(e) => setLevelFilter(e.target.value)}>
						<option value="">{st.filters.all}</option>
						{[4, 3, 2, 1, 0].map((l) => (
							<option key={l} value={String(l)}>
								L{l} {st.levels[l]}
							</option>
						))}
						<option value="none">{st.notOnboarded}</option>
					</select>
				</label>
				<label className="facet">
					<span>{st.filters.coverage}</span>
					<select value={covFilter} onChange={(e) => setCovFilter(e.target.value)}>
						<option value="">{st.filters.all}</option>
						{(['full', 'partial', 'none'] as const).map((c) => (
							<option key={c} value={c}>
								{st.coverage[c]}
							</option>
						))}
					</select>
				</label>
				<label className="facet">
					<span>{st.filters.license}</span>
					<select value={licFilter} onChange={(e) => setLicFilter(e.target.value)}>
						<option value="">{st.filters.all}</option>
						{LICENSE_ORDER.map((l) => (
							<option key={l} value={l}>
								{st.license_[l]}
							</option>
						))}
					</select>
				</label>
				<label className="facet">
					<span>{st.filters.dispatch}</span>
					<select value={dispFilter} onChange={(e) => setDispFilter(e.target.value)}>
						<option value="">{st.filters.all}</option>
						{DISPATCH_ORDER.map((x) => (
							<option key={x} value={x}>
								{st.dispatch[(x === 'needs' ? 'needsShort' : x) as 'ready']}
							</option>
						))}
					</select>
				</label>
				<span className="facet-count muted">{st.filters.showing(shown.length, d.benchmarks.length)}</span>
				{hasFilters && (
					<button type="button" className="ghost small" onClick={clearFilters}>
						{st.filters.clear}
					</button>
				)}
			</div>

			<div className={`kanban cols-${columns.length}`}>
				{columns.map((c) => (
					<Column key={`${view}:${c.key}`} title={c.title} items={c.items} d={d} open={openDrawer} />
				))}
			</div>
			{shown.length === 0 && <p className="empty-note">{t.bench.empty}</p>}

			<Section
				id="c-matrix"
				title={t.bench.matrix}
				note={t.bench.matrixNote}
				controls={
					d.live && (
						<div className="seg" role="group" aria-label={t.bench.source}>
							<span className="seg-label">{t.bench.source}</span>
							<button type="button" aria-pressed={source === 'coverage'} onClick={() => setSource('coverage')}>
								{t.bench.sourceCoverage}
							</button>
							<button type="button" aria-pressed={source === 'runs'} onClick={() => setSource('runs')}>
								{t.bench.sourceRuns}
							</button>
						</div>
					)
				}
			>
				<Matrix cells={cells} d={d} allowedEntryIds={allowedEntryIds} loading={matrixLoading} />
				<p className="legend-row" aria-hidden="true">
					<span>0%</span>
					{[0, 1, 2, 3, 4].map((b) => (
						<span key={b} className={`hm-swatch hm-${b}`} />
					))}
					<span>100%</span>
				</p>
			</Section>
			{open && (
				<Detail
					b={open}
					d={d}
					detail={details[open.id]}
					loading={Boolean(detailLoading[open.id])}
					error={detailErrors[open.id]}
					retry={() => fetchDetail(open.id)}
					close={() => setOpen(null)}
				/>
			)}
			<p className="section-foot">
				<a href={link('benchmarks/', d.lang)}>{u.nav.status} →</a>
			</p>
		</>
	);
}
