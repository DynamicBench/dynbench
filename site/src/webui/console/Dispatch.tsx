import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ui } from '../../i18n/ui';
import { readQueryParam, writeQueryParams } from '../data';
import { api } from './live';
import { WORKER_COLUMNS, type ConsoleData, type Round, type Wave, type Worker } from './model';
import { ago, certifyTone, Chip, Drawer, duration, Inline, Markdown, modelLabel, Section, StackBar, stamp, tc, workerTone } from './parts';

type LogEvent = { type: string; kind: string | null; text: string };
type LogAnswer = { events: LogEvent[]; exists: boolean; bytes: number; updated_at: string | null; log: string };

function WorkerCard({ w, d, now, open }: { w: Worker; d: ConsoleData; now: number; open: (w: Worker) => void }) {
	const t = tc(d.lang);
	const live = w.state === 'running' || w.state === 'certifying';
	const elapsed = live && w.started_at ? (now - Date.parse(w.started_at)) / 1000 : w.elapsed_s;
	return (
		<li>
			<button type="button" className={`kcard worker state-${w.state}${w.stale ? ' stale' : ''}`} onClick={() => open(w)} aria-label={`${w.id} · ${t.dispatch.states[w.state] ?? w.state} · ${t.dispatch.openLog}`}>
				<span className="kcard-top">
					<span className="kcard-title">{w.benchmark ?? w.id}</span>
					<Chip tone={w.kind === 'benchmark' ? 'muted' : w.kind === 'research' ? 'info' : 'accent'}>{t.dispatch.kinds[w.kind] ?? w.kind}</Chip>
				</span>
				{(w.final_id || w.id !== w.benchmark) && <code className="kcard-id">{w.final_id ?? w.id}</code>}
				<span className="kcard-meta">
					<span className="model-tag" title={w.model ?? ''}>
						{modelLabel(w.model)}
					</span>
					<span className="muted">{w.agent ?? '—'}</span>
				</span>
				<span className="kcard-stats">
					<span title={t.dispatch.elapsed}>
						<span aria-hidden="true">⏱</span> {duration(elapsed === null ? null : Math.round(elapsed), t)}
					</span>
					<span>
						{t.dispatch.turns} <b>{w.turns ?? 0}</b>
					</span>
					<span>
						{t.dispatch.tools} <b>{w.tool_calls ?? 0}</b>
					</span>
					{w.continues !== null && w.continues !== undefined && (
						<span title={t.dispatch.continuesTitle(w.continues)}>
							{t.dispatch.continues} <b>{w.continues}</b>
						</span>
					)}
				</span>
				{w.summary && (
					<span className="kcard-summary">
						<span className="clamp-3">{w.summary}</span>
					</span>
				)}
				<span className="kcard-meta">
					{w.certify?.result && (
						<Chip tone={certifyTone(w.certify.result)}>
							{t.dispatch.certify} {w.certify.result}
						</Chip>
					)}
					{w.gate?.result && (
						<Chip tone={w.gate.result === 'ok' ? 'ok' : 'bad'}>
							{t.dispatch.gate} {w.gate.result}
						</Chip>
					)}
					{w.commits.length > 0 && <Chip>{t.dispatch.commits(w.commits.length)}</Chip>}
					{w.exit_code !== null && w.exit_code !== undefined && w.exit_code !== 0 && <Chip tone="bad">exit {w.exit_code}</Chip>}
					{w.alive === false && <Chip tone="warn">{t.dispatch.dead}</Chip>}
					{w.stale && (
						<Chip tone="warn" title={t.dispatch.stale}>
							⚠ {t.dispatch.stale}
						</Chip>
					)}
				</span>
				{w.harvested && (
					<span className="kcard-harvest" title={w.harvested.log.join('\n')}>
						<Chip tone="ok">✓ {t.dispatch.harvested}</Chip> <span className="clamp-2">{w.harvested.action}</span>
					</span>
				)}
				{w.blocked_on && (
					<span className="kcard-blocked">
						{t.dispatch.blockedOn}
						{w.blocked_on}
					</span>
				)}
				<span className="kcard-foot muted">{ago(w.updated_at, now, t)}</span>
			</button>
		</li>
	);
}

const GROUP_ORDER = ['running', 'certifying', 'blocked', 'failed', 'queued', 'done'];
const GROUP_OPEN = new Set(['running', 'certifying', 'blocked', 'failed']);

