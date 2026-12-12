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
		/** Six-stage lifecycle counts (benchmarks = families) in LIFECYCLE_ORDER. */
		lifecycle?: { benchmarks: number[]; tasks: number[] };
		sota_published?: boolean;
	};
	files: Record<string, ManifestFileMeta>;
	benchmarks_dir: string;
	benchmarks_version: string;
	tasks_index?: string[];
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
	/** 6-bit lifecycle mask: bit i set = LIFECYCLE_ORDER[i] reached (omitted when 0). */
	lc?: number;
	/** 4-bit outcome-bucket mask: bit i set = OUTCOME_BUCKET_ORDER[i] matched (omitted when unavailable). */
	ob?: number;
	/** [open, graduated] public SOTA-Fail task counts (omitted when both are 0). */
	sf?: [number, number];
	/** Optional best single-model pass tuple [passed, n] (v6; falls back to models_summary). */
	bp?: [number, number];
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
	rung_labels?: Record<string, string>;
	lifecycle_labels?: Partial<Record<LifecycleStageId, string>>;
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

/* ---------- Six-stage post-onboarding lifecycle (site data contract v2) ---------- */

export type LifecycleStageId = 'onboarded' | 'optimized' | 'evaluated' | 'audited' | 'archived' | 'sota_fail';
export const LIFECYCLE_ORDER: LifecycleStageId[] = ['onboarded', 'optimized', 'evaluated', 'audited', 'archived', 'sota_fail'];
/** Stages whose public source is the maintainer-committed `results/sota/` snapshot. */
export const SOTA_STAGES: ReadonlySet<LifecycleStageId> = new Set<LifecycleStageId>(['audited', 'archived', 'sota_fail']);

export interface StageCell {
	reached: boolean;
	/** Only `optimized` is optional (skipping it never blocks later stages). */
	optional?: boolean;
	at: string | null;
	tasks: number;
	sub?: string | null;
}

/** True when bit `i` (LIFECYCLE_ORDER index) of an index `lc` mask is set. */
export function lifecycleReached(mask: number | undefined, stage: LifecycleStageId): boolean {
	return Boolean((mask ?? 0) & (1 << LIFECYCLE_ORDER.indexOf(stage)));
}

/** Furthest reached stage index (0-5) of a lifecycle mask, or -1 when no stage is reached. */
export function lifecycleFurthest(mask: number | undefined): number {
	const m = mask ?? 0;
	for (let i = LIFECYCLE_ORDER.length - 1; i >= 0; i--) if (m & (1 << i)) return i;
	return -1;
}

export interface PipelineStage {
	id: LifecycleStageId;
	/** Families that reached the stage. */
	benchmarks: number;
	/** Catalog entries that reached the stage. */
	entries: number;
	tasks: number;
	optional?: boolean;
	sub?: Record<string, number>;
}

export interface KmSummary {
	points: [number, number][];
	median_days: number | null;
	censored: number;
	events: number;
	max_days?: number | null;
}

export type OutcomeBucketKey = 'solved' | 'unsolved_blocked' | 'unsolved_capability' | 'unsolved_task_defect';
export const OUTCOME_BUCKET_ORDER: readonly OutcomeBucketKey[] = [
	'solved',
	'unsolved_blocked',
	'unsolved_capability',
	'unsolved_task_defect',
];
export type BrowserBucketKey = 'all' | 'solved' | 'capability' | 'defect' | 'blocked' | 'untested';

export interface PipelineOutcomeTaxonomy {
	solved: {
		benchmarks: number;
		tasks: number;
		graduated: number;
		median_resolution_days: number | null;
	};
	unsolved_blocked: {
		benchmarks: number;
		tasks: number;
		blocked_benchmarks_tracked: number;
		blocked_benchmarks_onboarded: number;
		unscored_or_infra_tasks: number;
	};
	unsolved_capability: {
		benchmarks: number;
		tasks: number;
		active: number;
		pending_review: number;
	};
	unsolved_task_defect: {
		benchmarks: number;
		tasks: number;
		disputed: number;
		audited_excluded: number;
		errata_records: number;
	};
}

export interface DetailOutcomeTaxonomy {
	solved: {
		tasks: number;
		graduated: number;
		first_solvers: string[];
		median_resolution_days: number | null;
	};
	unsolved_blocked: {
		tasks: number;
		is_blocked: boolean;
		reasons: string[];
		unscored_or_infra_tasks: number;
	};
	unsolved_capability: {
		tasks: number;
		active: number;
		pending_review: number;
	};
	unsolved_task_defect: {
		tasks: number;
		disputed: number;
		audited_excluded: number;
		errata_count: number;
	};
	dataset_tasks: number;
}

