import { useMemo, useState } from 'react';
import { ui, type Lang } from '../../i18n/ui';
import {
	useBenchmarkTasks,
	type BenchmarkDetailFeedV2,
	type KmSummary,
	type PageBootstrap,
	type SotaTaskRow,
} from '../dataClient';
import { humanizeTag, shortDate } from '../format';

type EvolutionBlock = BenchmarkDetailFeedV2['evolution'];
type SortKey = 'survival_days' | 'activated_at' | 'status' | 'task_id';

const STATUS_ORDER: SotaTaskRow['status'][] = ['active', 'graduated', 'disputed', 'retired'];
const PAGE_SIZE = 25;

function SotaTileGrid({ rows, lang }: { rows: SotaTaskRow[]; lang: Lang }) {
	const b = ui[lang].bench;
	const counts = useMemo(() => {
		const map: Record<SotaTaskRow['status'], number> = { active: 0, graduated: 0, disputed: 0, retired: 0 };
		for (const r of rows) map[r.status] = (map[r.status] ?? 0) + 1;
		return map;
	}, [rows]);

	return (
		<div className="evo-block">
			<div className="evo-block-head">
				<h3>{b.evoTilesTitle}</h3>
				<div className="evo-legend">
					{STATUS_ORDER.map((st) => (
						<span key={st} className="evo-legend-item">
							<i className={`evo-dot evo-st-${st}`} />
							{b.evoStatus[st]} <strong>{counts[st]}</strong>
						</span>
					))}
				</div>
			</div>
			<div className="evo-tiles" role="list" aria-label={b.evoTilesTitle}>
				{rows.map((r) => (
					<span
						key={`${r.catalog_id}:${r.task_id}`}
						role="listitem"
						className={`evo-tile evo-st-${r.status}`}
						title={`${r.task_id} · ${b.evoStatus[r.status] || r.status} · ${b.evoDays(r.survival_days)}${
							r.first_solver ? ` · ${b.evoFirstSolver(r.first_solver)}` : ''
						}`}
						aria-label={`${r.task_id}, ${b.evoStatus[r.status] || r.status}, ${b.evoDays(r.survival_days)}`}
					/>
				))}
			</div>
		</div>
	);
}

function SurvivalLanes({ rows, lang }: { rows: SotaTaskRow[]; lang: Lang }) {
	const b = ui[lang].bench;
	const maxDays = Math.max(1, ...rows.map((r) => r.survival_days));
	const ordered = useMemo(
		() =>
			rows
				.slice()
				.sort((a, c) => c.survival_days - a.survival_days || a.task_id.localeCompare(c.task_id))
				.slice(0, 60),
		[rows],
	);

	return (
		<div className="evo-block evo-lanes-wrap">
			<h3>{b.evoLanesTitle}</h3>
			<ol className="evo-lanes">
				{ordered.map((r) => {
					const pct = Math.max(3, Math.min(100, (r.survival_days / maxDays) * 100));
					return (
						<li key={`${r.catalog_id}:${r.task_id}`} className="evo-lane">
							<code className="evo-lane-id" title={r.task_id}>
								{r.task_id}
							</code>
							<span className="evo-lane-track" aria-hidden="true">
								<span className={`evo-lane-bar evo-st-${r.status}`} style={{ width: `${pct}%` }} />
							</span>
							<span className="evo-lane-meta bd-num">
								<span className={`ldg-pill evo-pill-${r.status}`}>{b.evoStatus[r.status] || r.status}</span>
								<span>{b.evoDays(r.survival_days)}</span>
								{r.first_solver && <span className="evo-solver">{b.evoFirstSolver(r.first_solver)}</span>}
							</span>
						</li>
					);
				})}
			</ol>
		</div>
	);
}