/** Narrow panes: workers as a list grouped by state; active and problem groups open, queued and done collapsed. */
function WorkerGroups({ wave, d, now, open }: { wave: Wave; d: ConsoleData; now: number; open: (w: Worker) => void }) {
	const t = tc(d.lang);
	const states = [...GROUP_ORDER, ...new Set(wave.workers.map((w) => w.state).filter((s) => !GROUP_ORDER.includes(s)))];
	return (
		<div className="worker-groups">
			{states
				.filter((s) => wave.workers.some((w) => w.state === s))
				.map((s) => {
					const list = wave.workers.filter((w) => w.state === s);
					return (
						<details key={s} className={`wgroup wg-${s}`} open={GROUP_OPEN.has(s)}>
							<summary>
								<Chip tone={workerTone(s)} dot={s === 'running'}>
									{t.dispatch.states[s] ?? s}
								</Chip>
								<span className="count">{list.length}</span>
							</summary>
							<ul className="wlist">
								{list.map((w) => {
									const live = w.state === 'running' || w.state === 'certifying';
									const elapsed = live && w.started_at ? (now - Date.parse(w.started_at)) / 1000 : w.elapsed_s;
									const line = (w.summary || w.blocked_on || w.harvested?.action || '').split('\n').filter(Boolean).pop();
									return (
										<li key={w.id}>
											<button type="button" className={`wrow state-${w.state}`} onClick={() => open(w)} aria-label={`${w.id} · ${t.dispatch.states[w.state] ?? w.state} · ${t.dispatch.openLog}`}>
												<span className="wrow-top">
													<span className="wrow-name">{w.benchmark ?? w.id}</span>
													<span className="model-tag" title={w.model ?? ''}>
														{modelLabel(w.model)}
													</span>
												</span>
												<span className="wrow-stats">
													<span>⏱ {duration(elapsed === null ? null : Math.round(elapsed), t)}</span>
													{w.continues !== null && w.continues !== undefined && (
														<span title={t.dispatch.continuesTitle(w.continues)}>
															{t.dispatch.continues} <b>{w.continues}</b>
														</span>
													)}
													<span>
														{t.dispatch.tools} <b>{w.tool_calls ?? 0}</b>
													</span>
													{w.harvested && <Chip tone="ok">✓ {t.dispatch.harvested}</Chip>}
													{w.certify?.result && <Chip tone={certifyTone(w.certify.result)}>{w.certify.result}</Chip>}
												</span>
												{line && <span className="wrow-line">{line}</span>}
											</button>
										</li>
									);
								})}
							</ul>
						</details>
					);
				})}
		</div>
	);
}

/** One line above the worker kanban: workers by state as a stacked bar, then sessions, turns, tool calls, time. */
function WaveSummary({ wave, d, now }: { wave: Wave; d: ConsoleData; now: number }) {
	const t = tc(d.lang);
	const tt = t.dispatch.totals;
	const states = [...WORKER_COLUMNS, ...new Set(wave.workers.map((w) => w.state).filter((s) => !WORKER_COLUMNS.includes(s)))];
	// Elapsed of running workers keeps growing between polls.
	const elapsed = wave.workers.reduce((n, w) => n + ((w.state === 'running' || w.state === 'certifying') && w.started_at ? (now - Date.parse(w.started_at)) / 1000 : (w.elapsed_s ?? 0)), 0);
	const tot = wave.totals;
	const models = Object.entries(
		wave.workers.reduce<Record<string, number>>((m, w) => (w.model ? { ...m, [w.model]: (m[w.model] ?? 0) + 1 } : m), {}),
	).sort((a, b) => b[1] - a[1]);
	const stats: [string, string | number][] = [
		[tt.workers, wave.workers.length],
		[tt.sessions, tot?.sessions ?? '—'],
		[tt.continues, tot?.continues ?? '—'],
		[tt.turns, tot?.turns ?? wave.workers.reduce((n, w) => n + (w.turns ?? 0), 0)],
		[tt.tools, tot?.tool_calls ?? wave.workers.reduce((n, w) => n + (w.tool_calls ?? 0), 0)],
		[tt.commits, tot?.commits ?? '—'],
		[tt.elapsed, duration(Math.round(elapsed), t)],
	];
	return (
		<div className="panel wave-summary" role="group" aria-label={t.dispatch.summary}>
			<div className="ws-bar">
				<StackBar parts={states.map((s) => ({ value: wave.workers.filter((w) => w.state === s).length, tone: workerTone(s), label: t.dispatch.states[s] ?? s }))} />
				<span className="ws-chips">
					{states
						.filter((s) => wave.workers.some((w) => w.state === s))
						.map((s) => (
							<Chip key={s} tone={workerTone(s)} dot={s === 'running'}>
								{t.dispatch.states[s] ?? s} {wave.workers.filter((w) => w.state === s).length}
							</Chip>
						))}
				</span>
			</div>
			{models.length > 0 && (
				<p className="ws-models">
					<span className="muted">{t.dispatch.models}</span>
					{models.map(([id, n]) => (
						<span key={id} className="model-tag" title={id}>
							{modelLabel(id)} <b>{n}</b>
						</span>
					))}
				</p>
			)}
			<dl className="ws-stats">
				{stats.map(([k, v]) => (
					<div key={k}>
						<dt>{k}</dt>
						<dd>{v}</dd>
					</div>
				))}
			</dl>
		</div>
	);
}

