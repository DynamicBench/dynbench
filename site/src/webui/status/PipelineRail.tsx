// Six-stage lifecycle pipeline for the /benchmarks/ overview: one column per stage with the count in the
// chosen unit (benchmarks or tasks), the other unit as a mono line, and both scales drawn at once
// (sqrt for benchmark counts, log10(1+n) for task counts, each bar labelled with the exact number).
// Clicking a stage filters the matrix below; the selection lives in the URL (?stage=<id>).
import { ui, type Lang } from '../../i18n/ui';
import { numberFmt } from '../data';
import { LIFECYCLE_ORDER, SOTA_STAGES, type LifecycleStageId, type PipelineFeed, type PipelineStage } from '../dataClient';

export type CountUnit = 'benchmarks' | 'tasks';

function stageSub(stage: PipelineStage, published: boolean, lang: Lang): string {
	const o = ui[lang].ops;
	const sub = stage.sub ?? {};
	if (SOTA_STAGES.has(stage.id) && !published) return ui[lang].bench.notPublished;
	switch (stage.id) {
		case 'onboarded':
			return o.pipeSubOnboarded(sub.families_total ?? 0, sub.onboarded_total ?? 0);
		case 'optimized':
			return sub.global_accel ? o.pipeSubGlobal(sub.global_accel) : o.pipeOptional;
		case 'evaluated':
			return published ? o.pipeSubScreened(sub.screened ?? 0) : o.pipeSubCoverage;
		case 'sota_fail':
			return o.pipeSubSota(sub.open ?? 0, sub.graduated ?? 0);
		default:
			return o.pipeSubEntries(stage.entries);
	}
}