function KmCurve({ km, lang }: { km: KmSummary; lang: Lang }) {
	const b = ui[lang].bench;
	const pts = km.points;
	const width = 560;
	const height = 180;
	const padL = 40;
	const padR = 16;
	const padT = 16;
	const padB = 28;
	const innerW = width - padL - padR;
	const innerH = height - padT - padB;
	const maxDay = Math.max(km.max_days ?? 0, ...pts.map((p) => p[0]), 1);
	const x = (d: number) => padL + (d / maxDay) * innerW;
	const y = (s: number) => padT + (1 - Math.max(0, Math.min(1, s))) * innerH;

	let pathD = '';
	if (pts.length > 0) {
		pathD = `M ${x(0).toFixed(1)} ${y(1).toFixed(1)}`;
		for (const [day, s] of pts) {
			pathD += ` H ${x(day).toFixed(1)} V ${y(s).toFixed(1)}`;
		}
		pathD += ` H ${x(maxDay).toFixed(1)}`;
	}
	const medianLabel =
		km.median_days !== null ? b.evoMedian(km.median_days) : b.evoMedianUnreached(km.max_days ?? null);

	return (
		<div className="evo-block">
			<div className="evo-block-head">
				<h3>{b.evoKmTitle}</h3>
				<span className="bd-num">
					{medianLabel} · {b.evoEventsCensored(km.events, km.censored)}
				</span>
			</div>
			<svg className="evo-km-full" viewBox={`0 0 ${width} ${height}`} role="img" aria-label={`${b.evoKmTitle} · ${medianLabel}`}>
				{/* Grid lines at 100%, 50%, 0% */}
				{[1, 0.5, 0].map((v) => (
					<g key={v}>
						<line
							x1={padL}
							y1={y(v)}
							x2={width - padR}
							y2={y(v)}
							stroke={v === 0.5 ? 'var(--db-edge)' : 'var(--db-rule)'}
							strokeDasharray={v === 0.5 ? '4 4' : undefined}
							strokeWidth={1}
						/>
						<text x={padL - 8} y={y(v) + 4} textAnchor="end" className="evo-axis-text">
							{Math.round(v * 100)}%
						</text>
					</g>
				))}
				{/* X-axis ticks */}
				{[0, maxDay / 2, maxDay].map((d, idx) => (
					<text key={idx} x={x(d)} y={height - 8} textAnchor={idx === 0 ? 'start' : idx === 2 ? 'end' : 'middle'} className="evo-axis-text">
						{b.evoAxisDay(Math.round(d))}
					</text>
				))}
				{pathD && <path d={pathD} fill="none" stroke="var(--evo-open)" strokeWidth={2.2} strokeLinejoin="round" />}
				{km.median_days !== null && (
					<circle cx={x(km.median_days)} cy={y(0.5)} r={3.5} fill="var(--evo-open)" />
				)}
			</svg>
			{/* Screen-reader accessible text table per spec §4.3 */}
			<table className="sr-only">
				<caption>{b.evoKmTitle}</caption>
				<thead>
					<tr>
						<th>{b.evoColDay}</th>
						<th>S(t)</th>
					</tr>
				</thead>
				<tbody>
					{pts.map(([day, s], idx) => (
						<tr key={idx}>
							<td>{day}</td>
							<td>{Math.round(s * 100)}%</td>
						</tr>
					))}
				</tbody>
			</table>
		</div>
	);
}

