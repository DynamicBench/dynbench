import { useEffect, useState } from 'react';
import { PLAN_STATUS, type ConsoleData } from './model';
import { Chip, Inline, planTone, Section, StackBar, tc, useNarrow } from './parts';

export function Plan({ d }: { d: ConsoleData }) {
	const t = tc(d.lang);
	const [openOnly, setOpenOnly] = useState(false);
	// Stages are an accordion: all open on wide screens, collapsed on narrow ones until tapped.
	const narrow = useNarrow();
	const [closed, setClosed] = useState<Set<string>>(new Set());
	useEffect(() => setClosed(narrow ? new Set(d.plan.stages.map((s) => s.id)) : new Set()), [narrow, d.plan.stages.length]);
	const flip = (id: string) =>
		setClosed((c) => {
			const next = new Set(c);
			if (!next.delete(id)) next.add(id);
			return next;
		});
	const items = d.plan.stages.flatMap((s) => s.items);
	const done = items.filter((i) => i.status === 'done').length;
	const tones = (counts: Record<string, number>) =>
		PLAN_STATUS.map((s) => ({ value: counts[s] ?? 0, tone: planTone(s), label: t.plan.status[s] }));
	const cl = d.plan.checklist;

	return (
		<>
			<Section
				id="c-plan"
				title={t.plan.title}
				note={t.plan.note}
				controls={
					<label className="check">
						<input type="checkbox" checked={openOnly} onChange={(e) => setOpenOnly(e.target.checked)} /> {t.plan.filter}
					</label>
				}
			>
				<div className="plan-overall panel">
					<strong>{t.plan.overall(done, items.length)}</strong>
					<StackBar parts={tones(Object.fromEntries(PLAN_STATUS.map((s) => [s, items.filter((i) => i.status === s).length])))} />
					<span className="legend-chips">
						{PLAN_STATUS.map((s) => (
							<Chip key={s} tone={planTone(s)}>
								{t.plan.status[s]} {items.filter((i) => i.status === s).length}
							</Chip>
						))}
					</span>
				</div>
				<div className="stages">
					{[...d.plan.stages].sort((a, b) => a.id.localeCompare(b.id)).map((stage) => {
						const shown = openOnly ? stage.items.filter((i) => i.status !== 'done' && i.status !== 'skipped') : stage.items;
						const stageDone = stage.counts.done ?? 0;
						return (
							<article className="stage-card panel" key={stage.id}>
								<header>
									<h3>
										<button type="button" className="stage-toggle" aria-expanded={!closed.has(stage.id)} aria-controls={`stage-${stage.id}`} onClick={() => flip(stage.id)}>
											<span className="stage-badge" aria-hidden="true">
												{stage.id}
											</span>
											<span>{t.plan.stage(stage.id, stage.title)}</span>
											<span className="caret" aria-hidden="true" />
										</button>
									</h3>
									<span className="muted">
										{stageDone}/{stage.items.length}
									</span>
								</header>
								<StackBar parts={tones(stage.counts)} />
								<ul className="plan-items" id={`stage-${stage.id}`} hidden={closed.has(stage.id)}>
									{shown.map((item) => (
										<li key={item.id} className={`pi pi-${item.status}`}>
											<Chip tone={planTone(item.status)}>{t.plan.status[item.status] ?? item.status}</Chip>
											<div className="pi-body">
												<p className="pi-title">
													<code className="pi-id">{item.id}</code> <Inline text={item.title} />
												</p>
												{item.note && (
													<p className="pi-note clamp-3">
														<Inline text={item.note} />
													</p>
												)}
												{item.acceptance && (
													<details className="pi-acc">
														<summary>{t.plan.acceptance}</summary>
														<p>
															<Inline text={item.acceptance} />
														</p>
													</details>
												)}
											</div>
										</li>
									))}
								</ul>
							</article>
						);
					})}
				</div>
			</Section>
			<Section id="c-checklist" title={t.plan.checklist} note={t.plan.checklistNote(cl.done, cl.todo)}>
				<div className="panel">
					<ul className="checklist">
						{cl.sections.map((s, i) => (
							<li key={i}>
								<span className="cl-title">
									<span className="muted">{s.group} · </span>
									{s.title}
								</span>
								<StackBar
									parts={[
										{ value: s.done, tone: 'ok', label: t.plan.status.done },
										{ value: s.todo, tone: 'muted', label: t.plan.status.todo },
									]}
								/>
								<span className="cl-num">
									{s.done}/{s.done + s.todo}
								</span>
							</li>
						))}
					</ul>
				</div>
			</Section>
		</>
	);
}