/** harvest.json of a wave: one row per finished worker with the action taken and anything that needs help. */
function Harvest({ wave, d, openReport }: { wave: Wave; d: ConsoleData; openReport: () => void }) {
	const t = tc(d.lang);
	const h = wave.harvest;
	if (!h) return null;
	const help = h.rows.flatMap((r) => r.help_needed.map((x) => ({ id: r.id, text: x })));
	return (
		<Section
			id="c-harvest"
			title={t.dispatch.harvest}
			note={h.at ? t.dispatch.harvestNote(stamp(h.at, d.lang), h.applied) : undefined}
			controls={
				h.has_markdown !== false && (
					<button type="button" className="ghost" onClick={openReport}>
						{t.dispatch.harvestReport}
					</button>
				)
			}
		>
			<div className={`panel help-panel${help.length ? ' has-help' : ''}`}>
				<strong>
					{t.dispatch.helpNeeded} {help.length > 0 && <Chip tone="warn">{help.length}</Chip>}
				</strong>
				{help.length ? (
					<ul>
						{help.map((x, i) => (
							<li key={i}>
								<code>{x.id}</code> <Inline text={x.text} />
							</li>
						))}
					</ul>
				) : (
					<p className="muted">{t.dispatch.noHelp}</p>
				)}
			</div>
			{h.rows.length > 0 && (
				<div className="table-wrap">
					<table className="compact harvest">
						<thead>
							<tr>
								<th scope="col">Worker</th>
								<th scope="col">{t.runs.col.state}</th>
								<th scope="col">{t.dispatch.action}</th>
							</tr>
						</thead>
						<tbody>
							{h.rows.map((r) => (
								<tr key={r.id}>
									<td>
										<code>{r.id}</code>
									</td>
									<td>
										<Chip tone={workerTone(r.state ?? '')}>{t.dispatch.states[r.state ?? 'unknown'] ?? r.state}</Chip>
									</td>
									<td className="wrap">
										<Inline text={r.action} />
										{r.log.length > 0 && (
											<ul className="plain sub">
												{r.log.map((l, i) => (
													<li key={i}>· {l}</li>
												))}
											</ul>
										)}
									</td>
								</tr>
							))}
						</tbody>
					</table>
				</div>
			)}
		</Section>
	);
}