function TaskIndexTable({
	boot,
	id,
	inlineRows,
	hasRemoteFile,
	lang,
}: {
	boot: PageBootstrap;
	id: string;
	inlineRows: SotaTaskRow[] | null;
	hasRemoteFile: boolean;
	lang: Lang;
}) {
	const b = ui[lang].bench;
	const [open, setOpen] = useState(false);
	const [shard, setShard] = useState(0);
	const [page, setPage] = useState(0);
	const [sortKey, setSortKey] = useState<SortKey>('survival_days');
	const [sortDesc, setSortDesc] = useState(true);

	const shouldFetch = open && hasRemoteFile && (!inlineRows || shard > 0);
	const { data: remote, loading, error } = useBenchmarkTasks(boot, id, shouldFetch, shard);

	const rows: SotaTaskRow[] = useMemo(() => {
		const src = remote?.rows ?? (shard === 0 ? inlineRows ?? [] : []);
		const copy = src.slice();
		copy.sort((a, c) => {
			let cmp = 0;
			if (sortKey === 'survival_days') cmp = a.survival_days - c.survival_days;
			else if (sortKey === 'activated_at') cmp = (a.activated_at || '').localeCompare(c.activated_at || '');
			else if (sortKey === 'status') cmp = STATUS_ORDER.indexOf(a.status) - STATUS_ORDER.indexOf(c.status);
			else cmp = a.task_id.localeCompare(c.task_id);
			return sortDesc ? -cmp : cmp;
		});
		return copy;
	}, [remote, inlineRows, shard, sortKey, sortDesc]);

	const totalCount = remote?.total ?? inlineRows?.length ?? 0;
	const shardCount = remote?.shard?.count ?? 1;
	const totalPages = Math.max(1, Math.ceil(rows.length / PAGE_SIZE));
	const clampedPage = Math.min(page, totalPages - 1);
	const visible = rows.slice(clampedPage * PAGE_SIZE, (clampedPage + 1) * PAGE_SIZE);

	const toggleSort = (key: SortKey) => {
		if (sortKey === key) setSortDesc((v) => !v);
		else {
			setSortKey(key);
			setSortDesc(key === 'survival_days' || key === 'activated_at');
		}
		setPage(0);
	};

	const sortDir = (key: SortKey): 'ascending' | 'descending' | 'none' =>
		sortKey === key ? (sortDesc ? 'descending' : 'ascending') : 'none';
	const sortMark = (key: SortKey) => (
		<span className={`evo-sort-ind${sortKey === key ? ' is-active' : ''}`} aria-hidden="true">
			{sortKey === key ? (sortDesc ? '▼' : '▲') : '⇅'}
		</span>
	);

	return (
		<div className="evo-index-wrap">
			<button type="button" className="db-ctrl-btn" aria-expanded={open} onClick={() => setOpen((v) => !v)}>
				{open ? b.evoHideIndex : b.evoShowIndex(totalCount)}
			</button>

			{open && (
				<div className="evo-index-body">
					{loading && <p className="bd-empty-bar">{b.evoLoadingIndex}</p>}
					{error && <p className="error-note">{error}</p>}
					{!loading && !error && (
						<>
							{shardCount > 1 && (
								<div className="evo-pager">
									<span className="bd-num">{b.evoShardLabel(shard, shardCount)}</span>
									<div className="evo-pager-btns">
										{Array.from({ length: shardCount }, (_, idx) => (
											<button
												key={idx}
												type="button"
												className={`ops-tab-btn ${shard === idx ? 'active' : ''}`}
												onClick={() => {
													setShard(idx);
													setPage(0);
												}}
											>
												#{idx + 1}
											</button>
										))}
									</div>
								</div>
							)}
							<div className="db-table-wrap">
								<table className="db-table">
									<thead>
										<tr>
											<th aria-sort={sortDir('task_id')}>
												<button type="button" className="evo-sort-btn" onClick={() => toggleSort('task_id')}>
													<span>{b.evoColTask}</span>
													{sortMark('task_id')}
												</button>
											</th>
											<th>{b.evoColRev}</th>
											<th aria-sort={sortDir('status')}>
												<button type="button" className="evo-sort-btn" onClick={() => toggleSort('status')}>
													<span>{b.evoColStatus}</span>
													{sortMark('status')}
												</button>
											</th>
											<th aria-sort={sortDir('activated_at')}>
												<button type="button" className="evo-sort-btn" onClick={() => toggleSort('activated_at')}>
													<span>{b.evoColActivated}</span>
													{sortMark('activated_at')}
												</button>
											</th>
											<th>{b.evoColGraduated}</th>
											<th className="num" aria-sort={sortDir('survival_days')}>
												<button type="button" className="evo-sort-btn" onClick={() => toggleSort('survival_days')}>
													<span>{b.evoColSurvival}</span>
													{sortMark('survival_days')}
												</button>
											</th>
											<th>{b.evoColSolver}</th>
											<th>{b.evoColCategory}</th>
										</tr>
									</thead>
									<tbody>
										{visible.map((r) => (
											<tr key={`${r.catalog_id}:${r.task_id}`}>
												<td>
													<code>{r.task_id}</code>
												</td>
												<td className="bd-num">
													<code>{r.revision_short || '—'}</code>
												</td>
												<td>
													<span className={`ldg-pill evo-pill-${r.status}`}>{b.evoStatus[r.status] || r.status}</span>
												</td>
												<td className="bd-num">{shortDate(r.activated_at)}</td>
												<td className="bd-num">{shortDate(r.graduated_at)}</td>
												<td className="num bd-num">{b.evoDays(r.survival_days)}</td>
												<td className="bd-num">{r.first_solver ? <code>{r.first_solver}</code> : '—'}</td>
												<td className="bd-num" title={r.failure_category || undefined}>
													{humanizeTag(r.failure_category, lang)}
												</td>
											</tr>
										))}
									</tbody>
								</table>
							</div>
							{totalPages > 1 && (
								<div className="evo-pager">
									<span className="bd-num">{b.evoPageInfo(clampedPage + 1, totalPages, rows.length)}</span>
									<div className="evo-pager-btns">
										<button
											type="button"
											className="db-ctrl-btn"
											disabled={clampedPage <= 0}
											onClick={() => setPage((p) => Math.max(0, p - 1))}
										>
											{b.evoPrev}
										</button>
										<button
											type="button"
											className="db-ctrl-btn"
											disabled={clampedPage >= totalPages - 1}
											onClick={() => setPage((p) => Math.min(totalPages - 1, p + 1))}
										>
											{b.evoNext}
										</button>
									</div>
								</div>
							)}
						</>
					)}
				</div>
			)}
		</div>
	);
}

