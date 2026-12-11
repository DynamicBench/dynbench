// Unified Platform Interactive QA & Detailed Answer Explorer for `/benchmarks/<id>/`.
//
// Dual-mode architecture:
// 1. Public Static Mode (zero raw payload leak — G1–G8 compliant):
//    - Sub-tab A: QA & Grading Walkthrough (highlighted prompt template, expected format, exact judging rule,
//      interactive 3-case Pass / Fail / Hedge synthetic control switcher)
//    - Sub-tab B: Audited Task Index (4-bucket pointer-only tasks from `qa_showcase.notable_tasks`,
//      `evolution.tasks_inline`, and lazy `<id>.tasks.json` with filter pills, search, and expandable diagnosis)
//    - Compact Platform Mode Banner with copyable `dynbench data pull && dynbench console` snippet
// 2. Live `dynbench console` Mode (auto-activated when `mode === 'live'`):
//    - Live paginated task browser (`GET /api/benchmarks/<id>/tasks-browser`)
//    - Split-pane Question & Multi-Model Answer Viewer (`GET /api/benchmarks/<id>/task/<task_id>`)
//      with inline local media (`/api/benchmarks/<id>/media?path=...`), collapsible reference/rubric/tests,
//      and side-by-side model responses & grading details.
import { Fragment, useEffect, useMemo, useState } from 'react';
import { ui, type Lang } from '../../i18n/ui';
import {
	useBenchmarkTasks,
	useTaskDetail,
	useTasksBrowser,
	type BenchmarkDetailFeedV2,
	type BrowserBucketKey,
	type DataMode,
	type LocalizedDoc,
	type OutcomeBucketKey,
	type PageBootstrap,
	type ProtocolSpec,
	type QaNotableTask,
	type QaShowcase,
	type QaSyntheticTrace,
	type QaWalkthrough,
	type TaskMediaItem,
	type TaskModelResponse,
} from '../dataClient';
import { CheckIcon, CopyIcon, SearchIcon } from '../Icons';

type StaticSubTab = 'walkthrough' | 'audited';
type LiveSubTab = 'live_browser' | 'walkthrough';
type VerdictCaseKey = 'pass' | 'fail' | 'hedge';

function resolveDoc(doc: LocalizedDoc | undefined, lang: Lang): string {
	if (!doc) return '';
	if (typeof doc === 'string') return doc;
	return doc[lang] || doc.zh || doc.en || '';
}

function mapTaxonomyToBrowserBucket(bucket: OutcomeBucketKey | null): BrowserBucketKey {
	if (!bucket) return 'all';
	if (bucket === 'solved') return 'solved';
	if (bucket === 'unsolved_capability') return 'capability';
	if (bucket === 'unsolved_task_defect') return 'defect';
	if (bucket === 'unsolved_blocked') return 'blocked';
	return 'all';
}

function formatStructured(val: unknown): string {
	if (val == null) return '';
	if (typeof val === 'string') return val;
	try {
		return JSON.stringify(val, null, 2);
	} catch {
		return String(val);
	}
}

/** Highlight `{placeholder}` spans as `.qa-ph` pills without interpreting HTML. */
function HighlightedTemplate({ text }: { text: string }) {
	const parts = text.split(/(\{[A-Za-z_][A-Za-z0-9_.-]*\})/g);
	return (
		<pre className="qa-pre txp-pre">
			<code>
				{parts.map((part, i) =>
					/^\{[A-Za-z_][A-Za-z0-9_.-]*\}$/.test(part) ? (
						<span key={i} className="qa-ph">
							⟨{part.slice(1, -1)}⟩
						</span>
					) : (
						<Fragment key={i}>{part}</Fragment>
					),
				)}
			</code>
		</pre>
	);
}

function BucketBadge({ bucket, lang }: { bucket: string; lang: Lang }) {
	const ex = ui[lang].bench.explorer;
	const map: Record<string, { label: string; cls: string }> = {
		solved: { label: ex.bucketSolved, cls: 'txp-b-solved' },
		capability: { label: ex.bucketCapability, cls: 'txp-b-capability' },
		defect: { label: ex.bucketDefect, cls: 'txp-b-defect' },
		blocked: { label: ex.bucketBlocked, cls: 'txp-b-blocked' },
		untested: { label: ex.bucketUntested, cls: 'txp-b-untested' },
	};
	const info = map[bucket] ?? { label: bucket, cls: 'txp-b-untested' };
	return <span className={`txp-bucket-pill ${info.cls}`}>{info.label}</span>;
}