export interface QaSyntheticTrace {
	label: 'pass' | 'fail' | 'hedge' | string;
	model_reply: string;
	extracted: string | null;
	verdict: { passed: boolean; reason: string };
	synthetic: boolean;
}

export interface QaWalkthrough {
	catalog_id: string | null;
	input_shape: string;
	shape_source: 'gated_template' | 'protocol_schema' | string;
	modalities: string[];
	expected_format: {
		extract: string;
		pattern?: string | null;
		doc?: LocalizedDoc;
	};
	grading_rule: {
		type: string;
		doc?: LocalizedDoc;
		params: Record<string, string | number | boolean>;
	};
	synthetic_traces: {
		pass_example: QaSyntheticTrace;
		fail_example: QaSyntheticTrace;
		hedge_example: QaSyntheticTrace;
	};
}

export interface QaNotableTask {
	task_id: string;
	catalog_id: string;
	bucket: 'solved' | 'capability' | 'defect' | 'blocked' | string;
	status: string;
	diagnosis: string;
	resolution_days: number | null;
	first_solver: string | null;
	errata_id?: string;
}

export interface QaShowcase {
	walkthrough: QaWalkthrough | null;
	notable_tasks: QaNotableTask[];
}

export interface TaskModelVerdictSummary {
	model: string;
	passed: boolean | null;
	status: string;
	latency_s: number | null;
}

export interface TasksBrowserRow {
	task_id: string;
	catalog_id: string;
	bucket: 'solved' | 'capability' | 'defect' | 'blocked' | 'untested' | string;
	status: string;
	subtask: string | null;
	question_preview: string;
	modalities: string[];
	model_verdicts: TaskModelVerdictSummary[];
	has_reference: boolean;
	has_media: boolean;
}

export interface TasksBrowserFeed {
	schema: string;
	id: string;
	entry_ids: string[];
	materialized: boolean;
	pull_cmd: string | null;
	bucket: BrowserBucketKey | string;
	q: string;
	page: number;
	page_size: number;
	total: number;
	total_pages: number;
	bucket_counts: Record<string, number>;
	rows: TasksBrowserRow[];
}

export interface TaskMediaItem {
	kind: 'image' | 'audio' | 'video' | 'file' | string;
	path: string;
	url: string;
	exists: boolean;
}

export interface TaskModelResponse {
	run_id: string | null;
	model: string;
	attempt: number;
	passed: boolean | null;
	status: string;
	latency_s: number | null;
	answer_raw: string | null;
	answer_extracted: string | null;
	grading: Record<string, unknown> | null;
	judge_response: string | null;
	output_truncated: boolean;
	error: string | null;
	timestamp: string | null;
}

export interface TaskDetailFeed {
	schema: string;
	id: string;
	catalog_id: string;
	task_id: string;
	bucket: string;
	status: string;
	subtask: string | null;
	modalities: string[];
	materialized: boolean;
	pull_cmd: string | null;
	question: string | null;
	prompt_payload: Record<string, unknown> | null;
	reference: unknown;
	rubric: unknown;
	unit_tests: unknown;
	media: TaskMediaItem[];
	sota_state: {
		status: string | null;
		review_ref: string | null;
		revision_hash: string | null;
		activated_at: string | null;
		graduated_at: string | null;
		first_solver: string | null;
	} | null;
	errata: {
		id?: string;
		kind?: string;
		disposition?: string;
		category?: string;
		defect_category?: string;
		root_cause?: string;
		resolution?: string;
	}[];
	model_responses: TaskModelResponse[];
}

/** `pipeline.json` (language-neutral; labels come from ui.ts). */
export interface PipelineFeed {
	schema: 'dynbench-pipeline/v1' | string;
	generated_at: string;
	sota_published: boolean;
	stages: PipelineStage[];
	outcome_taxonomy?: PipelineOutcomeTaxonomy;
	by_tier: Record<string, number[]>;
	by_area: Record<string, number[]>;
	evolution: {
		open: number;
		graduated: number;
		disputed: number;
		retired: number;
		pending_candidates?: number;
		pending_benchmarks?: number;
		km: KmSummary;
		longest_open: { family: string; task_id: string; days: number } | null;
		recent_graduations: { family: string; task_id: string; at: string; days: number; solver: string }[];
		first_solvers: { model: string; count: number }[];
	};
	ledger: {
		errata: { total: number; dynbench_fix: number; upstream_defect: number; environment: number; latest_at: string | null };
		acceleration: { total: number; global: number; max_speedup_x: number | null; latest_at: string | null };
	};
}

export interface CommitRef {
	sha: string;
	short: string;
	url: string;
}

