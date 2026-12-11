// Shared URL helpers, ordering constants, and types for the dynamic WebUI pages.
// All data is loaded dynamically at runtime via `dataClient.ts` from split JSON feeds
// (`data/*.json` on GitHub Pages, or `/api/*` under `dynbench console`).

import { PREFIX, type Lang } from '../i18n/ui';
import type { OverviewFeed } from './dataClient';

export type { Lang } from '../i18n/ui';
export type Summary = OverviewFeed;

const base = () => import.meta.env.BASE_URL.replace(/\/$/, '');
/** A page of the site in one language (Chinese at the root, English under en/). */
export const link = (path = '', lang: Lang = 'zh') => `${base()}/${PREFIX[lang]}${path}`;
/** A file in public/, the same for every language. */
export const asset = (path: string) => `${base()}/${path}`;
/** Family ids that may become `/benchmarks/<id>/` routes (validated again by site_sync and benchmarkRoutes). */
export const BENCH_ID_RE = /^[a-z0-9][a-z0-9._-]*$/;
/** Shareable per-benchmark detail page of one family. */
export const benchmarkHref = (id: string, lang: Lang = 'zh') => link(`benchmarks/${encodeURIComponent(id)}/`, lang);
export const numberFmt = (n: number, lang: Lang = 'zh') => n.toLocaleString(lang === 'zh' ? 'zh-CN' : 'en-US');

/** Area of a benchmark for grouping: the coarse area site_sync gives entries and tracker items. */
export const AREA_ORDER = ['knowledge', 'reasoning', 'math', 'code', 'instruction', 'factual', 'multimodal', 'long-context', 'swe', 'agent', 'gui', 'office', 'safety'];
export const TIER_ORDER = ['T0', 'T1', 'T2', 'T3', 'S0'] as const;
export type Tier = (typeof TIER_ORDER)[number];
export const ERA_ORDER = ['2026', '2025', 'classic', 'unknown'];
export const eraOf = (year: number | null) => (year === null ? 'unknown' : year >= 2026 ? '2026' : year === 2025 ? '2025' : 'classic');
export const STAGE_ORDER = ['onboarded', 'onboarding', 'released', 'paper', 'found', 'rejected'];
export const LICENSE_ORDER = ['permissive', 'project', 'non-commercial', 'none-declared', 'unknown'];
export const DISPATCH_ORDER = ['done', 'ready', 'needs', 'research', 'unavailable', 'rejected'];

/** Read a URL query parameter safely in the browser (returns null during SSR). */
export function readQueryParam(key: string): string | null {
	if (typeof window === 'undefined') return null;
	return new URLSearchParams(window.location.search).get(key);
}

/** Update URL query params via replaceState without touching the hash or scrolling. */
export function writeQueryParams(updates: Record<string, string | null | undefined>, hash?: string) {
	if (typeof window === 'undefined') return;
	const params = new URLSearchParams(window.location.search);
	for (const [key, val] of Object.entries(updates)) {
		if (val === null || val === undefined || val === '') params.delete(key);
		else params.set(key, val);
	}
	const qs = params.toString();
	const nextHash = hash !== undefined ? hash : window.location.hash;
	const nextUrl = `${window.location.pathname}${qs ? `?${qs}` : ''}${nextHash}`;
	if (nextUrl !== `${window.location.pathname}${window.location.search}${window.location.hash}`) {
		window.history.replaceState(null, '', nextUrl);
	}
}