function VerdictBadge({ passed, lang }: { passed: boolean | null; lang: Lang }) {
	const ex = ui[lang].bench.explorer;
	if (passed === true) return <span className="txp-verdict-pill txp-v-pass">{ex.verdictPass}</span>;
	if (passed === false) return <span className="txp-verdict-pill txp-v-fail">{ex.verdictFail}</span>;
	return <span className="txp-verdict-pill txp-v-unscored">{ex.verdictUnscored}</span>;
}

function MediaItemCard({ item, lang }: { item: TaskMediaItem; lang: Lang }) {
	const ex = ui[lang].bench.explorer;
	const [broken, setBroken] = useState(!item.exists);

	if (broken) {
		return (
			<div className="txp-media-fallback">
				<code>{item.path}</code>
				<span>{ex.mediaBroken}</span>
			</div>
		);
	}

	if (item.kind === 'image') {
		return (
			<figure className="txp-media-fig">
				<img src={item.url} alt={item.path} loading="lazy" onError={() => setBroken(true)} />
				<figcaption>
					<code>{item.path}</code>
				</figcaption>
			</figure>
		);
	}
	if (item.kind === 'audio') {
		return (
			<div className="txp-media-av">
				<code>{item.path}</code>
				<audio controls preload="metadata" src={item.url} onError={() => setBroken(true)} />
			</div>
		);
	}
	if (item.kind === 'video') {
		return (
			<div className="txp-media-av">
				<code>{item.path}</code>
				<video controls preload="metadata" src={item.url} onError={() => setBroken(true)} />
			</div>
		);
	}
	return (
		<div className="txp-media-fallback">
			<code>{item.path}</code>
		</div>
	);
}

function ModelResponseCard({ resp, lang }: { resp: TaskModelResponse; lang: Lang }) {
	const ex = ui[lang].bench.explorer;
	const gradingEntries = resp.grading ? Object.entries(resp.grading).filter(([, v]) => v != null && v !== '') : [];

	return (
		<article className={`txp-resp-card ${resp.passed === true ? 'is-pass' : resp.passed === false ? 'is-fail' : 'is-unscored'}`}>
			<header className="txp-resp-head">
				<div className="txp-resp-model">
					<strong>{resp.model}</strong>
					{resp.attempt > 1 && <span className="bd-badge">{ex.attemptLabel(resp.attempt)}</span>}
					{resp.output_truncated && <span className="txp-trunc-pill">{ex.truncatedBadge}</span>}
				</div>
				<div className="txp-resp-meta">
					<VerdictBadge passed={resp.passed} lang={lang} />
					<span className="bd-num">{resp.status}</span>
					{resp.latency_s !== null && <span className="bd-num">{resp.latency_s.toFixed(2)}s</span>}
				</div>
			</header>

			{resp.answer_extracted !== null && resp.answer_extracted !== '' && (
				<div className="txp-resp-block">
					<span className="txp-sub-label">{ex.extractedLabel}</span>
					<pre className="txp-code-mini">{resp.answer_extracted}</pre>
				</div>
			)}

			{resp.answer_raw && (
				<details className="txp-details">
					<summary>{ex.rawAnswerToggle}</summary>
					<pre className="qa-pre txp-pre-sm">{resp.answer_raw}</pre>
				</details>
			)}

			{resp.judge_response && (
				<details className="txp-details">
					<summary>{ex.judgeResponseToggle}</summary>
					<pre className="qa-pre txp-pre-sm">{resp.judge_response}</pre>
				</details>
			)}

			{gradingEntries.length > 0 && (
				<div className="txp-resp-block">
					<span className="txp-sub-label">{ex.gradingDetailLabel}</span>
					<div className="qa-fields">
						{gradingEntries.map(([k, v]) => (
							<span key={k} className="qa-field-chip">
								<code>{k}</code>
								<small className="bd-num">{typeof v === 'object' ? JSON.stringify(v) : String(v)}</small>
							</span>
						))}
					</div>
				</div>
			)}

			{resp.error && (
				<div className="txp-resp-error">
					<strong>{ex.errorLabel}</strong>
					<code>{resp.error}</code>
				</div>
			)}
		</article>
	);
}

