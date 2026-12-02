// Unified dynamic data loader for ALL DynBench WebUI pages (Homepage, Benchmarks/Status, Leaderboard, Console).
//
// - Detects whether `dynbench console` live API (`/api/manifest`) is reachable.
// - Live mode: fetches `/api/*` endpoints with ETag / If-None-Match 304 revalidation and polls every 5s.
// - Static mode (GitHub Pages / `astro preview`): fetches `${dataBase}manifest.json` (`cache: 'no-cache'`)
//   and loads only the split feeds required by the current page using `?v=<sha256>` cache-busting.
// - Optional external feed override via `window.__DYNBENCH_DATA_BASE__` or `<meta name="dynbench-data-base">`.

import { useCallback, useEffect, useRef, useState } from 'react';
import type { Lang } from '../i18n/ui';
import type { DiagramData } from './diagrams/data';

export const POLL_MS = 5000;
export type DataMode = 'detecting' | 'live' | 'static' | 'offline';

export interface PageBootstrap {
	lang: Lang;
	baseUrl: string;
	repo: string;
}

export interface ManifestFileMeta {
	path: string;
	sha256?: string;
	bytes?: number;
}

export interface SiteManifest {
	schema: string;
	generated_at: string;
	mode: 'live' | 'static';
	repo: { url: string; branch?: string | null; head?: string | null; dirty?: boolean };
	languages: Lang[];
	counts: {
		benchmarks: number;
		onboarded: number;
		catalog_entries: number;
		certified: number;
		tasks_total: number;
		stages: Record<string, number>;
	};
	files: Record<string, ManifestFileMeta>;
	benchmarks_dir: string;
	benchmarks_version: string;
}

export interface BoardSummaryFeed {
	funnel: { stage: string; count: number }[];
	tracked: number;
	families: number;
	entries: number;
	certified: number;
	levels: number[];
	coverage: number[];
	dispatch: Record<string, number>;
	tiers?: Record<string, number>;
	plan: { done: number; partial: number; todo: number; total: number };
	release: { id: string; title: string; status: string }[];
}

export interface HookAdapter {
	id: string;
	name: string;
	contract: string;
	summary: string;
	count: number;
	benchmarks: string[];
	note?: string;
}

export interface HookLayer {
	id: string;
	step: string;
	title: string;
	hook_point: string;
	summary: string;
	doc_slug: string;
	adapter_count: number;
	covered_families: number;
	adapters: HookAdapter[];
}

export interface ActivityEvent {
	at: string;
	type: string;
	title: string;
	ref: string;
}

export interface RecipeAdapter {
	id: string;
	name: string;
	contract: string;
	summary: string;
}

export interface RecipeSlot {
	id: string;
	step: string;
	title: string;
	hook_point: string;
	doc_slug: string;
	active: boolean;
	adapters: RecipeAdapter[];
}

export interface ShowcaseRecipe {
	id: string;
	name: string;
	tier: string;
	area: string;
	rung: string;
	blocker_reason?: string | null;
	slots: RecipeSlot[];
	run_cmd: string;
	models_summary?: ModelsSummary | null;
	tasks?: number | null;
}

export interface OpsTierConfig {
	id: string;
	prominent: boolean;
	label: string;
	desc: string;
}

export interface OpsRungConfig {
	id: string;
	tone: string;
	label: string;
	desc: string;
}

export interface OpsAreaConfig {
	id: string;
	label: string;
}

export interface OpsConfig {
	tiers: OpsTierConfig[];
	rungs: OpsRungConfig[];
	areas: OpsAreaConfig[];
}

export interface OpsHealth {
	last_coverage_at: string | null;
	last_certified_at: string | null;
	never_scored_count: number;
	never_scored: { id: string; name: string; tier: string; blocker?: string | null }[];
	stale_count: number;
	stale_entries: { id?: string; entry_id?: string; state: string; reasons: string[] }[];
	untracked_count: number;
}

export interface DomainTierCounts {
	total: number;
	active: number;
	blocked: number;
	researched: number;
}

export interface DomainDotGroup {
	id: string;
	label: string;
	t0_active: number;
	t0_blocked: number;
	other_active: number;
	other_tracked: number;
	certified?: number;
	aligned?: number;
	runnable?: number;
	blocked?: number;
	researched?: number;
	total: number;
	by_tier?: Record<string, DomainTierCounts>;
}