export function PipelineRail({
	pipeline,
	loading = false,
	lang,
	unit,
	onUnit,
	selected,
	onSelect,
}: {
	pipeline: PipelineFeed | null;
	loading?: boolean;
	lang: Lang;
	unit: CountUnit;
	onUnit: (u: CountUnit) => void;
	selected: LifecycleStageId | null;
	onSelect: (s: LifecycleStageId | null) => void;
}) {
	const t = ui[lang];
	const o = t.ops;

	if (loading && !pipeline) {
		return (
			<section className="viz-surface lc-pipeline" aria-labelledby="lc-pipeline-title" aria-busy="true">
				<div className="viz-head-row">
					<div>
						<span className="db-eyebrow">{o.pipeEyebrow}</span>
						<h2 id="lc-pipeline-title" className="viz-title">
							{o.pipeTitle}
						</h2>
						<p className="viz-sub">{o.pipeSub}</p>
					</div>
				</div>
				<div className="lc-rail lc-rail-skel" aria-hidden="true">
					{LIFECYCLE_ORDER.map((id) => (
						<div key={id} className="lc-skel-card">
							<span className="db-skel-bar w-60" />
							<span className="db-skel-bar lg w-45" />
							<span className="db-skel-bar w-80" />
							<span className="db-skel-bar sm w-100" />
						</div>
					))}
				</div>
			</section>
		);
	}

	const published = Boolean(pipeline?.sota_published);
	const byId = new Map((pipeline?.stages ?? []).map((s) => [s.id, s]));
	const stages: PipelineStage[] = LIFECYCLE_ORDER.map((id) => byId.get(id) ?? { id, benchmarks: 0, entries: 0, tasks: 0 });
	const maxBench = Math.max(1, ...stages.map((s) => s.benchmarks));
	const maxTasks = Math.max(1, ...stages.map((s) => s.tasks));
	const benchPct = (n: number) => (n > 0 ? Math.max(3, (Math.sqrt(n) / Math.sqrt(maxBench)) * 100) : 0);
	const taskPct = (n: number) => (n > 0 ? Math.max(3, (Math.log10(1 + n) / Math.log10(1 + maxTasks)) * 100) : 0);

	return (
		<section className="viz-surface lc-pipeline" aria-labelledby="lc-pipeline-title">
			<div className="viz-head-row">
				<div>
					<span className="db-eyebrow">{o.pipeEyebrow}</span>
					<h2 id="lc-pipeline-title" className="viz-title">
						{o.pipeTitle}
					</h2>
					<p className="viz-sub">{o.pipeSub}</p>
				</div>
				<div className="lc-unit" role="group" aria-label={o.pipeUnit}>
					<span className="lc-unit-label">{o.pipeUnit}</span>
					<div className="lb2-sub-tabs">
						{(['benchmarks', 'tasks'] as const).map((u) => (
							<button key={u} type="button" aria-pressed={unit === u} className={`lb2-sub-tab${unit === u ? ' active' : ''}`} onClick={() => onUnit(u)}>
								{u === 'benchmarks' ? o.pipeUnitBench : o.pipeUnitTasks}
							</button>
						))}
					</div>
				</div>
			</div>

			<ol className="lc-rail" data-unit={unit}>
				{stages.map((s, i) => {
					const hidden = SOTA_STAGES.has(s.id) && !published;
					const disabled = hidden || s.benchmarks === 0;
					const active = selected === s.id;
					const primary = unit === 'benchmarks' ? s.benchmarks : s.tasks;
					const pendingCandidates = s.id === 'sota_fail' && published ? s.sub?.pending_candidates ?? 0 : 0;
					const pendingBenches = s.id === 'sota_fail' && published ? s.sub?.pending_benchmarks ?? 0 : 0;
					return (
						<li key={s.id} className={`lc-col lc-s${i + 1}${active ? ' active' : ''}${hidden ? ' unpublished' : ''}`} data-optional={s.optional ? 'true' : undefined}>
							<button
								type="button"
								className="lc-col-btn"
								aria-pressed={active}
								disabled={disabled}
								title={pendingCandidates > 0 ? o.pipePendingTooltip(pendingCandidates, pendingBenches) : t.bench.stageHints[s.id]}
								onClick={() => onSelect(active ? null : s.id)}
							>
								<span className="lc-col-top">
									<span className="lc-idx">{String(i + 1).padStart(2, '0')}</span>
									<span className="lc-name">{t.bench.stages[s.id]}</span>
									{s.optional && <em className="lc-optional">{t.bench.optional}</em>}
								</span>
								<span className="lc-num">{hidden ? '—' : numberFmt(primary, lang)}</span>
								<span className="lc-subline">{stageSub(s, published, lang)}</span>
								{pendingCandidates > 0 && (
									<span className="lc-pending-pill">{o.pipeSubPending(pendingCandidates)}</span>
								)}
								<span className="lc-bar" aria-hidden="true">
									<i style={{ width: `${hidden ? 0 : benchPct(s.benchmarks)}%` }} />
								</span>
								<span className="lc-tasks">{hidden ? '—' : unit === 'benchmarks' ? o.pipeTasks(numberFmt(s.tasks, lang)) : o.pipeBench(numberFmt(s.benchmarks, lang))}</span>
								<span className="lc-bar lc-bar-thin" aria-hidden="true">
									<i style={{ width: `${hidden ? 0 : taskPct(s.tasks)}%` }} />
								</span>
							</button>
						</li>
					);
				})}
			</ol>

			<table className="visually-hidden">
				<caption>{o.pipeTitle}</caption>
				<thead>
					<tr>
						<th>{o.colLifecycle}</th>
						<th>{o.pipeUnitBench}</th>
						<th>{o.pipeUnitTasks}</th>
					</tr>
				</thead>
				<tbody>
					{stages.map((s) => {
						const hidden = SOTA_STAGES.has(s.id) && !published;
						return (
							<tr key={s.id}>
								<th>{t.bench.stages[s.id]}</th>
								<td>{hidden ? t.bench.notPublished : s.benchmarks}</td>
								<td>{hidden ? t.bench.notPublished : s.tasks}</td>
							</tr>
						);
					})}
				</tbody>
			</table>
			<p className="lc-hint">{selected ? o.pipeFiltered(t.bench.stages[selected]) : o.pipeHint}</p>
		</section>
	);
}