function WalkthroughView({
	walkthrough,
	fallbackProtocol,
	lang,
}: {
	walkthrough: QaWalkthrough | null;
	fallbackProtocol: ProtocolSpec | null;
	lang: Lang;
}) {
	const ex = ui[lang].bench.explorer;
	const [verdictCase, setVerdictCase] = useState<VerdictCaseKey>('pass');

	if (!walkthrough && !fallbackProtocol) {
		return <p className="empty">{ex.walkthroughEmpty}</p>;
	}

	const inputShape =
		walkthrough?.input_shape ??
		(fallbackProtocol?.template?.shown && fallbackProtocol.template.text
			? fallbackProtocol.template.text
			: fallbackProtocol
				? `[${fallbackProtocol.interaction.type} · ${fallbackProtocol.modalities.join(', ')}] ${fallbackProtocol.fields.map((f) => `{${f.name}}`).join(', ')}`
				: '');
	const shapeSource = walkthrough?.shape_source ?? 'protocol_schema';
	const modalities = walkthrough?.modalities ?? fallbackProtocol?.modalities ?? ['text'];
	const expectedFormat = walkthrough?.expected_format ?? (fallbackProtocol ? fallbackProtocol.answer : null);
	const gradingRule = walkthrough?.grading_rule ?? (fallbackProtocol ? fallbackProtocol.grader : null);
	const traces = walkthrough?.synthetic_traces;
	const activeTrace: QaSyntheticTrace | null = traces
		? verdictCase === 'pass'
			? traces.pass_example
			: verdictCase === 'fail'
				? traces.fail_example
				: traces.hedge_example
		: null;

	const gradingParams = Object.entries(gradingRule?.params ?? {});

	return (
		<div className="txp-walkthrough">
			{/* 1. Input Prompt Template */}
			<div className="txp-card">
				<div className="txp-card-head">
					<h3>{ex.inputTemplateTitle}</h3>
					<div className="txp-inline-badges">
						{walkthrough?.catalog_id && <code className="txp-cat-code">{walkthrough.catalog_id}</code>}
						<span className="bd-badge">
							{shapeSource === 'gated_template' ? ex.shapeSourceTemplate : ex.shapeSourceSchema}
						</span>
						{modalities.map((m) => (
							<span key={m} className="bd-badge">
								{m}
							</span>
						))}
					</div>
				</div>
				<HighlightedTemplate text={inputShape} />
			</div>

			{/* 2. Expected Answer Format + Exact Judging Rule */}
			<div className="txp-two-col">
				{expectedFormat && (
					<div className="txp-card">
						<div className="txp-card-head">
							<h3>{ex.expectedFormatTitle}</h3>
							<code className="qa-ph">{expectedFormat.extract}</code>
						</div>
						{expectedFormat.pattern && (
							<p className="txp-pattern-line">
								<span>{ex.patternLabel}:</span> <code>{expectedFormat.pattern}</code>
							</p>
						)}
						{expectedFormat.doc && <p className="qa-doc">{resolveDoc(expectedFormat.doc, lang)}</p>}
					</div>
				)}
				{gradingRule && (
					<div className="txp-card">
						<div className="txp-card-head">
							<h3>{ex.gradingRuleTitle}</h3>
							<code className="qa-ph">{gradingRule.type}</code>
						</div>
						{gradingRule.doc && <p className="qa-doc">{resolveDoc(gradingRule.doc, lang)}</p>}
						{gradingParams.length > 0 && (
							<div className="qa-fields" style={{ marginTop: '0.45rem' }}>
								{gradingParams.map(([k, v]) => (
									<span key={k} className="qa-field-chip">
										<code>{k}</code>
										<small className="bd-num">{String(v)}</small>
									</span>
								))}
							</div>
						)}
					</div>
				)}
			</div>

			{/* 3. Interactive 3-Case Verdict Switcher (Pass / Fail / Hedge) */}
			{activeTrace && (
				<div className="txp-card txp-verdict-box">
					<div className="txp-card-head">
						<div>
							<h3>{ex.verdictSwitcherTitle}</h3>
							<span className="txp-synth-note">{ex.verdictSyntheticBadge}</span>
						</div>
						<div className="lb2-sub-tabs" role="tablist" aria-label={ex.verdictSwitcherTitle}>
							{(['pass', 'fail', 'hedge'] as const).map((k) => (
								<button
									key={k}
									type="button"
									role="tab"
									aria-selected={verdictCase === k}
									className={`lb2-sub-tab txp-case-tab txp-case-${k}${verdictCase === k ? ' active' : ''}`}
									onClick={() => setVerdictCase(k)}
								>
									<i className={`txp-case-dot txp-dot-${k}`} aria-hidden="true" />
									{ex.verdictCases[k]}
								</button>
							))}
						</div>
					</div>

					<div className="txp-flow-grid" role="tabpanel">
						<div className="txp-flow-step">
							<span className="txp-step-label">01 · {ex.stepModelOutput}</span>
							<pre className="txp-code-mini">{activeTrace.model_reply}</pre>
						</div>
						<div className="txp-flow-step">
							<span className="txp-step-label">02 · {ex.stepExtracted}</span>
							{activeTrace.extracted !== null ? (
								<pre className="txp-code-mini">{activeTrace.extracted}</pre>
							) : (
								<p className="txp-null-val">{ex.notExtracted}</p>
							)}
						</div>
						<div className="txp-flow-step">
							<span className="txp-step-label">03 · {ex.stepVerdict}</span>
							<div className="txp-verdict-detail">
								<VerdictBadge passed={activeTrace.verdict.passed} lang={lang} />
								<code className="txp-reason-code">{activeTrace.verdict.reason}</code>
							</div>
						</div>
					</div>
				</div>
			)}
		</div>
	);
}