export interface TierSummaryRow {
	id: string;
	label: string;
	total: number;
	certified: number;
	aligned: number;
	runnable: number;
	blocked: number;
	researched: number;
}

export interface OverviewFeed {
	schema: string;
	lang: Lang;
	generated_at: string;
	repo: string;
	repo_info?: { url: string; branch?: string | null; head?: string | null; dirty?: boolean } | null;
	counts: Record<string, number | string> & {
		kinds: number;
		catalog_entries: number;
		backbones: number;
		benchmarks: number;
		harnesses: number;
		integrated: number;
		planned: number;
		goals: number;
		releases: number;
		todos: number;
		certified?: number;
		tasks_total?: number;
		tracked?: number;
	};
	rung_labels?: Record<string, string>;
	blocker_labels?: Record<string, string>;
	area_labels?: Record<string, string>;
	tier_summary?: TierSummaryRow[];
	domain_dots?: DomainDotGroup[];
	adapter_recipes?: Record<string, ShowcaseRecipe>;
	rungs?: { all: Record<string, number>; t0: Record<string, number> };
	showcase_recipes?: ShowcaseRecipe[];
	sections: {
		tracks: { title: string; summary: string };
		goals: { title: string; summary: string };
		[k: string]: { title: string; summary: string };
	};
	releases: { id: string; track: string; scope?: string; rule: string; frozen: boolean; page: string }[];
	internalSuites?: { id: string; track: string; scope: string; rule: string; frozen: boolean; page: string }[];
	controls: { ok: number; total: number };
	desktop: { platforms: number };
	sotaFail: { target: number; actual: number; published: boolean };
	evolvingEvents: number;
	candidates: number;
	diagrams: DiagramData;
	board: BoardSummaryFeed;
	stages: Record<string, string>;
	goals: { id: string; title: string; summary: string; diagrams: string[]; done: string[]; todo: string[]; page: string }[];
	status: Record<string, string>;
	benchmarks: { id: string; title: string; items: { id: string; name: string; status: string; tier?: string; tasks: number }[] }[];
	hooks?: HookLayer[];
	activity: ActivityEvent[];
}

export interface ModelsSummary {
	count: number;
	passed: number;
	tasks: number;
}

export interface WorkerRef {
	wave: string;
	id: string;
	state: string;
	certify: string | null;
}

export interface BenchmarkIndexItem {
	id: string;
	name: string;
	rung?: string;
	blocker_reason?: string | null;
	stage: string;
	dispatch: string;
	area: string;
	year: number | null;
	tasks: number | null;
	level: number;
	coverage: string;
	tested: number;
	access: string | null;
	kind: string | null;
	priority: number | null;
	tier?: string;
	license_class: string;
	certified_count: number;
	entry_count: number;
	entry_ids: string[];
	models_summary: ModelsSummary | null;
	note_short?: string;
	workers?: WorkerRef[];
}

export interface BenchmarksIndexFeed {
	schema: string;
	lang: Lang;
	generated_at: string;
	error?: string;
	ops_config?: OpsConfig;
	ops_health?: OpsHealth;
	rungs?: Record<string, string>;
	blockers?: Record<string, string>;
	stages: Record<string, string>;
	tiers?: Record<string, string>;
	access: Record<string, string>;
	new_kinds: Record<string, { label: string; detail: string }>;
	funnel: { stage: string; count: number }[];
	counts: {
		total: number;
		onboarded: number;
		catalog_entries: number;
		certified: number;
		tasks_total: number;
		rungs?: Record<string, number>;
		t0_rungs?: Record<string, number>;
		stages: Record<string, number>;
		tiers?: Record<string, number>;
		levels: number[];
		coverage: number[];
		dispatch: Record<string, number>;
	};
	hooks?: HookLayer[];
	items: BenchmarkIndexItem[];
}

export interface EntryDetail {
	id: string;
	kind: string;
	provenance: string | null;
	area: string | null;
	tasks: number | null;
	state: string;
	reasons: string[];
	level: number;
	coverage: string;
	tested: number;
	tested_models: { model: string; tasks: number; passed: number }[];
	certified_at: string | null;
	models: string[];
	judge: string | null;
	license: string | null;
	license_class: string;
	tracked: boolean;
	smoke?: Record<string, unknown> | null;
	upstream?: string | null;
	revision?: string | null;
	selection?: string | null;
}

