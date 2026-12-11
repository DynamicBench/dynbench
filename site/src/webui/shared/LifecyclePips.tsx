// Six lifecycle dots (onboarded → SOTA-Fail). Monochrome slate-blue progression for stages 01–05 and the
// brand rose for 06; unreached stages are hollow rings and a skipped optional stage is a dashed ring.
// Used by the overview list/tooltip (from the index `lc` mask) and the detail entries table (from StageCells).
import { LIFECYCLE_ORDER, type LifecycleStageId, type StageCell } from '../dataClient';

export type PipState = 'on' | 'off' | 'skip' | 'unpublished';

export function pipStatesFromMask(mask: number | undefined, sotaPublished = true): PipState[] {
	return LIFECYCLE_ORDER.map((stage, i) => pipState(Boolean((mask ?? 0) & (1 << i)), stage, sotaPublished));
}

export function pipStatesFromCells(cells: Partial<Record<LifecycleStageId, StageCell>> | null | undefined, sotaPublished = true): PipState[] {
	return LIFECYCLE_ORDER.map((stage) => pipState(Boolean(cells?.[stage]?.reached), stage, sotaPublished));
}

function pipState(reached: boolean, stage: LifecycleStageId, sotaPublished: boolean): PipState {
	if (reached) return 'on';
	if (stage === 'optimized') return 'skip';
	if (!sotaPublished && (stage === 'audited' || stage === 'archived' || stage === 'sota_fail')) return 'unpublished';
	return 'off';
}

export function LifecyclePips({ states, label, size = 'sm' }: { states: PipState[]; label: string; size?: 'sm' | 'md' }) {
	return (
		<span className={`lc-pips lc-pips-${size}`} role="img" aria-label={label} title={label}>
			{states.map((s, i) => (
				<i key={LIFECYCLE_ORDER[i]} className={`lc-pip lc-s${i + 1} ${s}`} />
			))}
		</span>
	);
}

/** Number of reached stages, for "lifecycle n/6" labels. */
export function reachedCount(states: PipState[]): number {
	return states.filter((s) => s === 'on').length;
}