function StaticAuditedIndex({
	boot,
	id,
	notableTasks,
	evolution,
	lang,
	bucket,
	onBucketChange,
}: {
	boot: PageBootstrap;
	id: string;
	notableTasks: QaNotableTask[];
	evolution: BenchmarkDetailFeedV2['evolution'] | null;
	lang: Lang;
	bucket: BrowserBucketKey;
	onBucketChange: (b: BrowserBucketKey) => void;
}) {
	const ex = ui[lang].bench.explorer;
	const b = ui[lang].bench;
	const [q, setQ] = useState('');
	const [expandedId, setExpandedId] = useState<string | null>(null);
	const [loadFull, setLoadFull] = useState(false);

	const hasShard = Boolean(evolution?.tasks_file);
	const { data: shardFeed, loading: shardLoading } = useBenchmarkTasks(boot, id, hasShard && loadFull, 0);

	// Merge pointer-only notable_tasks + evolution.tasks_inline + optional lazy shard rows
	const allTasks = useMemo(() => {
		const byId = new Map<string, QaNotableTask>();
		for (const item of notableTasks) {
			byId.set(item.task_id, item);
		}
		const extraRows = [...(evolution?.tasks_inline ?? []), ...(shardFeed?.rows ?? [])];
		for (const r of extraRows) {
			if (byId.has(r.task_id)) continue;
			const bk: QaNotableTask['bucket'] =
				r.status === 'graduated' ? 'solved' : r.status === 'active' ? 'capability' : 'defect';
			byId.set(r.task_id, {
				task_id: r.task_id,
				catalog_id: r.catalog_id,
				bucket: bk,
				status: r.status,
				diagnosis: r.failure_category || (b.evoStatus[r.status] ?? r.status),
				resolution_days: r.survival_days ?? null,
				first_solver: r.first_solver,
			});
		}
		return Array.from(byId.values());
	}, [notableTasks, evolution?.tasks_inline, shardFeed?.rows, b.evoStatus]);

	const counts = useMemo(() => {
		const c: Record<string, number> = { all: allTasks.length, solved: 0, capability: 0, defect: 0, blocked: 0 };
		for (const item of allTasks) {
			if (item.bucket in c) c[item.bucket]++;
		}
		return c;
	}, [allTasks]);

	const filtered = useMemo(() => {
		const needle = q.trim().toLowerCase();
		return allTasks.filter((item) => {
			if (bucket !== 'all' && item.bucket !== bucket) return false;
			if (needle && !item.task_id.toLowerCase().includes(needle) && !item.diagnosis.toLowerCase().includes(needle)) {
				return false;
			}
			return true;
		});
	}, [allTasks, bucket, q]);

	const filterOrder: { key: BrowserBucketKey; label: string }[] = [
		{ key: 'all', label: ex.bucketAll },
		{ key: 'solved', label: ex.bucketSolved },
		{ key: 'capability', label: ex.bucketCapability },
		{ key: 'defect', label: ex.bucketDefect },
		{ key: 'blocked', label: ex.bucketBlocked },
	];

	return (
		<div className="txp-audited">
			<div className="txp-controls-row">
				<div className="ops-chip-group" role="group" aria-label={ex.tabAudited}>
					{filterOrder.map((f) => (
						<button
							key={f.key}
							type="button"
							aria-pressed={bucket === f.key}
							className={`ops-tab-btn${bucket === f.key ? ' active' : ''}`}
							onClick={() => onBucketChange(f.key)}
						>
							{f.label} <span className="txp-chip-cnt">{counts[f.key] ?? 0}</span>
						</button>
					))}
				</div>
				<div className="ops-search-box txp-search">
					<SearchIcon size={14} />
					<input
						type="search"
						placeholder={ex.searchTaskPlaceholder}
						value={q}
						onChange={(e) => setQ(e.target.value)}
						aria-label={ex.searchTaskPlaceholder}
					/>
				</div>
			</div>

			{filtered.length === 0 ? (
				<p className="empty">{ex.noNotableTasks}</p>
			) : (
				<ul className="txp-notable-list">
					{filtered.map((item) => {
						const isOpen = expandedId === item.task_id;
						return (
							<li key={`${item.catalog_id}:${item.task_id}`} className={`txp-notable-item${isOpen ? ' is-open' : ''}`}>
								<button
									type="button"
									className="txp-notable-btn"
									aria-expanded={isOpen}
									onClick={() => setExpandedId(isOpen ? null : item.task_id)}
								>
									<span className="txp-notable-main">
										<code className="txp-tid">{item.task_id}</code>
										<BucketBadge bucket={item.bucket} lang={lang} />
										<span className="bd-badge">{b.evoStatus[item.status] || item.status}</span>
									</span>
									<span className="txp-notable-right">
										{item.first_solver && <span className="bd-num">{b.evoFirstSolver(item.first_solver)}</span>}
										{item.resolution_days !== null && (
											<span className="bd-num">{ex.resolutionDays(item.resolution_days)}</span>
										)}
										<span className="txp-chev" aria-hidden="true">
											{isOpen ? '▾' : '▸'}
										</span>
									</span>
								</button>
								{isOpen && (
									<div className="txp-notable-body">
										<p className="txp-diag">
											<strong>{ex.diagnosisLabel}: </strong>
											{item.diagnosis}
										</p>
										<div className="txp-notable-meta">
											<span>
												{ex.catalogLabel}: <code>{item.catalog_id}</code>
											</span>
											{item.errata_id && (
												<a href="#ledger" className="txp-errata-link">
													{ex.errataRefLabel}: <code>{item.errata_id}</code> ↗
												</a>
											)}
										</div>
									</div>
								)}
							</li>
						);
					})}
				</ul>
			)}

			{hasShard && !loadFull && (
				<button type="button" className="db-ctrl-btn" onClick={() => setLoadFull(true)} style={{ marginTop: '0.65rem' }}>
					{ex.loadFullIndex(shardFeed?.total ?? allTasks.length)}
				</button>
			)}
			{shardLoading && <p className="tonal-muted">{ex.loadingTasks}</p>}
		</div>
	);
}

