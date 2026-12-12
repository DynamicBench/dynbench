// Pure (browser + build) helpers that turn a detail feed into the compact page-head view. Shared by
// `benchmarkRoutes.ts` (build-time SSR) and `BenchmarkDetailPage` (client refresh from live/static data),
// so the server-rendered header and the hydrated header can never disagree on field derivation.
import type { Lang } from '../../i18n/ui';
import { LIFECYCLE_ORDER, type BenchmarkDetailFeed, type BenchmarkDetailFeedV2, type BenchmarkHead, type LifecycleStageId, type StageCell } from '../dataClient';
import { clipProse, formatBlocker, shortDate, stripBackticks } from '../format';
import { kpisFromDetail, statusPillKey } from '../showcase';

export { clipProse, formatBlocker as blockerText, shortDate, stripBackticks };

const NOTE_MAX = 360;
const BLOCKER_MAX = 140;

/** Blocker line without repeating the note (private benchmarks often reuse the note as the blocker detail). */
function blockerSummary(text: string | null, note: string): string | null {
	if (!text) return null;
	const [label, ...rest] = text.split(' · ');
	const detail = rest.join(' · ');
	if (detail && note && (note.startsWith(detail.slice(0, 24)) || detail.startsWith(note.slice(0, 24)))) return label;
	return clipProse(text, BLOCKER_MAX);
}

export function headFromDetail(id: string, detail: BenchmarkDetailFeed, lang: Lang, sotaPublished: boolean): BenchmarkHead {
	const d = detail as BenchmarkDetailFeed & Partial<BenchmarkDetailFeedV2>;
	const note = typeof d.note === 'string' ? d.note : d.note?.[lang] || d.note?.zh || d.note?.en || '';
	const upstream = d.identity?.upstream ?? null;
	const upstreamUrl = upstream?.url ?? d.upstream ?? null;
	return {
		id,
		name: d.name_i18n?.[lang] || d.name || id,
		tier: d.identity?.tier || d.plan?.tier || 'T2',
		rung: d.rung || 'researched',
		area: d.area,
		tasks: d.tasks ?? null,
		license: d.identity?.license ?? d.plan?.license ?? null,
		license_class: d.identity?.license_class ?? d.entries?.[0]?.license_class ?? 'unknown',
		pointer_only: d.identity?.pointer_only ?? true,
		note: clipProse(note, NOTE_MAX),
		entries: d.entries?.length ?? 0,
		upstream: upstreamUrl || upstream?.revision_short ? { url: upstreamUrl, revision_short: upstream?.revision_short ?? null } : null,
		blocker: blockerSummary(formatBlocker(d.blocker_reason, lang), note),
		lifecycle: d.lifecycle?.stages ?? null,
		is_onboarded: d.stage === 'onboarded',
		sota_published: d.evolution ? Boolean(d.evolution.published) : sotaPublished,
		...v6Head(d),
	};
}

/** v6 hero fields (KPIs, status word, run command, screening funnel) shared by SSR and client refresh. */
export function v6Head(d: BenchmarkDetailFeed & Partial<BenchmarkDetailFeedV2>): Pick<BenchmarkHead, 'kpis' | 'status' | 'cli_run' | 'funnel'> {
	const kpis = d.stage === 'onboarded' ? kpisFromDetail(d) : null;
	const sc = d.screening;
	const funnel = sc
		? {
				screened: sc.panel_screened ?? sc.scored ?? 0,
				fails: sc.common_fail ?? 0,
				confirmed: (kpis?.sota.active ?? 0) + (kpis?.sota.candidate ?? 0) + (kpis?.sota.graduated ?? 0),
				excluded: sc.excluded ?? 0,
			}
		: null;
	return {
		kpis,
		status: statusPillKey(d, kpis),
		cli_run: d.cli_run ?? d.cli?.run ?? d.run_cmd ?? null,
		funnel,
	};
}

/** Reached stages only (unreached cells are implied), so the SSR island prop stays a few hundred bytes. */
export type CompactLifecycle = Partial<Record<LifecycleStageId, { at: string | null; tasks: number; sub?: string | null }>>;

export function compactLifecycle(cells: Partial<Record<LifecycleStageId, StageCell>> | null | undefined): CompactLifecycle {
	const out: CompactLifecycle = {};
	for (const stage of LIFECYCLE_ORDER) {
		const c = cells?.[stage];
		if (!c?.reached) continue;
		const at = c.at ? c.at.slice(0, 10) : null; // the rail shows dates only
		out[stage] = c.sub ? { at, tasks: c.tasks, sub: c.sub } : { at, tasks: c.tasks };
	}
	return out;
}

export function expandLifecycle(compact: CompactLifecycle): Record<LifecycleStageId, StageCell> {
	const out = {} as Record<LifecycleStageId, StageCell>;
	for (const stage of LIFECYCLE_ORDER) {
		const c = compact[stage];
		out[stage] = c ? { reached: true, at: c.at, tasks: c.tasks, sub: c.sub ?? null } : { reached: false, at: null, tasks: 0 };
		if (stage === 'optimized') out[stage].optional = true;
	}
	return out;
}