export interface BenchmarkDetailFeed {
	schema: string;
	id: string;
	name: string;
	name_i18n?: Record<string, string>;
	rung?: string;
	blocker_reason?: Record<string, string> | null;
	recipe?: { zh: RecipeSlot[]; en: RecipeSlot[] } | null;
	run_cmd?: string | null;
	stage: string;
	dispatch: string;
	area: string;
	tasks: number | null;
	level: number;
	coverage: string;
	tested: number;
	upstream: string | null;
	note: Record<string, string> | string;
	plan: {
		year: number | null;
		access: string | null;
		kind: string | null;
		tier?: string | null;
		priority: number | null;
		reported_by: string[];
		location: string | null;
		license: string | null;
		public_tasks: number | null;
	};
	entries: EntryDetail[];
	workers: WorkerRef[];
}

export interface MatrixCell {
	benchmark: string;
	model: string;
	passed: number;
	failed: number;
	unscored: number;
}

export interface MatrixBlock {
	models: string[];
	benchmarks: string[];
	cells: MatrixCell[];
}

export interface MatrixFeed {
	schema: string;
	generated_at: string;
	coverage: MatrixBlock;
	runs: MatrixBlock;
}

export type TileStatus = 'unsolved' | 'submitted' | 'disputed' | 'verified';

export interface StatusFlowItem {
	id: TileStatus;
	color: string;
	label: string;
}

export interface TaskSubmission {
	id: string;
	submitter: string;
	org: string;
	model: string;
	submitted_at: string;
	evidence_url?: string;
	summary: string;
	status: string;
}

export interface TaskVerification {
	id: string;
	submission_id: string;
	verifier: string;
	verdict: string;
	verified_at: string;
	note: string;
}

export interface IssueTask {
	task_id: string;
	source_benchmark: string;
	area: string;
	title: string;
	status: TileStatus;
	submissions: TaskSubmission[];
	verifications: TaskVerification[];
}

export interface IssueRecord {
	issue_id: string;
	label: string;
	cadence: string;
	published_at?: string;
	protocol_version: string;
	total_tasks: number;
	status_counts: Record<TileStatus, number>;
	by_area: Record<string, number>;
	by_benchmark: Record<string, number>;
	tasks: IssueTask[];
}

export interface CollectionRegistry {
	by_org: { org: string; solved: number; issues: Record<string, number>; models: string[] }[];
	by_submitter: { submitter: string; org: string; solved: number; issues: Record<string, number> }[];
}

export interface CollectionSelectionStats {
	by_area: { area: string; tasks: number }[];
	by_benchmark: { benchmark: string; area: string; tasks: number; verified: number }[];
}

export interface LeaderboardCollection {
	id?: string;
	cadence?: string;
	issues: IssueRecord[];
	status_counts: Record<TileStatus, number>;
	registry: CollectionRegistry;
	selection_stats: CollectionSelectionStats;
}

export interface CrossBenchmarkAreaScore {
	passed: number;
	tasks: number;
	rate: number;
	ci95: [number, number];
}

export interface CrossBenchmarkModel {
	model: string;
	harness?: string;
	benchmarks_count: number;
	areas_covered: number;
	passed: number;
	tasks: number;
	overall_rate: number;
	ci95: [number, number];
	scores: Record<string, CrossBenchmarkAreaScore>;
	benchmark_scores?: Record<string, { passed: number; tasks: number; rate: number }>;
}

export interface BenchmarkDimension {
	id: string;
	label: string;
	area: string;
}

export interface CrossBenchmarkRadar {
	dimensions: { id: string; label: string }[];
	benchmark_dimensions?: BenchmarkDimension[];
	models: CrossBenchmarkModel[];
}

export interface ScalableRankRow {
	rank: number;
	model: string;
	harness: string;
	org: string;
	passed: number;
	tasks: number;
	rate: number;
	ci95: [number, number];
	benchmarks_count: number;
	total_benchmarks: number;
}

export interface LeaderboardFeed {
	schema: string;
	lang: Lang;
	generated_at: string;
	published: boolean;
	entries: unknown[];
	panel: string[];
	target: number;
	candidates: number;
	status_flow?: StatusFlowItem[];
	area_labels?: Record<string, string>;
	collections?: {
		'sota-fail': LeaderboardCollection;
		evolving: LeaderboardCollection;
	};
	cross_benchmark?: CrossBenchmarkRadar;
	demo?: {
		is_demo: boolean;
		'sota-fail': LeaderboardCollection;
		evolving: LeaderboardCollection;
		scalable_ranking?: ScalableRankRow[];
	};
	releases: { id: string; track: string; scope?: string; rule: string; page: string }[];
	stage_e: { id: string; title: string; status: string }[];
}