function LiveConsoleBrowser({
	id,
	lang,
	bucket,
	onBucketChange,
}: {
	id: string;
	lang: Lang;
	bucket: BrowserBucketKey;
	onBucketChange: (b: BrowserBucketKey) => void;
}) {
	const t = ui[lang];
	const ex = t.bench.explorer;
	const [searchInput, setSearchInput] = useState('');
	const [debouncedQ, setDebouncedQ] = useState('');
	const [page, setPage] = useState(1);
	const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null);
	const [copiedPull, setCopiedPull] = useState(false);

	useEffect(() => {
		const timer = window.setTimeout(() => {
			setDebouncedQ(searchInput);
			setPage(1);
		}, 220);
		return () => window.clearTimeout(timer);
	}, [searchInput]);

	useEffect(() => {
		setPage(1);
	}, [bucket]);

	const { data: browser, loading: listLoading, error: listError } = useTasksBrowser(id, true, {
		bucket,
		q: debouncedQ,
		page,
		pageSize: 25,
	});

	// Auto-select first task when page loads and current selection is not in current rows
	useEffect(() => {
		const rows = browser?.rows ?? [];
		if (rows.length === 0) {
			setSelectedTaskId(null);
			return;
		}
		if (!selectedTaskId || !rows.some((r) => r.task_id === selectedTaskId)) {
			setSelectedTaskId(rows[0].task_id);
		}
	}, [browser?.rows, selectedTaskId]);

	const { data: detail, loading: detailLoading, error: detailError } = useTaskDetail(id, selectedTaskId, true);

	const filterOrder: { key: BrowserBucketKey; label: string }[] = [
		{ key: 'all', label: ex.bucketAll },
		{ key: 'solved', label: ex.bucketSolved },
		{ key: 'capability', label: ex.bucketCapability },
		{ key: 'defect', label: ex.bucketDefect },
		{ key: 'blocked', label: ex.bucketBlocked },
		{ key: 'untested', label: ex.bucketUntested },
	];

	const copyPull = (cmd: string) => {
		navigator.clipboard?.writeText(cmd);
		setCopiedPull(true);
		window.setTimeout(() => setCopiedPull(false), 1500);
	};

	return (
		<div className="txp-live">
			{browser && !browser.materialized && browser.pull_cmd && (
				<div className="txp-pull-banner" role="status">
					<div>
						<strong>{ex.notMaterializedTitle}</strong>
						<p>{ex.notMaterializedDesc}</p>
					</div>
					<div className="txp-cmd-row">
						<code>$ {browser.pull_cmd}</code>
						<button type="button" className="sig-inline-action" onClick={() => copyPull(browser.pull_cmd!)}>
							{copiedPull ? <CheckIcon size={13} /> : <CopyIcon size={13} />}
							<span>{copiedPull ? t.start.copied : t.start.copy}</span>
						</button>
					</div>
				</div>
			)}

			<div className="txp-controls-row">
				<div className="ops-chip-group" role="group" aria-label={ex.tabLiveBrowser}>
					{filterOrder.map((f) => (
						<button
							key={f.key}
							type="button"
							aria-pressed={bucket === f.key}
							className={`ops-tab-btn${bucket === f.key ? ' active' : ''}`}
							onClick={() => onBucketChange(f.key)}
						>
							{f.label}{' '}
							<span className="txp-chip-cnt">{browser?.bucket_counts?.[f.key] ?? 0}</span>
						</button>
					))}
				</div>
				<div className="ops-search-box txp-search">
					<SearchIcon size={14} />
					<input
						type="search"
						placeholder={ex.searchTaskPlaceholder}
						value={searchInput}
						onChange={(e) => setSearchInput(e.target.value)}
						aria-label={ex.searchTaskPlaceholder}
					/>
				</div>
			</div>

			{listError && <p className="error-note">{listError}</p>}

			<div className="txp-split">
				{/* Left / Top Task List */}
				<div className="txp-list-pane">
					<div className="txp-list-head">
						<span className="bd-num">{ex.totalTasksLabel(browser?.total ?? 0)}</span>
						{browser && browser.total_pages > 1 && (
							<div className="txp-pager">
								<button
									type="button"
									className="db-ctrl-btn"
									disabled={page <= 1}
									onClick={() => setPage((p) => Math.max(1, p - 1))}
								>
									{ex.prevPage}
								</button>
								<span className="bd-num">{ex.pageInfo(browser.page, browser.total_pages)}</span>
								<button
									type="button"
									className="db-ctrl-btn"
									disabled={page >= browser.total_pages}
									onClick={() => setPage((p) => Math.min(browser.total_pages, p + 1))}
								>
									{ex.nextPage}
								</button>
							</div>
						)}
					</div>

					{listLoading && !browser ? (
						<p className="tonal-muted">{ex.loadingTasks}</p>
					) : !browser || browser.rows.length === 0 ? (
						<p className="empty">{ex.noLiveTasks}</p>
					) : (
						<ul className="txp-task-list">
							{browser.rows.map((row) => {
								const active = row.task_id === selectedTaskId;
								return (
									<li key={`${row.catalog_id}:${row.task_id}`}>
										<button
											type="button"
											className={`txp-task-row${active ? ' is-selected' : ''}`}
											aria-current={active ? 'true' : undefined}
											onClick={() => setSelectedTaskId(row.task_id)}
										>
											<div className="txp-row-top">
												<code className="txp-tid">{row.task_id}</code>
												<BucketBadge bucket={row.bucket} lang={lang} />
											</div>
											{row.question_preview && <p className="txp-row-preview">{row.question_preview}</p>}
											<div className="txp-row-foot">
												{row.subtask && <span className="bd-badge">{row.subtask}</span>}
												{row.has_media && <span className="bd-badge">media</span>}
												{row.model_verdicts.length > 0 && (
													<span className="txp-verdict-dots">
														{row.model_verdicts.slice(0, 6).map((v) => (
															<i
																key={v.model}
																className={`txp-vdot ${v.passed === true ? 'v-pass' : v.passed === false ? 'v-fail' : 'v-unsc'}`}
																title={`${v.model}: ${v.status}`}
															/>
														))}
													</span>
												)}
											</div>
										</button>
									</li>
								);
							})}
						</ul>
					)}
				</div>

				{/* Right / Bottom Detail Pane: Question + Media + Reference + Multi-Model Responses */}
				<div className="txp-detail-pane">
					{!selectedTaskId ? (
						<p className="empty">{ex.selectTaskPrompt}</p>
					) : detailLoading && (!detail || detail.task_id !== selectedTaskId) ? (
						<p className="tonal-muted">{ex.loadingDetail}</p>
					) : detailError ? (
						<p className="error-note">{detailError}</p>
					) : detail ? (
						<div className="txp-detail-body">
							<header className="txp-detail-head">
								<div className="txp-detail-ids">
									<code className="txp-detail-tid">{detail.task_id}</code>
									<BucketBadge bucket={detail.bucket} lang={lang} />
									<span className="bd-badge">{detail.status}</span>
									{detail.subtask && <span className="bd-badge">{detail.subtask}</span>}
								</div>
								<div className="txp-inline-badges">
									<code className="txp-cat-code">{detail.catalog_id}</code>
									{detail.modalities.map((m) => (
										<span key={m} className="bd-badge">
											{m}
										</span>
									))}
								</div>
							</header>

							{/* Question / Prompt */}
							<div className="txp-card">
								<div className="txp-card-head">
									<h3>{ex.questionHeading}</h3>
								</div>
								{detail.question ? (
									<pre className="qa-pre txp-q-pre">{detail.question}</pre>
								) : (
									<p className="tonal-muted">{ex.notMaterializedTitle}</p>
								)}
							</div>

							{/* Inline Media */}
							{detail.media && detail.media.length > 0 && (
								<div className="txp-card">
									<div className="txp-card-head">
										<h3>{ex.mediaHeading}</h3>
									</div>
									<div className="txp-media-grid">
										{detail.media.map((m, idx) => (
											<MediaItemCard key={`${m.path}-${idx}`} item={m} lang={lang} />
										))}
									</div>
								</div>
							)}

							{/* Collapsible Reference Answer / Unit Tests / Rubric */}
							{(detail.reference != null || detail.rubric != null || detail.unit_tests != null) && (
								<details className="txp-ref-details">
									<summary>{ex.referenceHeading}</summary>
									<div className="txp-ref-body">
										{detail.reference != null && (
											<div>
												<span className="txp-sub-label">{ex.referenceLabel}</span>
												<pre className="qa-pre txp-pre-sm">{formatStructured(detail.reference)}</pre>
											</div>
										)}
										{detail.rubric != null && (
											<div>
												<span className="txp-sub-label">{ex.rubricLabel}</span>
												<pre className="qa-pre txp-pre-sm">{formatStructured(detail.rubric)}</pre>
											</div>
										)}
										{detail.unit_tests != null && (
											<div>
												<span className="txp-sub-label">{ex.unitTestsLabel}</span>
												<pre className="qa-pre txp-pre-sm">{formatStructured(detail.unit_tests)}</pre>
											</div>
										)}
									</div>
								</details>
							)}

							{/* SOTA / Errata metadata if present */}
							{(detail.sota_state || (detail.errata && detail.errata.length > 0)) && (
								<div className="txp-meta-strip">
									{detail.sota_state && (
										<span>
											<strong>{ex.sotaStateLabel}: </strong>
											<code>{detail.sota_state.status || '—'}</code>
											{detail.sota_state.first_solver && ` · ${detail.sota_state.first_solver}`}
										</span>
									)}
									{detail.errata?.length > 0 && (
										<span>
											<strong>{ex.errataNotesLabel}: </strong>
											{detail.errata.map((e, i) => (
												<code key={i} style={{ marginRight: '0.4rem' }}>
													{e.id || e.category || e.disposition}
												</code>
											))}
										</span>
									)}
								</div>
							)}

							{/* Side-by-Side Model Responses */}
							<div className="txp-responses">
								<h3 className="txp-resp-title">{ex.responsesHeading(detail.model_responses.length)}</h3>
								{detail.model_responses.length === 0 ? (
									<p className="empty">{ex.noResponses}</p>
								) : (
									<div className="txp-resp-grid">
										{detail.model_responses.map((resp, idx) => (
											<ModelResponseCard
												key={`${resp.model}:${resp.attempt}:${resp.run_id ?? idx}`}
												resp={resp}
												lang={lang}
											/>
										))}
									</div>
								)}
							</div>
						</div>
					) : null}
				</div>
			</div>
		</div>
	);
}

