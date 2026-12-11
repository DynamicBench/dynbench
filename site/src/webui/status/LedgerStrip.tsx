// Compact single-row ledger strip summarizing errata.json (grader/env fixes + upstream defects) and
// acceleration.json (verified equivalence-proven speedups). Clicking acceleration filters the matrix to
// benchmarks that have reached the `optimized` stage.
import { ui, type Lang } from '../../i18n/ui';
import { link, numberFmt } from '../data';
import type { LifecycleStageId, PipelineFeed } from '../dataClient';

function formatSpeedup(x: number, lang: Lang): string {
	const text = x >= 100 ? numberFmt(Math.round(x), lang) : x.toFixed(2).replace(/\.00$/, '');
	return `${text}×`;
}

export function LedgerStrip({
	pipeline,
	lang,
	stageFilter,
	onFilterStage,
}: {
	pipeline: PipelineFeed | null;
	lang: Lang;
	stageFilter: LifecycleStageId | null;
	onFilterStage: (stage: LifecycleStageId | null) => void;
}) {
	const ledger = pipeline?.ledger;
	if (!ledger) return null;
	const o = ui[lang].ops;
	const { errata, acceleration } = ledger;
	const fixes = errata.dynbench_fix + errata.environment;
	const optimizedActive = stageFilter === 'optimized';

	return (
		<div className="ldg-strip" role="region" aria-label={o.ledgerAria}>
			<div className="ldg-group">
				<span className="ldg-tag">{o.ledgerErrata}</span>
				<strong className="ldg-num">{numberFmt(errata.total, lang)}</strong>
				<span className="ldg-detail">
					{o.ledgerFixes(fixes)} · {o.ledgerUpstream(errata.upstream_defect)}
				</span>
				<a className="ldg-link" href={link('roadmap/changelog/', lang)}>
					{o.ledgerChangelog} →
				</a>
			</div>

			<span className="ldg-divider" aria-hidden="true" />

			<div className="ldg-group">
				<span className="ldg-tag">{o.ledgerAccel}</span>
				<strong className="ldg-num">{numberFmt(acceleration.total, lang)}</strong>
				<span className="ldg-detail">
					{acceleration.max_speedup_x !== null && `${o.ledgerMaxSpeedup(formatSpeedup(acceleration.max_speedup_x, lang))} · `}
					{o.ledgerEquivalence}
					{acceleration.global > 0 ? ` · ${o.pipeSubGlobal(acceleration.global)}` : ''}
				</span>
				<button
					type="button"
					className={`ldg-filter-btn${optimizedActive ? ' active' : ''}`}
					aria-pressed={optimizedActive}
					onClick={() => onFilterStage(optimizedActive ? null : 'optimized')}
				>
					{o.ledgerFilterOptimized}
				</button>
			</div>
		</div>
	);
}