export interface PlanFeed {
	schema?: string;
	generated_at?: string;
	stages: {
		id: string;
		title: string;
		items: { id: string; title: string; status: string; note: string; acceptance: string }[];
		counts: Record<string, number>;
	}[];
	checklist: { sections: { group: string; title: string; done: number; todo: number }[]; done: number; todo: number };
}

function ensureSlash(url: string): string {
	return url.endsWith('/') ? url : `${url}/`;
}

/** Resolve the base URL for static split JSON feeds (supports window/meta override for external data branches/CDNs). */
export function resolveDataBase(baseUrl: string): string {
	if (typeof window !== 'undefined') {
		const winBase = (window as unknown as { __DYNBENCH_DATA_BASE__?: string }).__DYNBENCH_DATA_BASE__;
		if (winBase && typeof winBase === 'string') return ensureSlash(winBase);
		const meta = document.querySelector('meta[name="dynbench-data-base"]')?.getAttribute('content');
		if (meta && meta.trim()) return ensureSlash(meta.trim());
	}
	return `${ensureSlash(baseUrl || '/DynBench/')}data/`;
}

// Per-URL ETag cache for live mode 304 revalidation.
const etagCache = new Map<string, { etag: string; data: unknown }>();

/** Fetch JSON from a live `/api/*` endpoint with `If-None-Match` 304 support. */
export async function fetchLiveJson<T>(path: string, timeout = 8000): Promise<T> {
	const controller = new AbortController();
	const timer = setTimeout(() => controller.abort(), timeout);
	try {
		const cached = etagCache.get(path);
		const headers: Record<string, string> = { Accept: 'application/json' };
		if (cached?.etag) headers['If-None-Match'] = cached.etag;
		const response = await fetch(path, { signal: controller.signal, cache: 'no-cache', headers });
		if (response.status === 304 && cached) {
			return cached.data as T;
		}
		if (!response.ok) throw new Error(`${path}: HTTP ${response.status}`);
		const type = response.headers.get('content-type') ?? '';
		if (!type.includes('json')) throw new Error(`${path}: not JSON`);
		const data = (await response.json()) as T;
		const etag = response.headers.get('etag');
		if (etag) etagCache.set(path, { etag, data });
		return data;
	} finally {
		clearTimeout(timer);
	}
}

/** Fetch a static JSON file (with optional `no-cache` for manifest.json). */
export async function fetchStaticJson<T>(url: string, cacheMode: RequestCache = 'default', timeout = 10000): Promise<T> {
	const controller = new AbortController();
	const timer = setTimeout(() => controller.abort(), timeout);
	try {
		const response = await fetch(url, { signal: controller.signal, cache: cacheMode, headers: { Accept: 'application/json' } });
		if (!response.ok) throw new Error(`${url}: HTTP ${response.status}`);
		const type = response.headers.get('content-type') ?? '';
		if (!type.includes('json')) throw new Error(`${url}: not JSON`);
		return (await response.json()) as T;
	} finally {
		clearTimeout(timer);
	}
}

type Detection = { mode: 'live' | 'static'; manifest: SiteManifest | null; dataBase: string };
let detectionPromise: Promise<Detection> | null = null;

/** Detect whether `dynbench console` live API is reachable; skips 404 probe on static hosts. */
export function detectDataSource(baseUrl: string): Promise<Detection> {
	if (!detectionPromise) {
		const dataBase = resolveDataBase(baseUrl);
		detectionPromise = (async (): Promise<Detection> => {
			try {
				const shouldProbeLive =
					typeof window !== 'undefined' &&
					(window.location.hostname === 'localhost' || window.location.hostname === '127.0.0.1') &&
					(window.location.pathname.includes('/console') || Boolean(document.querySelector('meta[name="dynbench-live"]')));
				if (shouldProbeLive) {
					try {
						const liveManifest = await fetchLiveJson<SiteManifest>('/api/manifest', 1800);
						if (liveManifest?.schema === 'dynbench-site-manifest/v1' && liveManifest.mode === 'live') {
							return { mode: 'live', manifest: liveManifest, dataBase };
						}
					} catch {
						// Not served by `dynbench console`: fall back cleanly to static feeds.
					}
				}
				const staticManifest = await fetchStaticJson<SiteManifest>(`${dataBase}manifest.json`, 'no-cache');
				return { mode: 'static', manifest: staticManifest, dataBase };
			} catch (err) {
				detectionPromise = null;
				throw err;
			}
		})();
	}
	return detectionPromise;
}

