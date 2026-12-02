// The Console page's data: one unified shape for both modes (static split feeds under `data/` and live `/api/*`).

import type { Lang } from '../../i18n/ui';
import type {
	ActivityEvent,
	BenchmarkDetailFeed,
	BenchmarkIndexItem,
	BenchmarksIndexFeed,
	MatrixCell,
	PlanFeed,
	WorkerRef,
} from '../dataClient';

export type { ActivityEvent as Activity, BenchmarkDetailFeed, MatrixCell as Cell, WorkerRef };

export type Bench = BenchmarkIndexItem & { workers: WorkerRef[] };

export type Worker = {
	id: string;
	kind: string;
	benchmark: string | null;
	final_id: string | null;
	branch: string | null;
	agent: string | null;
	model: string | null;
	state: string;
	started_at: string | null;
	updated_at: string | null;
	finished_at: string | null;
	exit_code: number | null;
	elapsed_s: number | null;
	stale: boolean;
	turns: number | null;
	tool_calls: number | null;
	commits: { sha: string; subject: string }[];
	certify: { result: string | null; at: string | null };
	gate: { result: string | null };
	requests: { model?: number | null };
	summary: string;
	blocked_on: string | null;
	has_log: boolean;
	has_report: boolean;
	continues?: number | null;
	errors?: string[];
	alive?: boolean | null;
	has_notes?: boolean;
	harvested?: { at: string | null; action: string; log: string[] } | null;
};

export type Wave = {
	wave: string;
	dir: string;
	created_at: string | null;
	agent: string | null;
	agent_version: string | null;
	model: string | null;
	concurrency: number | null;
	base: string | null;
	workers: Worker[];
	harvest?: {
		at: string | null;
		applied: boolean | null;
		has_markdown?: boolean;
		rows: { id: string; state: string | null; action: string; log: string[]; help_needed: string[] }[];
	} | null;
	totals?: {
		workers: number;
		started: number;
		sessions: number;
		continues: number;
		turns: number;
		tool_calls: number;
		elapsed_s: number;
		commits: number;
	};
};

export type Round = { id: string; title: string; summary: string; readme: string; files: string[]; updated_at: string | null };

export type RunCell = MatrixCell & { rows: number; cache_hits: number };
export type Run = {
	id: string;
	source: string;
	state: string;
	running: boolean;
	planned: number | null;
	rows: number;
	passed: number;
	failed: number;
	unscored: number;
	cache_hits: number;
	benchmarks: string[];
	models: string[];
	cells: RunCell[];
	started_at: string | null;
	updated_at: string | null;
};

export type PlanItem = PlanFeed['stages'][number]['items'][number];
export type PlanStage = PlanFeed['stages'][number];
export type Checklist = PlanFeed['checklist'];

export type Commit = { sha: string; date: string; author: string; subject: string };

export type ConsoleData = {
	lang: Lang;
	repo: string;
	live: boolean;
	ready: boolean;
	generatedAt: string | null;
	head: { branch: string | null; head: string | null; dirty: boolean; commits: Commit[] } | null;
	stages: Record<string, string>;
	access: Record<string, string>;
	newKinds: Record<string, { label: string; detail: string }>;
	counts: BenchmarksIndexFeed['counts'];
	benchmarks: Bench[];
	funnel: { stage: string; count: number }[];
	coverageCells: MatrixCell[];
	runCells: MatrixCell[];
	matrixLoaded: boolean;
	waves: Wave[];
	rounds: Round[];
	runs: Run[];
	plan: { stages: PlanStage[]; checklist: Checklist };
	activity: ActivityEvent[];
	error: string | null;
};

export function emptyConsoleData(lang: Lang, repo: string): ConsoleData {
	return {
		lang,
		repo,
		live: false,
		ready: false,
		generatedAt: null,
		head: null,
		stages: {},
		access: {},
		newKinds: {},
		counts: {
			total: 0,
			onboarded: 0,
			catalog_entries: 0,
			certified: 0,
			tasks_total: 0,
			stages: {},
			levels: [0, 0, 0, 0, 0],
			coverage: [0, 0, 0],
			dispatch: {},
		},
		benchmarks: [],
		funnel: [],
		coverageCells: [],
		runCells: [],
		matrixLoaded: false,
		waves: [],
		rounds: [],
		runs: [],
		plan: { stages: [], checklist: { sections: [], done: 0, todo: 0 } },
		activity: [],
		error: null,
	};
}

export const STAGE_FLOW = ['found', 'paper', 'released', 'onboarding', 'onboarded'];
export const WORKER_COLUMNS = ['queued', 'running', 'certifying', 'done', 'failed', 'blocked'];
export const PLAN_STATUS = ['done', 'usable', 'partial', 'todo', 'skipped'];
