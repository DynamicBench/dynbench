import { ui, type Lang } from '../../i18n/ui';
import { numberFmt } from '../data';
import { LIFECYCLE_ORDER, SOTA_STAGES, type LifecycleStageId, type StageCell } from '../dataClient';
import { shortDate } from '../format';

type NodeState = 'on' | 'off' | 'skip' | 'unpublished';

function nodeState(stage: LifecycleStageId, cell: StageCell | undefined, sotaPublished: boolean): NodeState {
	if (cell?.reached) return 'on';
	if (stage === 'optimized') return 'skip';
	if (!sotaPublished && SOTA_STAGES.has(stage)) return 'unpublished';
	return 'off';
}

/**
 * Six-stage lifecycle as an ordered list: solid slate-blue nodes deepen 01→05, 06 SOTA-Fail is the brand rose,
 * unreached nodes are hollow, a skipped optional stage is a dashed ring. The furthest reached node carries
 * aria-current="step". Stages 04–06 read "Not yet published" until the public SOTA snapshot exists.
 */
export function LifecycleRail({
	cells,
	lang,
	sotaPublished,
	live = false,
	enhanced = true,
}: {
	cells: Partial<Record<LifecycleStageId, StageCell>> | null;
	lang: Lang;
	sotaPublished: boolean;
	/** Data comes from the `dynbench console` live API. */
	live?: boolean;
	/** After hydration: add per-stage criteria tooltips and the footnote (kept out of the pre-rendered HTML). */
	enhanced?: boolean;
}) {
	const b = ui[lang].bench;
	const states = LIFECYCLE_ORDER.map((stage) => nodeState(stage, cells?.[stage], sotaPublished));
	const furthest = states.lastIndexOf('on');
	const reached = states.filter((s) => s === 'on').length;

	return (
		<section className="bd-section bd-lifecycle" id="lifecycle" aria-labelledby="bd-lifecycle-title">
			<div className="bd-section-head">
				<div>
					<h2 id="bd-lifecycle-title" className="viz-title">
						{b.lifecycleTitle}
					</h2>
					{enhanced && <p className="viz-sub">{b.lifecycleSub}</p>}
				</div>
				<span className="bd-count">
					{live && <span className="bd-badge bd-live">{b.live}</span>}
					{b.lifecycleProgress(reached, LIFECYCLE_ORDER.length)}
				</span>
			</div>
			<ol className="lc-track">
				{LIFECYCLE_ORDER.map((stage, i) => {
					const cell = cells?.[stage];
					const state = states[i];
					const tasks = cell?.reached && cell.tasks ? b.tasks(numberFmt(cell.tasks, lang)) : null;
					const status =
						state === 'on'
							? cell?.at
								? shortDate(cell.at)
								: b.reached
							: state === 'skip'
								? b.skipped
								: state === 'unpublished'
									? b.notPublished
									: b.notReached;
					return (
						<li
							key={stage}
							className={`lc-node lc-s${i + 1} ${state}`}
							aria-current={i === furthest ? 'step' : undefined}
							title={enhanced ? b.stageHints[stage] : undefined}
						>
							<span className="lc-node-mark" aria-hidden="true">
								{state === 'on' ? '✓' : String(i + 1).padStart(2, '0')}
							</span>
							<span className="lc-node-label">
								{b.stages[stage]}
								{stage === 'optimized' && <em className="lc-optional">{b.optional}</em>}
							</span>
							<span className="lc-node-status">{status}</span>
							{tasks && (
								<span className="lc-node-tasks">
									{tasks}
									{cell?.sub ? ` · ${cell.sub}` : ''}
								</span>
							)}
						</li>
					);
				})}
			</ol>
			{enhanced && !sotaPublished && <p className="bd-footnote">{b.sotaPending}</p>}
		</section>
	);
}
