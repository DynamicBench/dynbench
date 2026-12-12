// Pure (browser + build) derivations for the WebUI v6 task-first surfaces. Every function accepts both the slim
// `dynbench-benchmark-detail/v3` payload (which ships `kpis`, `status_pill`, `featured_tasks` directly) and the
// legacy v2 payload (derived from `screening`, `outcome_taxonomy`, `evolution.tasks_inline`, `qa_showcase`), so
// the frontend works before and after the backend data plane lands.
import type { Lang } from '../i18n/ui';
import type {
	BenchmarkDetailFeed,
	BenchmarkDetailFeedV2,
	DetailKpis,
	LocalizedText,
	ShowcaseModelOutcome,
	ShowcaseStatus,
	ShowcaseTask,
	SotaShowcaseFeed,
	StatusPillKey,
} from './dataClient';

type AnyDetail = BenchmarkDetailFeed & Partial<BenchmarkDetailFeedV2>;

/** Resolve a `{zh, en}` / plain string to one language (falls back to the other language, then ''). */
export function localText(text: LocalizedText | null | undefined, lang: Lang): string {
	if (!text) return '';
	if (typeof text === 'string') return text;
	return (lang === 'en' ? text.en || text.zh : text.zh || text.en) || '';
}

/** Canonical showcase key `<catalog_id>/<task_id>` (matches `results/sota` canonical keys). */
export function taskKey(catalogId: string, taskId: string): string {
	return `${catalogId}/${taskId}`;
}

const STATUS_RANK: Record<string, number> = { active: 0, candidate_verified: 1, graduated: 2, disputed: 3, retired: 4 };
export const statusRank = (s: string) => STATUS_RANK[s] ?? 9;

/** Task id without the redundant `<family>:` / `<catalog>:` prefix (full id stays in the title / drawer). */
export function shortTaskId(task: Pick<ShowcaseTask, 'task_id' | 'family_id' | 'catalog_id'>): string {
	let id = task.task_id;
	for (const prefix of [`${task.catalog_id}:`, `${task.family_id}:`]) {
		if (id.startsWith(prefix) && id.length > prefix.length) {
			id = id.slice(prefix.length);
			break;
		}
	}
	return /^\d+$/.test(id) ? `#${id}` : id;
}

/** Panel models that failed (passed === 0 with at least one attempt). */
export function failedModels(models: ShowcaseModelOutcome[] | null | undefined): number {
	return (models ?? []).filter((m) => m.attempts > 0 && m.passed === 0).length;
}

/** Featured SOTA-Fail rows of one benchmark: v3 `featured_tasks`, else derived from v2 evolution + notable tasks. */
export function featuredFromDetail(detail: AnyDetail | null | undefined): ShowcaseTask[] {
	if (!detail) return [];
	if (Array.isArray(detail.featured_tasks)) {
		return detail.featured_tasks.map((t) => ({ ...t, family_id: t.family_id || detail.id }));
	}
	const familyId = detail.id;
	const name = detail.name_i18n?.zh || detail.name || familyId;
	const license = detail.identity
		? { spdx: detail.identity.license ?? null, class: detail.identity.license_class ?? null, preview: false }
		: null;
	const upstreamUrl = detail.identity?.upstream?.url ?? detail.upstream ?? null;
	const notable = new Map((detail.qa_showcase?.notable_tasks ?? []).map((n) => [n.task_id, n]));
	const rows = new Map<string, ShowcaseTask>();
	for (const r of detail.evolution?.tasks_inline ?? []) {
		const n = notable.get(r.task_id);
		rows.set(r.task_id, {
			key: taskKey(r.catalog_id, r.task_id),
			family_id: familyId,
			catalog_id: r.catalog_id,
			task_id: r.task_id,
			revision_short: r.revision_short,
			status: r.status,
			review_state: r.status === 'disputed' ? 'disputed' : 'signed_off',
			area: detail.area ?? null,
			failure_mode: n?.bucket === 'defect' ? 'task_defect' : r.failure_category ?? null,
			diagnosis: n?.diagnosis ? n.diagnosis : null,
			models: null,
			audit: {
				activated_at: r.activated_at,
				graduated_at: r.graduated_at,
				first_solver: r.first_solver,
				errata_id: n?.errata_id ?? null,
			},
			license,
			upstream: { url: upstreamUrl },
			benchmark_name: name,
		});
	}
	for (const n of notable.values()) {
		if (rows.has(n.task_id)) continue;
		if (n.bucket !== 'capability' && n.bucket !== 'defect') continue;
		const status = n.status === 'disputed' || n.bucket === 'defect' ? 'disputed' : n.status || 'active';
		rows.set(n.task_id, {
			key: taskKey(n.catalog_id, n.task_id),
			family_id: familyId,
			catalog_id: n.catalog_id,
			task_id: n.task_id,
			status,
			review_state: status === 'disputed' ? 'disputed' : null,
			area: detail.area ?? null,
			failure_mode: n.bucket === 'defect' ? 'task_defect' : 'capability',
			diagnosis: n.diagnosis || null,
			audit: { first_solver: n.first_solver, errata_id: n.errata_id ?? null },
			license,
			upstream: { url: upstreamUrl },
			benchmark_name: name,
		});
	}
	return [...rows.values()].sort((a, b) => statusRank(a.status) - statusRank(b.status) || a.task_id.localeCompare(b.task_id));
}