export interface ErrataRow {
	id: string;
	catalog_ids: string[];
	kind: 'dynbench_fix' | 'upstream_defect' | 'environment';
	category: string;
	severity: 'critical' | 'high' | 'medium' | 'low' | string;
	fixed_at: string;
	fix_commit: CommitRef | null;
	root_cause: string;
	root_cause_redacted?: boolean;
	resolution: string;
	verification_evidence: string;
	task_refs?: { task_id: string; disposition: 'excluded' | 'regraded' | 'fixed' }[];
}

export interface AccelRow {
	id: string;
	title: string;
	category: string;
	catalog_ids: string[];
	verified_at: string;
	speedup_x: number | null;
	measured_speedup: string;
	baseline_summary: string;
	optimization_summary: string;
	equivalence_proof: string;
	zero_leak_verified: boolean;
	commits: CommitRef[];
}

export interface SotaTaskRow {
	task_id: string;
	catalog_id: string;
	revision_short: string;
	status: 'active' | 'graduated' | 'disputed' | 'retired';
	activated_at: string;
	graduated_at: string | null;
	survival_days: number;
	first_solver: string | null;
	confirm_passes: number | null;
	failure_category: string | null;
}

/** `benchmarks/<id>.tasks.json` (and `.tasks.<n>.json` shards) — pointer-only SOTA task index. */
export interface BenchmarkTasksFeed {
	schema: 'dynbench-benchmark-tasks/v1' | string;
	id: string;
	generated_at: string;
	total: number;
	shard: { index: number; count: number };
	rows: SotaTaskRow[];
}

export interface DetailIdentity {
	tier?: string;
	/** v2: SPDX string · v3: `{spdx, class, pointer_only}` (normalized by `showcase.identityOf`). */
	license: string | null | { spdx?: string | null; class?: string | null; pointer_only?: boolean | null };
	/** v3 only. */
	note?: Record<string, string> | string | null;
	/** v3 only. */
	blocker?: Record<string, string> | string | null;
	license_class?: 'permissive' | 'project' | 'non-commercial' | 'none-declared' | 'unknown' | string;
	pointer_only?: boolean;
	upstream: {
		url: string | null;
		location?: string | null;
		revision?: string | null;
		revision_short: string | null;
		observer?: string | null;
		adapter?: string | null;
	} | null;
	selection?: {
		upstream_tasks: number | null;
		tasks: number | null;
		dropped: number | null;
		rule: string | null;
		rule_redacted?: boolean;
	} | null;
}

export type LocalizedDoc = string | { zh: string; en: string };

export interface GatedText {
	sha256: string;
	repo_path: string | null;
	shown: boolean;
	text: string | null;
	reason: 'ok' | 'too_long' | 'leak_scan' | 'payload_overlap' | 'unknown_placeholder' | 'not_local' | string;
	placeholders: string[];
}

export interface SkeletonField {
	path: string;
	type: 'string' | 'number' | 'bool' | 'object' | 'array' | 'null' | string;
	len_bucket?: '0' | '1–64' | '64–256' | '256–1k' | '1k–4k' | '4k+' | string;
	pointer?: 'hf' | 'github' | 'http' | 'file' | null;
	redacted?: boolean;
}

export interface SkeletonSpec {
	task_id_pattern: string;
	rows_sampled: number;
	fields: SkeletonField[];
}

export interface ProtocolSpec {
	catalog_id: string;
	task_kind: string;
	license_class?: string;
	interaction: { type: string; doc: LocalizedDoc; max_turns?: number; tools?: string[] };
	modalities: ('text' | 'image' | 'video' | 'audio' | string)[];
	template: GatedText | null;
	fields: { name: string; source: 'payload' | 'asset' | 'constant' | 'derived' | string }[];
	answer: { extract: string; pattern?: string | null; doc: LocalizedDoc };
	budgets: {
		max_output_tokens?: number;
		timeout_s?: number;
		memory?: string;
		tmpfs_mb?: number;
		network?: 'none' | 'restricted' | 'open' | string;
		gpu?: boolean;
		host_needs?: string[];
	};
	grader: {
		type: string;
		doc: LocalizedDoc;
		params: Record<string, string | number | boolean>;
		judge_template: GatedText | null;
		judge_role: { needs: string[]; protocol: string | null; note: string | null } | null;
	};
	controls: {
		total: number;
		failed: string[];
		names?: string[];
		smoke: { rows: number; passed: number; unscored: number; truncated: number } | null;
		certified_at: string | null;
		models: string[];
		judge: string | null;
		fingerprint: { entry: string; source: string; tasks: string } | null;
	} | null;
	alignment: { aligned: boolean; citation: string | null; deviations: string[] };
	skeleton: SkeletonSpec | null;
}

