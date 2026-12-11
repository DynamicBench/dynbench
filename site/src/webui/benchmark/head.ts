// Pure (browser + build) helpers that turn a detail feed into the compact page-head view. Shared by
// `benchmarkRoutes.ts` (build-time SSR) and `BenchmarkDetailPage` (client refresh from live/static data),
// so the server-rendered header and the hydrated header can never disagree on field derivation.
import type { Lang } from '../../i18n/ui';
import { LIFECYCLE_ORDER, type BenchmarkDetailFeed, type BenchmarkDetailFeedV2, type BenchmarkHead, type LifecycleStageId, type StageCell } from '../dataClient';

const NOTE_MAX = 160;
const BLOCKER_MAX = 120;

export function shortDate(iso?: string | null): string {
	return iso ? iso.slice(0, 10) : '—';
}

export function clipText(text: string, max: number): string {
	const flat = text.replace(/\s+/g, ' ').trim();
	return flat.length > max ? `${flat.slice(0, max - 1).trimEnd()}…` : flat;
}

/** Localized one-line blocker text from the detail `blocker_reason` ({zh,en} of {label,detail} or a string). */
export function blockerText(b: unknown, lang: Lang): string | null {
	if (!b) return null;
	if (typeof b === 'string') return b;
	if (typeof b === 'object') {
		const obj = b as Record<string, unknown>;
		if (obj[lang]) return blockerText(obj[lang], lang);
		const label = typeof obj.label === 'string' ? obj.label : '';
		const detail = typeof obj.detail === 'string' ? obj.detail : '';
		if (label && detail) return `${label} · ${detail}`;
		return detail || label || null;
	}
	return null;
}

/** Blocker line without repeating the note (private benchmarks often reuse the note as the blocker detail). */
function blockerSummary(text: string | null, note: string): string | null {
	if (!text) return null;
	const [label, ...rest] = text.split(' · ');
	const detail = rest.join(' · ');
	if (detail && note && (note.startsWith(detail.slice(0, 24)) || detail.startsWith(note.slice(0, 24)))) return label;
	return clipText(text, BLOCKER_MAX);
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
		note: clipText(note, NOTE_MAX),
		entries: d.entries?.length ?? 0,
		upstream: upstreamUrl || upstream?.revision_short ? { url: upstreamUrl, revision_short: upstream?.revision_short ?? null } : null,
		blocker: blockerSummary(blockerText(d.blocker_reason, lang), note),
		lifecycle: d.lifecycle?.stages ?? null,
		sota_published: d.evolution ? Boolean(d.evolution.published) : sotaPublished,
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