/** ≤ 4 KPIs of one benchmark: v3 `kpis`, else derived from v2 screening / outcome taxonomy / ledger. */
export function kpisFromDetail(detail: AnyDetail | null | undefined): DetailKpis | null {
	if (!detail) return null;
	if (detail.kpis) return detail.kpis;
	const sc = detail.screening;
	const ot = detail.outcome_taxonomy;
	const perModel = sc?.coverage?.per_model ?? [];
	let best: DetailKpis['best'] = null;
	for (const m of perModel) {
		if (!m.tasks) continue;
		const rate = m.passed / m.tasks;
		// Prefer the best-rated model that saw a meaningful slice (n >= 10) so a 2/2 smoke run never headlines.
		const meaningful = m.tasks >= Math.min(10, Math.max(...perModel.map((x) => x.tasks)));
		if (!meaningful) continue;
		if (!best || rate > (best.rate ?? 0) || (rate === best.rate && m.tasks > best.n)) {
			best = { model: m.model, passed: m.passed, n: m.tasks, rate, ci95: null };
		}
	}
	if (best && sc?.coverage?.best_rate != null && Math.abs((best.rate ?? 0) - sc.coverage.best_rate) < 1e-3) {
		best.ci95 = sc.coverage.best_ci95 ?? null;
	}
	const featured = featuredFromDetail(detail);
	const count = (s: ShowcaseStatus) => featured.filter((t) => t.status === s).length;
	return {
		tasks: detail.tasks ?? sc?.tasks_total ?? null,
		best,
		sota: {
			active: Math.max(sc?.sota_open ?? 0, count('active'), ot?.unsolved_capability?.active ?? 0),
			candidate: Math.max(count('candidate_verified'), ot?.unsolved_capability?.pending_review ?? 0),
			disputed: Math.max(count('disputed'), ot?.unsolved_task_defect?.disputed ?? 0),
			graduated: Math.max(sc?.sota_graduated ?? 0, count('graduated')),
		},
		errata: detail.ledger?.errata?.length ?? ot?.unsolved_task_defect?.errata_count ?? 0,
		accel: detail.ledger?.acceleration?.length ?? 0,
	};
}

/** One calm status word for the hero pill and the overview table. */
export function statusPillKey(detail: AnyDetail | null | undefined, kpis: DetailKpis | null): StatusPillKey {
	if (!detail) return 'tracked';
	if (detail.status_pill?.key) return detail.status_pill.key;
	if (detail.stage !== 'onboarded') return 'tracked';
	if (kpis && kpis.sota.active + kpis.sota.graduated > 0) return 'sota_fail';
	const st = detail.lifecycle?.stages;
	if (st?.audited?.reached) return 'audited';
	if (st?.evaluated?.reached) return 'evaluated';
	return 'onboarded';
}

/** Aggregate per-benchmark featured rows into a showcase feed (client fallback before `sota-fail/index.json` ships). */
export function showcaseFromDetails(details: AnyDetail[]): SotaShowcaseFeed {
	const tasks = details.flatMap((d) => featuredFromDetail(d));
	const counts: Partial<Record<ShowcaseStatus, number>> = {};
	for (const t of tasks) counts[t.status as ShowcaseStatus] = (counts[t.status as ShowcaseStatus] ?? 0) + 1;
	return {
		schema: 'dynbench-sota-fail-showcase/v1',
		generated_at: details.map((d) => d.provenance?.generated_at ?? '').sort().pop() || null,
		panel: null,
		counts,
		facets: {
			benchmarks: details.map((d) => ({ id: d.id, name: d.name_i18n?.zh || d.name, n: featuredFromDetail(d).length })),
		},
		tasks,
		derived: true,
	};
}

/** Counts by status, preferring the feed's own counts but never under-reporting what is actually listed. */
export function showcaseCounts(feed: SotaShowcaseFeed | null): Record<ShowcaseStatus, number> {
	const out: Record<ShowcaseStatus, number> = { active: 0, candidate_verified: 0, graduated: 0, disputed: 0, retired: 0 };
	for (const t of feed?.tasks ?? []) if (t.status in out) out[t.status as ShowcaseStatus] += 1;
	for (const [k, v] of Object.entries(feed?.counts ?? {})) if (k in out && typeof v === 'number') out[k as ShowcaseStatus] = Math.max(out[k as ShowcaseStatus], v);
	return out;
}

/** `dynbench data pull … && dynbench console --task …` for one task (feed value wins when present). */
export function consoleCommand(task: ShowcaseTask): string {
	return task.console || `dynbench data pull --select ${task.catalog_id} && dynbench console --task ${task.key}`;
}

/** Permissive SPDX allowlist used only to pick the lock glyph (content itself is still pointer-only under D2A). */
export function isPermissive(task: ShowcaseTask): boolean {
	return task.license?.class === 'permissive';
}