/** Build the cache-busted static feed URL from `manifest.json`. */
export function staticFeedUrl(feedKey: string, fallbackPath: string, manifest: SiteManifest | null, dataBase: string): string {
	const entry = manifest?.files?.[feedKey];
	const rel = entry?.path ?? fallbackPath;
	const q = entry?.sha256 ? `?v=${encodeURIComponent(entry.sha256)}` : '';
	return `${dataBase}${rel}${q}`;
}

// In-memory cache for lazy per-benchmark details.
const detailCache = new Map<string, BenchmarkDetailFeed>();
const detailInflight = new Map<string, Promise<BenchmarkDetailFeed>>();

/** Lazily load full per-benchmark detail (`benchmarks/<id>.json` or `/api/benchmarks/<id>`). */
export async function loadBenchmarkDetail(
	id: string,
	mode: DataMode,
	manifest: SiteManifest | null,
	dataBase: string,
	forceLive = false,
): Promise<BenchmarkDetailFeed> {
	const cacheKey = `${mode === 'live' ? 'live' : manifest?.benchmarks_version ?? 'static'}:${id}`;
	if (!forceLive && mode !== 'live' && detailCache.has(cacheKey)) {
		return detailCache.get(cacheKey)!;
	}
	const inflight = detailInflight.get(cacheKey);
	if (inflight) return inflight;

	const task = (async () => {
		const detail =
			mode === 'live'
				? await fetchLiveJson<BenchmarkDetailFeed>(`/api/benchmarks/${encodeURIComponent(id)}`)
				: await fetchStaticJson<BenchmarkDetailFeed>(
						`${dataBase}${manifest?.benchmarks_dir ?? 'benchmarks'}/${encodeURIComponent(id)}.json${
							manifest?.benchmarks_version ? `?v=${encodeURIComponent(manifest.benchmarks_version)}` : ''
						}`,
				  );
		detailCache.set(cacheKey, detail);
		return detail;
	})().finally(() => {
		detailInflight.delete(cacheKey);
	});
	detailInflight.set(cacheKey, task);
	return task;
}

export function localizedNote(note: BenchmarkDetailFeed['note'], lang: Lang): string {
	if (typeof note === 'string') return note;
	if (!note) return '';
	return note[lang] || note.zh || note.en || '';
}

/** Generic hook for pages that load a single primary feed (live with 5s polling + ETag, or static with manifest). */
function useDynamicFeed<T>(
	boot: PageBootstrap,
	liveUrl: string,
	staticKey: string,
	staticFallback: string,
) {
	const [data, setData] = useState<T | null>(null);
	const [mode, setMode] = useState<DataMode>('detecting');
	const [manifest, setManifest] = useState<SiteManifest | null>(null);
	const [dataBase, setDataBase] = useState<string>(() => resolveDataBase(boot.baseUrl));
	const [error, setError] = useState<string | null>(null);
	const [updated, setUpdated] = useState<Date | null>(null);
	const liveRef = useRef(false);

	const loadOnce = useCallback(
		async (detected: Detection) => {
			if (detected.mode === 'live') {
				const next = await fetchLiveJson<T>(liveUrl);
				liveRef.current = true;
				setData(next);
				setMode('live');
				setError(null);
				setUpdated(new Date());
			} else {
				const url = staticFeedUrl(staticKey, staticFallback, detected.manifest, detected.dataBase);
				const next = await fetchStaticJson<T>(url);
				setData(next);
				setMode('static');
				setError(null);
				setUpdated(new Date());
			}
		},
		[liveUrl, staticKey, staticFallback],
	);

	const refresh = useCallback(async () => {
		try {
			const detected = await detectDataSource(boot.baseUrl);
			setManifest(detected.manifest);
			setDataBase(detected.dataBase);
			await loadOnce(detected);
		} catch (err) {
			if (liveRef.current) {
				setMode('offline');
			} else {
				setError(err instanceof Error ? err.message : String(err));
				setMode('static');
			}
		}
	}, [boot.baseUrl, loadOnce]);

	useEffect(() => {
		let stopped = false;
		let timer: ReturnType<typeof setTimeout> | undefined;
		const run = async () => {
			try {
				const detected = await detectDataSource(boot.baseUrl);
				if (stopped) return;
				setManifest(detected.manifest);
				setDataBase(detected.dataBase);
				await loadOnce(detected);
				if (!stopped && detected.mode === 'live') {
					const tick = async () => {
						try {
							await loadOnce(detected);
						} catch {
							if (!stopped) setMode('offline');
						}
						if (!stopped) timer = setTimeout(tick, document.hidden ? POLL_MS * 3 : POLL_MS);
					};
					timer = setTimeout(tick, POLL_MS);
				}
			} catch (err) {
				if (!stopped) {
					setError(err instanceof Error ? err.message : String(err));
					setMode(liveRef.current ? 'offline' : 'static');
				}
			}
		};
		run();
		return () => {
			stopped = true;
			if (timer) clearTimeout(timer);
		};
	}, [boot.baseUrl, loadOnce]);

	return { data, mode, manifest, dataBase, error, updated, refresh };
}