/** The worker side panel: live log tail (polled while open) and the hand-back report. */
function WorkerDrawer({ wave, w, d, close }: { wave: Wave; w: Worker; d: ConsoleData; close: () => void }) {
	const t = tc(d.lang);
	const [tab, setTab] = useState<'log' | 'report' | 'notes'>('log');
	const [notes, setNotes] = useState<string | null>(null);
	const [log, setLog] = useState<LogAnswer | null>(null);
	const [report, setReport] = useState<string | null>(null);
	const [error, setError] = useState<string | null>(null);
	const [follow, setFollow] = useState(true);
	const box = useRef<HTMLDivElement>(null);
	const base = `/api/dispatch/${encodeURIComponent(wave.dir)}/${encodeURIComponent(w.id)}`;

	useEffect(() => {
		if (tab !== 'log') return;
		let stopped = false;
		let timer: ReturnType<typeof setTimeout>;
		const load = async () => {
			try {
				const answer = await api<LogAnswer>(`${base}/log?tail=200`);
				if (!stopped) {
					setLog(answer);
					setError(null);
				}
			} catch (e) {
				if (!stopped) setError(String(e));
			}
			if (!stopped) timer = setTimeout(load, 3000);
		};
		load();
		return () => {
			stopped = true;
			clearTimeout(timer);
		};
	}, [base, tab]);
	useEffect(() => {
		if (tab !== 'report' || report !== null) return;
		api<{ markdown: string }>(`${base}/report`)
			.then((r) => setReport(r.markdown))
			.catch(() => setReport(''));
	}, [base, tab, report]);
	useEffect(() => {
		if (tab !== 'notes') return;
		let stopped = false;
		let timer: ReturnType<typeof setTimeout>;
		const load = () =>
			api<{ markdown: string }>(`${base}/notes`)
				.then((r) => !stopped && setNotes(r.markdown))
				.catch(() => !stopped && setNotes(''))
				.finally(() => {
					if (!stopped) timer = setTimeout(load, 10000);
				});
		load();
		return () => {
			stopped = true;
			clearTimeout(timer);
		};
	}, [base, tab]);
	useEffect(() => {
		if (follow && box.current) box.current.scrollTop = box.current.scrollHeight;
	}, [log, follow]);

	return (
		<Drawer
			title={w.benchmark ?? w.id}
			sub={
				<>
					<Chip tone={workerTone(w.state)} dot>
						{t.dispatch.states[w.state] ?? w.state}
					</Chip>{' '}
					{wave.wave} · <code>{w.branch ?? w.id}</code> · {w.agent} · {w.model}
				</>
			}
			onClose={close}
			closeLabel={t.close}
			actions={
				<div className="seg" role="tablist" aria-label={t.dispatch.log}>
					<button type="button" role="tab" aria-selected={tab === 'log'} aria-pressed={tab === 'log'} onClick={() => setTab('log')}>
						{t.dispatch.log}
					</button>
					<button type="button" role="tab" aria-selected={tab === 'report'} aria-pressed={tab === 'report'} onClick={() => setTab('report')} disabled={!w.has_report}>
						{t.dispatch.report}
					</button>
					<button type="button" role="tab" aria-selected={tab === 'notes'} aria-pressed={tab === 'notes'} onClick={() => setTab('notes')} disabled={!w.has_notes}>
						{t.dispatch.notes}
					</button>
				</div>
			}
		>
			{w.summary && (
				<div className="callout">
					<p className="clamp-6">{w.summary}</p>
				</div>
			)}
			{w.errors && w.errors.length > 0 && (
				<div className="callout bad">
					<strong>{t.dispatch.errors}</strong>
					<ul className="plain">
						{w.errors.map((e, i) => (
							<li key={i} className="clamp-3">
								{e}
							</li>
						))}
					</ul>
				</div>
			)}
			{tab === 'notes' ? (
				notes === null ? <p className="muted">{t.dispatch.loading}</p> : <Markdown text={notes || t.dispatch.noNotes} />
			) : tab === 'log' ? (
				<>
					<div className="log-bar">
						<span className="muted">
							{log ? `${log.log} · ${(log.bytes / 1024).toFixed(0)} KB · ${t.dispatch.tail(log.events.length)}` : t.dispatch.loading}
						</span>
						<label className="check">
							<input type="checkbox" checked={follow} onChange={(e) => setFollow(e.target.checked)} /> {t.dispatch.follow}
						</label>
					</div>
					{error && <p className="error-note">{error}</p>}
					<div className="logbox" ref={box} role="log" aria-live="polite" aria-relevant="additions">
						{log && log.events.length === 0 && <p className="muted">{t.dispatch.noLog}</p>}
						{log?.events.map((e, i) => (
							<div key={i} className={`ev ev-${(e.kind ?? e.type).replace(/[^a-z_]/gi, '')} ${e.type.replace(/\./g, '-')}`}>
								<span className="ev-type">{e.kind ?? e.type}</span>
								<span className="ev-text">{e.text}</span>
							</div>
						))}
					</div>
				</>
			) : report === null ? (
				<p className="muted">{t.dispatch.loading}</p>
			) : (
				<Markdown text={report || '—'} />
			)}
		</Drawer>
	);
}