export interface DetailScreening {
	tasks_total: number;
	scored: number;
	panel_screened: number | null;
	common_fail: number | null;
	verified: number | null;
	suspect: number | null;
	excluded: number | null;
	sota_open: number;
	sota_graduated: number;
	outcomes: { passed: number; failed: number; unscored: number | null; unit: string };
	coverage: {
		models: number;
		median_rate: number | null;
		best_rate: number | null;
		best_ci95: [number, number] | null;
		per_model?: { model: string; tasks: number; passed: number }[];
	};
	source: 'coverage' | 'public-sota' | string;
}

/** `benchmarks/<id>.json` v2 — a strict superset of v1 (every v1 field is kept). */
export interface BenchmarkDetailFeedV2 extends Omit<BenchmarkDetailFeed, 'schema'>, DetailV3Fields {
	schema: 'dynbench-benchmark-detail/v2' | 'dynbench-benchmark-detail/v3';
	entry_ids: string[];
	identity: DetailIdentity;
	lifecycle: { stages: Record<LifecycleStageId, StageCell>; furthest: LifecycleStageId | null; mask: number };
	cli: { pull: string; run: string; certify: string } | null;
	screening: DetailScreening;
	outcome_taxonomy?: DetailOutcomeTaxonomy;
	qa_showcase?: QaShowcase | null;
	evolution: { published: boolean; km: KmSummary | null; tasks_inline: SotaTaskRow[] | null; tasks_file: string | null };
	ledger: {
		errata: ErrataRow[];
		acceleration: AccelRow[];
		global_acceleration: Pick<AccelRow, 'id' | 'title' | 'measured_speedup' | 'verified_at'>[];
	};
	protocol?: ProtocolSpec[];
	provenance: { generated_at: string; repo_head: string | null; feeds_version: string };
}

/** True for the v2 detail feed and for the slim v3 feed (v3 moves protocol / ledger / lifecycle into lazy parts). */
export function isDetailV2(detail: BenchmarkDetailFeed | null | undefined): detail is BenchmarkDetailFeed & BenchmarkDetailFeedV2 {
	if (!detail) return false;
	if (detail.schema === 'dynbench-benchmark-detail/v3') return true;
	return detail.schema === 'dynbench-benchmark-detail/v2' && 'lifecycle' in detail;
}

/* ---------- WebUI v6: task-first SOTA-Fail showcase (`sota-fail/index.json`) and slim detail v3 ---------- */

export type ShowcaseStatus = 'active' | 'candidate_verified' | 'graduated' | 'disputed' | 'retired';
export const SHOWCASE_STATUS_ORDER: readonly ShowcaseStatus[] = ['active', 'candidate_verified', 'graduated', 'disputed', 'retired'];

export type LocalizedText = string | { zh?: string | null; en?: string | null };

export interface ShowcaseModelOutcome {
	/** Public model label (G6). */
	model: string;
	attempts: number;
	passed: number;
	truncated?: number | null;
	scored?: number | null;
}

/** One pointer-only SOTA-Fail task row shared by `/sota-fail/` and `/benchmarks/<id>/` (L0 disclosure). */
export interface ShowcaseTask {
	key: string;
	family_id: string;
	catalog_id: string;
	task_id: string;
	revision_short?: string | null;
	status: ShowcaseStatus | string;
	review_state?: 'signed_off' | 'pending_signoff' | 'disputed' | string | null;
	area?: string | null;
	failure_mode?: string | null;
	diagnosis?: LocalizedText | null;
	models?: ShowcaseModelOutcome[] | null;
	audit?: {
		screened_at?: string | null;
		audited_at?: string | null;
		activated_at?: string | null;
		graduated_at?: string | null;
		first_solver?: string | null;
		review_ref?: string | null;
		errata_id?: string | null;
	} | null;
	license?: { spdx?: string | null; class?: string | null; preview?: boolean | null } | null;
	upstream?: { url?: string | null; row_url?: string | null } | null;
	/** Only under decision D2B (curated stem); never rendered when absent. */
	excerpt?: { text?: LocalizedText | null; attribution?: string | null } | null;
	console?: string | null;
	/** Display name of the family (filled client-side from facets when absent). */
	benchmark_name?: string | null;
}

export interface ShowcaseBenchmarkFacet {
	id: string;
	name_i18n?: Record<string, string> | null;
	catalog_id?: string | null;
	name?: string | null;
	n?: number;
}

export interface SotaShowcaseFeed {
	schema: 'dynbench-sota-fail-showcase/v1' | string;
	generated_at: string | null;
	panel?: { models?: string[]; fingerprint?: string | null; min_attempts?: number | null } | null;
	counts?: Partial<Record<ShowcaseStatus, number>>;
	facets?: { benchmarks?: ShowcaseBenchmarkFacet[] } | null;
	tasks: ShowcaseTask[];
	/** Set by the client when the feed was derived from v2 detail feeds (backend feed not yet published). */
	derived?: boolean;
}