export function TaskExplorer({
	boot,
	id,
	mode,
	qaShowcase,
	protocols,
	evolution,
	entryIds,
	selectedTaxonomyBucket,
	lang,
	loading,
}: {
	boot: PageBootstrap;
	id: string;
	mode: DataMode;
	qaShowcase: QaShowcase | null;
	protocols: ProtocolSpec[];
	evolution: BenchmarkDetailFeedV2['evolution'] | null;
	entryIds: string[];
	selectedTaxonomyBucket: OutcomeBucketKey | null;
	lang: Lang;
	loading: boolean;
}) {
	const t = ui[lang];
	const ex = t.bench.explorer;
	const isLive = mode === 'live';

	const [staticTab, setStaticTab] = useState<StaticSubTab>('walkthrough');
	const [liveTab, setLiveTab] = useState<LiveSubTab>('live_browser');
	const [bucket, setBucket] = useState<BrowserBucketKey>('all');
	const [copiedCli, setCopiedCli] = useState(false);

	// Sync external click from OutcomeTaxonomyBand directly into Explorer bucket & task tab
	useEffect(() => {
		if (!selectedTaxonomyBucket) return;
		const mapped = mapTaxonomyToBrowserBucket(selectedTaxonomyBucket);
		setBucket(mapped);
		if (isLive) {
			setLiveTab('live_browser');
		} else {
			setStaticTab('audited');
		}
	}, [selectedTaxonomyBucket, isLive]);

	const selectTarget = entryIds[0] || id;
	const platformCmd = `dynbench data pull --select ${selectTarget} && dynbench console`;

	const copyPlatformCmd = () => {
		navigator.clipboard?.writeText(platformCmd);
		setCopiedCli(true);
		window.setTimeout(() => setCopiedCli(false), 1500);
	};

	const notableCount = (qaShowcase?.notable_tasks?.length ?? 0) + (evolution?.tasks_inline?.length ?? 0);

	return (
		<section id="explorer" className="bd-section txp-section" aria-labelledby="bd-explorer-title">
			<div className="bd-section-head">
				<div>
					<span className="db-eyebrow">{ex.eyebrow}</span>
					<h2 id="bd-explorer-title" className="viz-title">
						{ex.title}
					</h2>
					<p className="viz-sub">{isLive ? ex.subLive : ex.subStatic}</p>
				</div>
				<span className={`bd-badge ${isLive ? 'bd-live' : 'bd-pointer'}`}>
					{isLive ? ex.modeLiveBadge : ex.modeStaticBadge}
				</span>
			</div>

			{loading ? (
				<p className="empty">{t.bench.loading}</p>
			) : isLive ? (
				<>
					<div className="ops-tabs txp-tabs" role="tablist" aria-label={ex.title}>
						<button
							type="button"
							role="tab"
							aria-selected={liveTab === 'live_browser'}
							className={`ops-tab-btn${liveTab === 'live_browser' ? ' active' : ''}`}
							onClick={() => setLiveTab('live_browser')}
						>
							{ex.tabLiveBrowser}
						</button>
						<button
							type="button"
							role="tab"
							aria-selected={liveTab === 'walkthrough'}
							className={`ops-tab-btn${liveTab === 'walkthrough' ? ' active' : ''}`}
							onClick={() => setLiveTab('walkthrough')}
						>
							{ex.tabWalkthrough}
						</button>
					</div>

					<div role="tabpanel">
						{liveTab === 'live_browser' ? (
							<LiveConsoleBrowser id={id} lang={lang} bucket={bucket} onBucketChange={setBucket} />
						) : (
							<WalkthroughView
								walkthrough={qaShowcase?.walkthrough ?? null}
								fallbackProtocol={protocols[0] ?? null}
								lang={lang}
							/>
						)}
					</div>
				</>
			) : (
				<>
					<div className="ops-tabs txp-tabs" role="tablist" aria-label={ex.title}>
						<button
							type="button"
							role="tab"
							aria-selected={staticTab === 'walkthrough'}
							className={`ops-tab-btn${staticTab === 'walkthrough' ? ' active' : ''}`}
							onClick={() => setStaticTab('walkthrough')}
						>
							{ex.tabWalkthrough}
						</button>
						<button
							type="button"
							role="tab"
							aria-selected={staticTab === 'audited'}
							className={`ops-tab-btn${staticTab === 'audited' ? ' active' : ''}`}
							onClick={() => setStaticTab('audited')}
						>
							{ex.tabAudited}
							{notableCount > 0 && <span className="txp-chip-cnt">{notableCount}</span>}
						</button>
					</div>

					<div role="tabpanel">
						{staticTab === 'walkthrough' ? (
							<WalkthroughView
								walkthrough={qaShowcase?.walkthrough ?? null}
								fallbackProtocol={protocols[0] ?? null}
								lang={lang}
							/>
						) : (
							<StaticAuditedIndex
								boot={boot}
								id={id}
								notableTasks={qaShowcase?.notable_tasks ?? []}
								evolution={evolution}
								lang={lang}
								bucket={bucket}
								onBucketChange={setBucket}
							/>
						)}
					</div>

					{/* Compact Platform Mode Banner */}
					<div className="txp-platform-banner">
						<div className="txp-platform-copy">
							<strong>{ex.platformBannerTitle}</strong>
							<p>{ex.platformBannerDesc}</p>
						</div>
						<div className="txp-cmd-row">
							<code>$ {platformCmd}</code>
							<button type="button" className="sig-inline-action" onClick={copyPlatformCmd}>
								{copiedCli ? <CheckIcon size={13} /> : <CopyIcon size={13} />}
								<span>{copiedCli ? t.start.copied : t.start.copy}</span>
							</button>
						</div>
					</div>
				</>
			)}
		</section>
	);
}