export function useOverviewData(boot: PageBootstrap) {
	return useDynamicFeed<OverviewFeed>(
		boot,
		`/api/site/overview?lang=${boot.lang}`,
		`overview.${boot.lang}`,
		`overview.${boot.lang}.json`,
	);
}

export function useBenchmarksIndexData(boot: PageBootstrap) {
	return useDynamicFeed<BenchmarksIndexFeed>(
		boot,
		`/api/benchmarks/index?lang=${boot.lang}`,
		`benchmarks-index.${boot.lang}`,
		`benchmarks-index.${boot.lang}.json`,
	);
}

export function useLeaderboardData(boot: PageBootstrap) {
	return useDynamicFeed<LeaderboardFeed>(
		boot,
		`/api/leaderboard?lang=${boot.lang}`,
		`leaderboard.${boot.lang}`,
		`leaderboard.${boot.lang}.json`,
	);
}

/** Lazy matrix loader (used on demand by the heatmap in Benchmarks / Console). */
export async function loadMatrixFeed(mode: DataMode, manifest: SiteManifest | null, dataBase: string): Promise<MatrixFeed> {
	if (mode === 'live') {
		return fetchLiveJson<MatrixFeed>('/api/matrix');
	}
	const url = staticFeedUrl('matrix', 'matrix.json', manifest, dataBase);
	return fetchStaticJson<MatrixFeed>(url);
}

/** React hook to lazily fetch & cache benchmark detail payloads on row expand / drawer open. */
export function useBenchmarkDetails(mode: DataMode, manifest: SiteManifest | null, dataBase: string) {
	const [details, setDetails] = useState<Record<string, BenchmarkDetailFeed>>({});
	const [loading, setLoading] = useState<Record<string, boolean>>({});
	const [errors, setErrors] = useState<Record<string, string>>({});

	const fetchDetail = useCallback(
		async (id: string) => {
			setLoading((prev) => ({ ...prev, [id]: true }));
			setErrors((prev) => {
				if (!prev[id]) return prev;
				const next = { ...prev };
				delete next[id];
				return next;
			});
			try {
				const detail = await loadBenchmarkDetail(id, mode, manifest, dataBase);
				setDetails((prev) => ({ ...prev, [id]: detail }));
				return detail;
			} catch (err) {
				setErrors((prev) => ({ ...prev, [id]: err instanceof Error ? err.message : String(err) }));
				return null;
			} finally {
				setLoading((prev) => ({ ...prev, [id]: false }));
			}
		},
		[mode, manifest, dataBase],
	);

	return { details, loading, errors, fetchDetail };
}

export function useBenchmarkDetail(boot: PageBootstrap, id: string | null) {
	const [data, setData] = useState<BenchmarkDetailFeed | null>(null);
	const [loading, setLoading] = useState(false);

	useEffect(() => {
		if (!id) {
			setData(null);
			setLoading(false);
			return;
		}
		let cancelled = false;
		setLoading(true);
		detectDataSource(boot.baseUrl)
			.then((det) => loadBenchmarkDetail(id, det.mode, det.manifest, det.dataBase))
			.then((detail) => {
				if (!cancelled) setData(detail);
			})
			.catch(() => {
				if (!cancelled) setData(null);
			})
			.finally(() => {
				if (!cancelled) setLoading(false);
			});
		return () => {
			cancelled = true;
		};
	}, [boot.baseUrl, id]);

	return { data, loading };
}