export interface DetailKpis {
	tasks: number | null;
	tested?: number | null;
	best: { model: string; passed: number; n: number; rate?: number | null; ci95?: [number, number] | null } | null;
	sota: { active: number; candidate?: number; disputed: number; graduated: number };
	errata: number;
	accel?: number;
}

export type StatusPillKey = 'sota_fail' | 'audited' | 'evaluated' | 'onboarded' | 'tracked' | string;

/** Optional v3 fields (all optional so v2 payloads type-check and degrade through `showcase.ts` derivations). */
export interface DetailV3Fields {
	tier?: string | null;
	year?: number | null;
	kpis?: DetailKpis | null;
	/** v3: `{zh, en, tone}` (`tone`: rose / emerald / amber / slate …). */
	status_pill?: { key?: StatusPillKey; zh?: string; en?: string; tone?: string | null } | null;
	featured_tasks?: ShowcaseTask[] | null;
	featured_total?: number | { active?: number; graduated?: number; disputed?: number; candidate?: number } | null;
	empty_reason?: LocalizedText | null;
	cli_run?: string | null;
	console_cmd?: string | null;
	has_protocol?: boolean | null;
	has_engineering?: boolean | null;
}

/** `benchmarks/<id>.protocol.json` (lazy, v3). */
export interface DetailProtocolPart {
	schema?: string;
	protocol: ProtocolSpec[];
	cli?: { pull?: string; run?: string; certify?: string } | null;
	selection?: DetailIdentity['selection'] | null;
}

/** `benchmarks/<id>.engineering.json` (lazy, v3). */
export interface DetailEngineeringPart {
	schema?: string;
	errata?: ErrataRow[] | null;
	acceleration?: AccelRow[] | null;
	global_accel_count?: number | null;
	lifecycle?: BenchmarkDetailFeedV2['lifecycle'] | null;
	entries?: EntryDetail[] | null;
	screening?: DetailScreening | null;
	evolution?: { published?: boolean; km?: KmSummary | null; tasks_file?: string | null; summary?: Record<string, number> | null } | null;
	provenance?: BenchmarkDetailFeedV2['provenance'] | null;
}