function ReportDrawer({ round, name, d, close }: { round: string; name: string; d: ConsoleData; close: () => void }) {
	const t = tc(d.lang);
	const [text, setText] = useState<string | null>(null);
	useEffect(() => {
		setText(null);
		api<{ markdown: string }>(`/api/dispatch/${encodeURIComponent(round)}/${encodeURIComponent(name)}/report`)
			.then((r) => setText(r.markdown))
			.catch((e) => setText(String(e)));
	}, [round, name]);
	return (
		<Drawer title={name} sub={round} onClose={close} closeLabel={t.close}>
			{text === null ? <p className="muted">{t.dispatch.loading}</p> : <Markdown text={text} />}
		</Drawer>
	);
}

function RoundCard({ r, d, openFile }: { r: Round; d: ConsoleData; openFile: (round: string, name: string) => void }) {
	const t = tc(d.lang);
	const [open, setOpen] = useState(false);
	const onLink = (href: string) => {
		const m = /^([A-Za-z0-9._-]+)\.md$/.exec(href);
		if (m) openFile(r.id, m[1]);
		return true;
	};
	return (
		<article className={open ? 'round expanded' : 'round'}>
			<header>
				<h3>
					<code>{r.id}</code> {r.title !== r.id && <span>{r.title}</span>}
				</h3>
				<span className="muted">{stamp(r.updated_at, d.lang)}</span>
			</header>
			{r.readme && <Markdown text={r.readme.replace(/^#.*\n/, '')} />}
			{r.files.length > 0 && (
				<p className="files">
					<span className="muted">{t.dispatch.files}:</span>
					{r.files.map((f) => (
						<button key={f} type="button" className="file-chip" onClick={() => openFile(r.id, f)}>
							{f}
						</button>
					))}
				</p>
			)}
			{r.summary && (
				<>
					<button type="button" className="more-btn" aria-expanded={open} onClick={() => setOpen(!open)}>
						{open ? `${t.dispatch.hideSummary} ▴` : `${t.dispatch.showSummary} ▾`}
					</button>
					{open && <Markdown text={r.summary.replace(/^#.*\n/, '')} onLink={onLink} />}
				</>
			)}
		</article>
	);
}

/** Static mode, or no wave yet: the queue a dispatcher would hand out, from the tracker. */
function Queue({ d }: { d: ConsoleData }) {
	const t = tc(d.lang);
	const st = ui[d.lang].status.dispatch;
	const items = d.benchmarks.filter((b) => b.stage !== 'onboarded');
	const needs = [...new Set(items.map((b) => b.dispatch).filter((k) => k.startsWith('needs:')))];
	const cols = [
		{ key: 'ready', title: st.ready, list: items.filter((b) => b.dispatch === 'ready') },
		{ key: 'needs', title: st.needsShort, list: items.filter((b) => needs.includes(b.dispatch)) },
		{ key: 'research', title: st.research, list: items.filter((b) => b.dispatch === 'research') },
		{ key: 'unavailable', title: st.unavailable, list: items.filter((b) => b.dispatch === 'unavailable') },
	];
	return (
		<Section id="c-queue" title={t.dispatch.queue} note={<Inline text={t.dispatch.queueNote} />}>
			<div className="kanban cols-4">
				{cols.map((c) => (
					<div className="kcol" key={c.key}>
						<h3 className="kcol-head">
							{c.title} <span className="count">{c.list.length}</span>
						</h3>
						<ul className="kcol-list">
							{c.list
								.sort((a, b) => (a.priority ?? 4) - (b.priority ?? 4) || a.name.localeCompare(b.name))
								.map((b) => (
									<li key={b.id}>
										<div className="kcard static">
											<span className="kcard-top">
												<span className="kcard-title">{b.name}</span>
												{b.priority && <span className="prio">P{b.priority}</span>}
											</span>
											<code className="kcard-id">{b.id}</code>
											<span className="kcard-meta">
												{b.kind && <span className="muted">{b.kind.startsWith('new:') ? `${st.needs}${d.newKinds[b.kind.slice(4)]?.label ?? b.kind.slice(4)}` : b.kind}</span>}
												{b.workers.length > 0 && (
													<Chip tone={workerTone(b.workers[b.workers.length - 1].state)} dot>
														{t.dispatch.states[b.workers[b.workers.length - 1].state]}
													</Chip>
												)}
											</span>
										</div>
									</li>
								))}
						</ul>
					</div>
				))}
			</div>
		</Section>
	);
}

export function Dispatch({ d, now, focus, clearFocus }: { d: ConsoleData; now: number; focus: string | null; clearFocus: () => void }) {
	const t = tc(d.lang);
	const [waveId, setWaveId] = useState<string | null>(() => readQueryParam('wave'));
	const [openId, setOpenId] = useState<{ wave: string; id: string } | null>(null);
	const [file, setFile] = useState<{ round: string; name: string } | null>(null);
	const wave = d.waves.find((w) => w.dir === waveId || w.wave === waveId) ?? d.waves[0];

	const selectWave = useCallback((dir: string) => {
		setWaveId(dir);
		writeQueryParams({ wave: dir });
	}, []);

	useEffect(() => {
		if (!focus) return;
		const [wv, id] = focus.split('/');
		const found = d.waves.find((w) => w.wave === wv || w.dir === wv);
		if (found) {
			selectWave(found.dir);
			setOpenId({ wave: found.dir, id });
		}
		clearFocus();
	}, [focus, d.waves, clearFocus, selectWave]);

	const columns = useMemo(() => {
		if (!wave) return [];
		const extra = [...new Set(wave.workers.map((w) => w.state).filter((s) => !WORKER_COLUMNS.includes(s)))];
		return [...WORKER_COLUMNS, ...extra].map((s) => ({ state: s, list: wave.workers.filter((w) => w.state === s) }));
	}, [wave]);
	const openWave = openId ? d.waves.find((w) => w.dir === openId.wave) : undefined;
	const openWorker = openWave?.workers.find((w) => w.id === openId?.id);
	const closeWorker = useCallback(() => setOpenId(null), []);
	const closeFile = useCallback(() => setFile(null), []);

	return (
		<>
			{d.live && wave ? (
				<Section
					id="c-wave"
					title={`${t.dispatch.wave} ${wave.wave}`}
					note={
						<>
							{t.dispatch.waveMeta(`${wave.agent ?? '—'}${wave.agent_version ? ` ${wave.agent_version}` : ''}`, wave.model ?? '—', wave.concurrency, wave.base ?? '—')}
							{wave.created_at && ` · ${stamp(wave.created_at, d.lang)}`}
						</>
					}
					controls={
						d.waves.length > 1 && (
							<div className="seg" role="group" aria-label={t.dispatch.wave}>
								{d.waves.map((w) => (
									<button key={w.dir} type="button" aria-pressed={w.dir === wave.dir} onClick={() => selectWave(w.dir)}>
										{w.wave}
									</button>
								))}
							</div>
						)
					}
				>
					<WaveSummary wave={wave} d={d} now={now} />
					<WorkerGroups wave={wave} d={d} now={now} open={(x) => setOpenId({ wave: wave.dir, id: x.id })} />
					<div
						className={`kanban workers cols-${columns.length}`}
						style={{ gridTemplateColumns: columns.map((c) => (c.list.length ? 'minmax(13rem, 1fr)' : 'minmax(6.5rem, 0.4fr)')).join(' ') }}
					>
						{columns.map((c) => (
							<div className={`kcol col-${c.state}`} key={c.state}>
								<h3 className="kcol-head">
									<Chip tone={workerTone(c.state)} dot={c.state === 'running'}>
										{t.dispatch.states[c.state] ?? c.state}
									</Chip>
									<span className="count">{c.list.length}</span>
								</h3>
								<ul className="kcol-list">
									{c.list.map((w) => (
										<WorkerCard key={w.id} w={w} d={d} now={now} open={(x) => setOpenId({ wave: wave.dir, id: x.id })} />
									))}
								</ul>
								{c.list.length === 0 && <p className="kcol-empty">{t.dispatch.empty}</p>}
							</div>
						))}
					</div>
				</Section>
			) : (
				d.live && <p className="empty-note">{t.dispatch.noWaves}</p>
			)}

			{d.live && wave && <Harvest wave={wave} d={d} openReport={() => setFile({ round: wave.dir, name: 'harvest' })} />}

			<Queue d={d} />

			{d.live && d.rounds.length > 0 && (
				<Section id="c-rounds" title={t.dispatch.rounds} note={t.dispatch.roundsNote}>
					<div className="rounds">
						{d.rounds.map((r) => (
							<RoundCard key={r.id} r={r} d={d} openFile={(round, name) => setFile({ round, name })} />
						))}
					</div>
				</Section>
			)}
			{openWave && openWorker && <WorkerDrawer wave={openWave} w={openWorker} d={d} close={closeWorker} />}
			{file && <ReportDrawer round={file.round} name={file.name} d={d} close={closeFile} />}
		</>
	);
}
