import { Fragment, useEffect, useState } from 'react';
import type { ConsoleData, Run } from './model';
import { ago, Chip, Inline, runTone, Section, stamp, StackBar, tc } from './parts';

function Progress({ r, d }: { r: Run; d: ConsoleData }) {
	const t = tc(d.lang);
	const share = r.planned ? Math.min(1, r.rows / r.planned) : null;
	return (
		<span className="progress">
			<span className={`pbar${share === null ? ' indeterminate' : ''}${r.running ? ' running' : ''}`} role="progressbar" aria-valuemin={0} aria-valuemax={r.planned ?? undefined} aria-valuenow={r.rows} aria-label={t.runs.rows(r.rows, r.planned)}>
				<span style={{ width: share === null ? '100%' : `${share * 100}%` }} />
			</span>
			<span className="pnum">{t.runs.rows(r.rows, r.planned)}</span>
		</span>
	);
}

export function Runs({ d, now, focus, clearFocus }: { d: ConsoleData; now: number; focus: string | null; clearFocus: () => void }) {
	const t = tc(d.lang);
	const [open, setOpen] = useState<Set<string>>(new Set());
	useEffect(() => {
		if (!focus) return;
		setOpen((o) => new Set([...o, focus]));
		clearFocus();
	}, [focus, clearFocus]);
	const flip = (id: string) =>
		setOpen((o) => {
			const next = new Set(o);
			if (!next.delete(id)) next.add(id);
			return next;
		});

	if (!d.live)
		return (
			<Section id="c-runs" title={t.runs.title}>
				<div className="panel empty-panel">
					<p>
						<Inline text={t.runs.staticNote} />
					</p>
				</div>
			</Section>
		);

	return (
		<Section id="c-runs" title={t.runs.title} note={t.runs.note}>
			{d.runs.length > 0 && (
				// Narrow panes: one card per run instead of the table (CSS picks one).
				<ul className="run-cards">
					{d.runs.map((r) => (
						<li key={r.id} className={r.running ? 'live-row' : ''}>
							<div className="rc-top">
								<code>{r.id}</code>
								<Chip tone={runTone(r.state)} dot={r.running}>
									{t.runs.states[r.state] ?? r.state}
								</Chip>
							</div>
							<Progress r={r} d={d} />
							<span className="result">
								<StackBar
									parts={[
										{ value: r.passed, tone: 'ok', label: t.runs.passed },
										{ value: r.failed, tone: 'bad', label: t.runs.failed },
										{ value: r.unscored, tone: 'muted', label: t.runs.unscored },
									]}
								/>
								<span className="result-nums">
									<span title={t.runs.passed}>✓ {r.passed}</span>
									<span title={t.runs.failed}>✗ {r.failed}</span>
									{r.unscored > 0 && <span title={t.runs.unscored}>? {r.unscored}</span>}
									{r.cache_hits > 0 && (
										<span>
											{t.runs.col.cache} {r.cache_hits}
										</span>
									)}
								</span>
							</span>
							<p className="rc-meta muted">
								{t.runs.sources[r.source] ?? r.source} · {r.models.join(', ') || '—'} · {ago(r.updated_at, now, t)}
							</p>
						</li>
					))}
				</ul>
			)}
			{d.runs.length === 0 ? (
				<p className="empty-note">{t.runs.none}</p>
			) : (
				<div className="table-wrap runs-table">
					<table className="runs">
						<thead>
							<tr>
								<th scope="col">{t.runs.col.run}</th>
								<th scope="col">{t.runs.col.state}</th>
								<th scope="col">{t.runs.col.progress}</th>
								<th scope="col">{t.runs.col.result}</th>
								<th scope="col" className="num">
									{t.runs.col.cache}
								</th>
								<th scope="col">{t.runs.col.models}</th>
								<th scope="col">{t.runs.col.updated}</th>
							</tr>
						</thead>
						<tbody>
							{d.runs.map((r) => {
								const isOpen = open.has(r.id);
								return (
									<Fragment key={r.id}>
										<tr className={r.running ? 'live-row' : ''}>
											<th scope="row">
												<button type="button" className="row-toggle" aria-expanded={isOpen} onClick={() => flip(r.id)}>
													<span className="caret" aria-hidden="true" />
													<span>
														<code>{r.id}</code>
														<span className="sub">
															{t.runs.sources[r.source] ?? r.source} · {r.benchmarks.length} benchmark{r.benchmarks.length === 1 ? '' : 's'}
														</span>
													</span>
												</button>
											</th>
											<td>
												<Chip tone={runTone(r.state)} dot={r.running}>
													{t.runs.states[r.state] ?? r.state}
												</Chip>
											</td>
											<td>
												<Progress r={r} d={d} />
											</td>
											<td>
												<span className="result">
													<StackBar
														parts={[
															{ value: r.passed, tone: 'ok', label: t.runs.passed },
															{ value: r.failed, tone: 'bad', label: t.runs.failed },
															{ value: r.unscored, tone: 'muted', label: t.runs.unscored },
														]}
													/>
													<span className="result-nums">
														<span title={t.runs.passed}>✓ {r.passed}</span>
														<span title={t.runs.failed}>✗ {r.failed}</span>
														{r.unscored > 0 && <span title={t.runs.unscored}>? {r.unscored}</span>}
													</span>
												</span>
											</td>
											<td className="num">{r.cache_hits}</td>
											<td className="wrap">{r.models.join(', ') || '—'}</td>
											<td>
												<time dateTime={r.updated_at ?? undefined} title={stamp(r.updated_at, d.lang)}>
													{ago(r.updated_at, now, t)}
												</time>
											</td>
										</tr>
										{isOpen && (
											<tr className="detail">
												<td colSpan={7}>
													<p className="sub">{t.runs.cells}</p>
													<table className="compact">
														<thead>
															<tr>
																<th scope="col">{t.runs.col.benchmark}</th>
																<th scope="col">{t.runs.col.model}</th>
																<th scope="col" className="num">
																	{t.runs.col.rows}
																</th>
																<th scope="col" className="num">
																	{t.runs.passed}
																</th>
																<th scope="col" className="num">
																	{t.runs.failed}
																</th>
																<th scope="col" className="num">
																	{t.runs.unscored}
																</th>
																<th scope="col" className="num">
																	{t.runs.col.cache}
																</th>
															</tr>
														</thead>
														<tbody>
															{r.cells.map((c) => (
																<tr key={`${c.benchmark}/${c.model}`}>
																	<td>
																		<code>{c.benchmark}</code>
																	</td>
																	<td>{c.model}</td>
																	<td className="num">{c.rows}</td>
																	<td className="num">{c.passed}</td>
																	<td className="num">{c.failed}</td>
																	<td className="num">{c.unscored}</td>
																	<td className="num">{c.cache_hits}</td>
																</tr>
															))}
														</tbody>
													</table>
													<p className="sub">
														{stamp(r.started_at, d.lang)} → {stamp(r.updated_at, d.lang)}
													</p>
												</td>
											</tr>
										)}
									</Fragment>
								);
							})}
						</tbody>
					</table>
				</div>
			)}
		</Section>
	);
}