/** Build-time page-head data for one benchmark route (server-rendered header + lifecycle rail; < 1 KB). */
export interface BenchmarkHead {
	id: string;
	name: string;
	tier: string;
	rung: string;
	area: string;
	tasks: number | null;
	license: string | null;
	license_class: string;
	pointer_only: boolean;
	note: string;
	entries: number;
	upstream: { url: string | null; revision_short: string | null } | null;
	blocker: string | null;
	lifecycle: Record<LifecycleStageId, StageCell> | null;
	/** Whether this family has been onboarded (stage === 'onboarded'). */
	is_onboarded: boolean;
	/** Whether the maintainer-committed public SOTA snapshot (stages 04-06) exists. */
	sota_published: boolean;
	/** v6 hero: ≤ 4 KPIs (derived from v3 `kpis` or v2 screening / taxonomy / ledger). */
	kpis?: DetailKpis | null;
	/** v6 hero: one calm status word (v2 derivation key). */
	status?: StatusPillKey;
	/** v6 hero: localized pill label + tone (v3 `status_pill` or derived). */
	pill?: { label: string; tone: string } | null;
	/** v6 hero: the "run locally" command. */
	cli_run?: string | null;
	/** v6 tasks tab: honest one-line reason when a benchmark has no SOTA-Fail task. */
	funnel?: { screened: number; fails: number; confirmed: number; excluded: number } | null;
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
	return `${ensureSlash(baseUrl || '/dynbench/')}data/`;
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

/**
 * Whether this page should probe the `dynbench console` live API: only on localhost / 127.0.0.1 and only
 * for pages with live twins (the console, the `/benchmarks/` overview and every `/benchmarks/<id>/` detail
 * page), or when the page opts in via `<meta name="dynbench-live">`. GitHub Pages never probes, so static
 * hosts never see a 404 `/api/manifest` request; `astro dev` / `preview` get a fast 404 and fall back.
 */
export function shouldProbeLiveApi(): boolean {
	if (typeof window === 'undefined') return false;
	const host = window.location.hostname;
	if (host !== 'localhost' && host !== '127.0.0.1') return false;
	const path = window.location.pathname;
	return (
		path.includes('/console') ||
		path.includes('/benchmarks/') ||
		path.includes('/sota-fail') ||
		Boolean(document.querySelector('meta[name="dynbench-live"]'))
	);
}

/** Detect whether `dynbench console` live API is reachable; skips 404 probe on static hosts. */
export function detectDataSource(baseUrl: string): Promise<Detection> {
	if (!detectionPromise) {
		const dataBase = resolveDataBase(baseUrl);
		detectionPromise = (async (): Promise<Detection> => {
			try {
				const shouldProbeLive = shouldProbeLiveApi();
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

// In-memory cache for lazy per-benchmark details and sharded SOTA task indices.
const detailCache = new Map<string, BenchmarkDetailFeed>();
const detailInflight = new Map<string, Promise<BenchmarkDetailFeed>>();
const tasksCache = new Map<string, BenchmarkTasksFeed>();
const tasksInflight = new Map<string, Promise<BenchmarkTasksFeed>>();

/** Lazily load one shard of the pointer-only SOTA task index (`benchmarks/<id>.tasks[.n].json` or `/api/benchmarks/<id>/tasks`). */
export async function loadBenchmarkTasks(
	id: string,
	shard: number,
	mode: DataMode,
	manifest: SiteManifest | null,
	dataBase: string,
): Promise<BenchmarkTasksFeed> {
	if (mode !== 'live' && manifest?.tasks_index && !manifest.tasks_index.includes(id)) {
		throw new Error(`No public SOTA task index published for ${id}`);
	}
	const sIdx = Math.max(0, Math.floor(shard));
	const cacheKey = `${mode === 'live' ? 'live' : manifest?.benchmarks_version ?? 'static'}:${id}:${sIdx}`;
	if (mode !== 'live' && tasksCache.has(cacheKey)) {
		return tasksCache.get(cacheKey)!;
	}
	const inflight = tasksInflight.get(cacheKey);
	if (inflight) return inflight;

	const fileName = sIdx === 0 ? `${encodeURIComponent(id)}.tasks.json` : `${encodeURIComponent(id)}.tasks.${sIdx}.json`;
	const task = (async () => {
		const feed =
			mode === 'live'
				? await fetchLiveJson<BenchmarkTasksFeed>(`/api/benchmarks/${encodeURIComponent(id)}/tasks?shard=${sIdx}`)
				: await fetchStaticJson<BenchmarkTasksFeed>(
						`${dataBase}${manifest?.benchmarks_dir ?? 'benchmarks'}/${fileName}${
							manifest?.benchmarks_version ? `?v=${encodeURIComponent(manifest.benchmarks_version)}` : ''
						}`,
				  );
		tasksCache.set(cacheKey, feed);
		return feed;
	})().finally(() => {
		tasksInflight.delete(cacheKey);
	});
	tasksInflight.set(cacheKey, task);
	return task;
}

/** Lazy React hook for sharded `benchmarks/<id>.tasks.json` (only fetches when `enabled` is true). */
export function useBenchmarkTasks(boot: PageBootstrap, id: string, enabled: boolean, shard = 0) {
	const [data, setData] = useState<BenchmarkTasksFeed | null>(null);
	const [loading, setLoading] = useState(false);
	const [error, setError] = useState<string | null>(null);

	useEffect(() => {
		if (!enabled) return;
		let cancelled = false;
		setLoading(true);
		setError(null);
		detectDataSource(boot.baseUrl)
			.then((det) => loadBenchmarkTasks(id, shard, det.mode, det.manifest, det.dataBase))
			.then((feed) => {
				if (!cancelled) setData(feed);
			})
			.catch((err) => {
				if (!cancelled) setError(err instanceof Error ? err.message : String(err));
			})
			.finally(() => {
				if (!cancelled) setLoading(false);
			});
		return () => {
			cancelled = true;
		};
	}, [boot.baseUrl, id, enabled, shard]);

	return { data, loading, error };
}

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

/** Six-stage lifecycle summary: live `/api/pipeline` (5 s ETag polling) or static `pipeline.json`. */
export function usePipeline(boot: PageBootstrap) {
	return useDynamicFeed<PipelineFeed>(boot, '/api/pipeline', 'pipeline', 'pipeline.json');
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

/**
 * Data hook of one `/benchmarks/<id>/` detail page: a thin wrapper over `loadBenchmarkDetail`.
 * Live mode (`dynbench console`) re-polls `/api/benchmarks/<id>` every 5 s with ETag 304 revalidation;
 * static mode loads `benchmarks/<id>.json?v=<benchmarks_version>` once. v1 payloads are returned as-is
 * (components treat every missing v2 block as an empty state).
 */
export function useBenchmarkPage(boot: PageBootstrap, id: string) {
	const [data, setData] = useState<BenchmarkDetailFeed | null>(null);
	const [mode, setMode] = useState<DataMode>('detecting');
	const [manifest, setManifest] = useState<SiteManifest | null>(null);
	const [error, setError] = useState<string | null>(null);
	const [updated, setUpdated] = useState<Date | null>(null);

	useEffect(() => {
		let stopped = false;
		let timer: ReturnType<typeof setTimeout> | undefined;
		const run = async () => {
			try {
				const detected = await detectDataSource(boot.baseUrl);
				if (stopped) return;
				setManifest(detected.manifest);
				const load = async () => {
					const next = await loadBenchmarkDetail(id, detected.mode, detected.manifest, detected.dataBase, detected.mode === 'live');
					if (stopped) return;
					setData(next);
					setMode(detected.mode);
					setError(null);
					setUpdated(new Date());
				};
				await load();
				if (!stopped && detected.mode === 'live') {
					const tick = async () => {
						try {
							await load();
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
					setMode('static');
				}
			}
		};
		run();
		return () => {
			stopped = true;
			if (timer) clearTimeout(timer);
		};
	}, [boot.baseUrl, id]);

	return { data, mode, manifest, error, updated };
}

/**
 * Live `dynbench console` hook for paginated task browsing (`GET /api/benchmarks/<id>/tasks-browser`).
 * Only fetches when `enabled` is true (i.e. live mode); static public pages never hit `/api/*`.
 */
export function useTasksBrowser(
	id: string,
	enabled: boolean,
	opts: { bucket: BrowserBucketKey; q: string; page: number; pageSize?: number },
) {
	const { bucket, q, page, pageSize = 25 } = opts;
	const [data, setData] = useState<TasksBrowserFeed | null>(null);
	const [loading, setLoading] = useState(false);
	const [error, setError] = useState<string | null>(null);

	useEffect(() => {
		if (!enabled) {
			setLoading(false);
			return;
		}
		let cancelled = false;
		setLoading(true);
		setError(null);
		const params = new URLSearchParams({
			bucket,
			q,
			page: String(page),
			page_size: String(pageSize),
		});
		const url = `/api/benchmarks/${encodeURIComponent(id)}/tasks-browser?${params.toString()}`;
		fetchLiveJson<TasksBrowserFeed>(url, 12000)
			.then((feed) => {
				if (!cancelled) setData(feed);
			})
			.catch((err) => {
				if (!cancelled) setError(err instanceof Error ? err.message : String(err));
			})
			.finally(() => {
				if (!cancelled) setLoading(false);
			});
		return () => {
			cancelled = true;
		};
	}, [id, enabled, bucket, q, page, pageSize]);

	return { data, loading, error };
}

/**
 * Live `dynbench console` hook for full single-task Q&A + multi-model answer detail
 * (`GET /api/benchmarks/<id>/task/<encodeURIComponent(taskId)>`).
 */
export function useTaskDetail(id: string, taskId: string | null, enabled: boolean) {
	const [data, setData] = useState<TaskDetailFeed | null>(null);
	const [loading, setLoading] = useState(false);
	const [error, setError] = useState<string | null>(null);

	useEffect(() => {
		if (!enabled || !taskId) {
			if (!taskId) setData(null);
			setLoading(false);
			setError(null);
			return;
		}
		let cancelled = false;
		setLoading(true);
		setError(null);
		const url = `/api/benchmarks/${encodeURIComponent(id)}/task/${encodeURIComponent(taskId)}`;
		fetchLiveJson<TaskDetailFeed>(url, 12000)
			.then((detail) => {
				if (!cancelled) setData(detail);
			})
			.catch((err) => {
				if (!cancelled) setError(err instanceof Error ? err.message : String(err));
			})
			.finally(() => {
				if (!cancelled) setLoading(false);
			});
		return () => {
			cancelled = true;
		};
	}, [id, taskId, enabled]);

	return { data, loading, error };
}

/* ---------- WebUI v6 loaders: showcase feed + lazy detail parts ---------- */

let showcaseCache: { key: string; feed: SotaShowcaseFeed } | null = null;
let showcaseInflight: Promise<SotaShowcaseFeed> | null = null;

/**
 * Load the cross-benchmark SOTA-Fail showcase: live `/api/sota-fail` (console), then static `sota-fail/index.json`,
 * then a client-side derivation from the v2 detail feeds of `manifest.tasks_index` (pre-backend fallback).
 */
export async function loadSotaShowcase(mode: DataMode, manifest: SiteManifest | null, dataBase: string): Promise<SotaShowcaseFeed> {
	const key = `${mode}:${manifest?.generated_at ?? ''}`;
	if (showcaseCache?.key === key) return showcaseCache.feed;
	if (showcaseInflight) return showcaseInflight;
	showcaseInflight = (async () => {
		let feed: SotaShowcaseFeed | null = null;
		if (mode === 'live') {
			try {
				feed = await fetchLiveJson<SotaShowcaseFeed>('/api/sota-fail', 8000);
			} catch {
				feed = null;
			}
		}
		const listed = !manifest || Boolean(manifest.files?.['sota-fail'] || manifest.files?.['sota_fail']);
		if (!feed && listed) {
			try {
				const feedKey = manifest?.files?.['sota-fail'] ? 'sota-fail' : 'sota_fail';
				feed = await fetchStaticJson<SotaShowcaseFeed>(staticFeedUrl(feedKey, 'sota-fail/index.json', manifest, dataBase));
			} catch {
				feed = null;
			}
		}
		if (!feed || !Array.isArray(feed.tasks)) {
			const { showcaseFromDetails } = await import('./showcase');
			const ids = manifest?.tasks_index ?? [];
			const details = await Promise.all(
				ids.map((id) => loadBenchmarkDetail(id, mode, manifest, dataBase).catch(() => null)),
			);
			feed = showcaseFromDetails(details.filter(Boolean) as (BenchmarkDetailFeed & Partial<BenchmarkDetailFeedV2>)[]);
		}
		showcaseCache = { key, feed };
		return feed;
	})().finally(() => {
		showcaseInflight = null;
	});
	return showcaseInflight;
}

/** `/sota-fail/` data hook (loads once; the drawer's live inspector polls nothing). */
export function useSotaShowcase(boot: PageBootstrap, enabled = true) {
	const [data, setData] = useState<SotaShowcaseFeed | null>(null);
	const [mode, setMode] = useState<DataMode>('detecting');
	const [error, setError] = useState<string | null>(null);

	useEffect(() => {
		if (!enabled) return;
		let cancelled = false;
		detectDataSource(boot.baseUrl)
			.then(async (det) => {
				const feed = await loadSotaShowcase(det.mode, det.manifest, det.dataBase);
				if (cancelled) return;
				setData(feed);
				setMode(det.mode);
				setError(null);
			})
			.catch((err) => {
				if (cancelled) return;
				setError(err instanceof Error ? err.message : String(err));
				setMode('static');
			});
		return () => {
			cancelled = true;
		};
	}, [boot.baseUrl, enabled]);

	return { data, mode, error, loading: enabled && !data && !error };
}

export type DetailPartKind = 'protocol' | 'engineering';
const partCache = new Map<string, unknown>();

/** Lazy `benchmarks/<id>.<part>.json` (static) or `/api/benchmarks/<id>/<part>` (live, falling back to static). */
export async function loadDetailPart<T>(
	id: string,
	part: DetailPartKind,
	mode: DataMode,
	manifest: SiteManifest | null,
	dataBase: string,
): Promise<T> {
	const key = `${mode}:${manifest?.benchmarks_version ?? ''}:${id}:${part}`;
	if (partCache.has(key)) return partCache.get(key) as T;
	let out: T | null = null;
	if (mode === 'live') {
		try {
			out = await fetchLiveJson<T>(`/api/benchmarks/${encodeURIComponent(id)}/${part}`);
		} catch {
			out = null;
		}
	}
	if (!out) {
		out = await fetchStaticJson<T>(
			`${dataBase}${manifest?.benchmarks_dir ?? 'benchmarks'}/${encodeURIComponent(id)}.${part}.json${
				manifest?.benchmarks_version ? `?v=${encodeURIComponent(manifest.benchmarks_version)}` : ''
			}`,
		);
	}
	partCache.set(key, out);
	return out;
}

/**
 * Lazy detail part hook. When the main detail feed already carries the data inline (v2), pass it as `inline`
 * and nothing is fetched; otherwise the part is fetched once `enabled` turns true (i.e. its tab is opened).
 */
export function useDetailPart<T>(boot: PageBootstrap, id: string, part: DetailPartKind, enabled: boolean, inline: T | null) {
	const [data, setData] = useState<T | null>(inline);
	const [loading, setLoading] = useState(false);
	const [error, setError] = useState<string | null>(null);

	useEffect(() => {
		if (inline) {
			setData(inline);
			return;
		}
		if (!enabled) return;
		let cancelled = false;
		setLoading(true);
		detectDataSource(boot.baseUrl)
			.then((det) => loadDetailPart<T>(id, part, det.mode, det.manifest, det.dataBase))
			.then((d) => {
				if (!cancelled) {
					setData(d);
					setError(null);
				}
			})
			.catch((err) => {
				if (!cancelled) setError(err instanceof Error ? err.message : String(err));
			})
			.finally(() => {
				if (!cancelled) setLoading(false);
			});
		return () => {
			cancelled = true;
		};
	}, [boot.baseUrl, id, part, enabled, inline]);

	return { data, loading, error };
}
