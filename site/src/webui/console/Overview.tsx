import { ui } from '../../i18n/ui';
import { Funnel } from './Funnel';
import type { ConsoleData } from './model';
import { ago, Chip, duration, Kpi, Section, stamp, StackBar, tc, workerTone, runTone } from './parts';

export type Jump = (tab: string, filter?: string) => void;

export function Overview({ d, now, jump }: { d: ConsoleData; now: number; jump: Jump }) {
	const t = tc(d.lang);
	const st = ui[d.lang].status;
	const onboarded = d.counts.onboarded;
	const entriesTotal = d.counts.catalog_entries;
	const certified = d.counts.certified;
	const queue = (key: string) => d.counts.dispatch[key] ?? 0;
	const workers = d.waves.flatMap((w) => w.workers.map((x) => ({ ...x, wave: w.wave })));
	const active = workers.filter((w) => w.state === 'running' || w.state === 'certifying');
	const runningRuns = d.runs.filter((r) => r.running);
	const items = d.plan.stages.flatMap((s) => s.items);
	const planCount = (s: string) => items.filter((i) => i.status === s).length;
	const levels = d.counts.levels;
	const coverage = d.counts.coverage;
	const funnel = d.funnel.map((f) => ({ id: f.stage, label: t.funnelStages[f.stage] ?? d.stages[f.stage] ?? f.stage, count: f.count }));

	return (
		<>
			<div className="kpis">
				<Kpi label={t.kpi.tracked} value={d.counts.total} sub={t.kpi.trackedSub(onboarded)} />
				<Kpi label={t.kpi.entries} value={entriesTotal} sub={t.kpi.entriesSub(certified)}>
					<StackBar parts={[{ value: certified, tone: 'ok', label: st.records.certified }, { value: Math.max(0, entriesTotal - certified), tone: 'muted', label: st.records.none }]} />
				</Kpi>
				<Kpi label={t.kpi.ready} value={queue('ready')} sub={t.kpi.readySub(queue('needs'), queue('research'))} tone="accent" />
				<Kpi label={t.kpi.workers} value={d.live ? active.length : t.none} sub={d.live ? t.kpi.workersSub(workers.length, d.waves.length) : t.kpi.workersStatic} tone={active.length ? 'live' : undefined}>
					{d.live && workers.length > 0 && (
						<StackBar
							parts={['running', 'certifying', 'queued', 'done', 'failed', 'blocked'].map((s) => ({
								value: workers.filter((w) => w.state === s).length,
								tone: workerTone(s),
								label: t.dispatch.states[s],
							}))}
						/>
					)}
				</Kpi>
				<Kpi
					label={t.kpi.runs}
					value={d.live ? d.runs.length : t.none}
					sub={d.live ? t.kpi.runsSub(runningRuns.length, d.runs.reduce((n, r) => n + r.rows, 0)) : t.kpi.workersStatic}
					tone={runningRuns.length ? 'live' : undefined}
				/>
				<Kpi label={t.kpi.plan} value={`${planCount('done')}/${items.length}`} sub={t.kpi.planSub(planCount('partial') + planCount('usable'), planCount('todo'))}>
					<StackBar
						parts={['done', 'usable', 'partial', 'todo'].map((s) => ({
							value: planCount(s),
							tone: s === 'done' ? 'ok' : s === 'usable' ? 'info' : s === 'partial' ? 'warn' : 'muted',
							label: t.plan.status[s],
						}))}
					/>
				</Kpi>
			</div>

			<div className="overview-grid">
				<Section id="c-funnel" title={t.funnel} note={t.funnelNote}>
					<div className="panel funnel-panel">
						<Funnel stages={funnel} label={t.funnel} onSelect={(stage) => jump('benchmarks', stage)} />
						<dl className="mini-stats">
							<div>
								<dt>{t.levels}</dt>
								<dd>
									{levels.map((n, l) => (
										<span key={l} title={st.levelNotes[l]}>
											L{l} {st.levels[l]} <b>{n}</b>
										</span>
									))}
								</dd>
							</div>
							<div>
								<dt>{t.coverage}</dt>
								<dd>
									{['none', 'partial', 'full'].map((c, i) => (
										<span key={c}>
											{st.coverage[c]} <b>{coverage[i] ?? 0}</b>
										</span>
									))}
								</dd>
							</div>
						</dl>
					</div>
				</Section>

				{d.live && (
					<Section id="c-now" title={t.now}>
						<div className="panel">
							{active.length === 0 && runningRuns.length === 0 && <p className="empty-note">{t.nothingRunning}</p>}
							<ul className="now-list">
								{active.map((w) => (
									<li key={`${w.wave}/${w.id}`}>
										<button type="button" className="linkish" onClick={() => jump('dispatch', `${w.wave}/${w.id}`)}>
											<Chip tone={workerTone(w.state)} dot>
												{t.dispatch.states[w.state] ?? w.state}
											</Chip>
											<span className="now-title">{w.id}</span>
											<span className="muted">
												{w.wave} · {duration(w.elapsed_s, t)} · {t.dispatch.turns} {w.turns ?? 0} · {t.dispatch.tools} {w.tool_calls ?? 0}
											</span>
										</button>
										{w.summary && <p className="now-summary clamp-2">{w.summary}</p>}
									</li>
								))}
								{runningRuns.map((r) => (
									<li key={r.id}>
										<button type="button" className="linkish" onClick={() => jump('runs', r.id)}>
											<Chip tone={runTone(r.state)} dot>
												{t.runs.states[r.state]}
											</Chip>
											<span className="now-title">{r.id}</span>
											<span className="muted">
												{t.runs.rows(r.rows, r.planned)} · {t.runs.passed} {r.passed}
											</span>
										</button>
									</li>
								))}
							</ul>
						</div>
					</Section>
				)}
				<Section id="c-activity" title={t.activity}>
					<div className="panel">
						{d.activity.length === 0 ? (
							<p className="empty-note">{t.noActivity}</p>
						) : (
							<ol className="timeline">
								{d.activity.map((e, i) => (
									<li key={i} className={`tl-${e.type}`}>
										<span className="tl-dot" aria-hidden="true" />
										<span className="tl-type">{t.events[e.type] ?? e.type}</span>
										<span className="tl-title">{e.title}</span>
										<span className="tl-ref">
											{e.type === 'commit' ? <code>{e.ref}</code> : e.type === 'certify' ? st.records[e.ref] ?? e.ref : t.dispatch.states[e.ref] ?? t.runs.states[e.ref] ?? e.ref}
										</span>
										<time className="tl-time" dateTime={e.at} title={stamp(e.at, d.lang)}>
											{d.live ? ago(e.at, now, t) : stamp(e.at, d.lang)}
										</time>
									</li>
								))}
							</ol>
						)}
					</div>
				</Section>
			</div>
		</>
	);
}