export function EvolutionPanel({
	boot,
	id,
	evolution,
	sotaPublished,
	lang,
	loading,
}: {
	boot: PageBootstrap;
	id: string;
	evolution: EvolutionBlock | null;
	sotaPublished: boolean;
	lang: Lang;
	loading: boolean;
}) {
	const b = ui[lang].bench;
	const base = boot.baseUrl.endsWith('/') ? boot.baseUrl : `${boot.baseUrl}/`;
	const sopHref = `${base}${lang === 'en' ? 'en/' : ''}arch/sota-fail-sop/`;

	const inlineRows = evolution?.tasks_inline ?? null;
	const km = evolution?.km ?? null;
	const hasTasks = Boolean((inlineRows && inlineRows.length > 0) || evolution?.tasks_file || (km && km.events + km.censored > 0));

	return (
		<section id="evolution" className="bd-section" aria-labelledby="bd-evolution-h">
			<div className="bd-section-head">
				<div>
					<span className="db-eyebrow">{b.nav.evolution}</span>
					<h2 id="bd-evolution-h" className="viz-title">
						{b.evoTitle}
					</h2>
					<p className="viz-sub">{b.evoSub}</p>
				</div>
				{!sotaPublished && <span className="bd-badge">{b.notPublished}</span>}
			</div>

			{loading ? (
				<p className="bd-empty-bar">{b.loading}</p>
			) : !sotaPublished ? (
				<div className="evo-unpublished">
					<strong>{b.evoUnpublishedTitle}</strong>
					<p>{b.evoUnpublishedBody}</p>
					<a href={sopHref} className="evo-sop-link">
						{b.evoSopLink}
					</a>
				</div>
			) : !hasTasks ? (
				<p className="bd-empty-bar">{b.evoEmpty}</p>
			) : (
				<div className="evo-body">
					{inlineRows && inlineRows.length > 0 && <SotaTileGrid rows={inlineRows} lang={lang} />}
					{inlineRows && inlineRows.length > 0 && inlineRows.length <= 60 && <SurvivalLanes rows={inlineRows} lang={lang} />}
					{km && <KmCurve km={km} lang={lang} />}
					<TaskIndexTable
						boot={boot}
						id={id}
						inlineRows={inlineRows}
						hasRemoteFile={Boolean(evolution?.tasks_file)}
						lang={lang}
					/>
				</div>
			)}
		</section>
	);
}
