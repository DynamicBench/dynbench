// Live `dynbench console` task inspector, extracted from the retired TaskExplorer. Renders the full local payload
// (prompt, media, gold reference / rubric / tests, side-by-side raw model responses with verdicts and judge
// reasoning). Only ever fed by `/api/*` on localhost: GitHub Pages never reaches these components with data.
import { useEffect, useState, type ReactNode } from 'react';
import { ui, type Lang } from '../../i18n/ui';
import {
	useTaskDetail,
	useTasksBrowser,
	type BrowserBucketKey,
	type DataMode,
	type TaskDetailFeed,
	type TaskMediaItem,
	type TaskModelResponse,
} from '../dataClient';
import { SearchIcon } from '../Icons';
import { CommandLine } from './CopyButton';
import './inspector.css';

function formatStructured(val: unknown): string {
	if (val == null) return '';
	if (typeof val === 'string') return val;
	try {
		return JSON.stringify(val, null, 2);
	} catch {
		return String(val);
	}
}

export function BucketBadge({ bucket, lang }: { bucket: string; lang: Lang }) {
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
	useEffect(() => {
		setBroken(!item.exists);
	}, [item.url, item.exists]);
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
	if (item.kind === 'audio' || item.kind === 'video') {
		return (
			<div className="txp-media-av">
				<code>{item.path}</code>
				{item.kind === 'audio' ? (
					<audio controls preload="metadata" src={item.url} onError={() => setBroken(true)} />
				) : (
					<video controls preload="metadata" src={item.url} onError={() => setBroken(true)} />
				)}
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

/** Question, media, reference / rubric / tests and side-by-side responses of one locally materialized task. */
export function TaskPayloadView({ detail, lang, compact = false }: { detail: TaskDetailFeed; lang: Lang; compact?: boolean }) {
	const ex = ui[lang].bench.explorer;
	return (
		<div className="txp-detail-body">
			{!compact && (
				<header className="txp-detail-head">
					<div className="txp-detail-ids">
						<code className="txp-detail-tid">{detail.task_id}</code>
						<BucketBadge bucket={detail.bucket} lang={lang} />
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
			)}
			{!detail.materialized && detail.pull_cmd && (
				<div className="txp-pull-banner" role="status">
					<div>
						<strong>{ex.notMaterializedTitle}</strong>
						<p>{ex.notMaterializedDesc}</p>
					</div>
					<CommandLine cmd={detail.pull_cmd} label={ui[lang].start.copy} copiedLabel={ui[lang].start.copied} />
				</div>
			)}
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
			{detail.media && detail.media.length > 0 && (
				<div className="txp-card">
					<div className="txp-card-head">
						<h3>{ex.mediaHeading}</h3>
					</div>
					<div className="txp-media-grid">
						{detail.media.map((m) => (
							<MediaItemCard key={`${detail.task_id}:${m.url}`} item={m} lang={lang} />
						))}
					</div>
				</div>
			)}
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
			{detail.errata?.length > 0 && (
				<div className="txp-meta-strip">
					<span>
						<strong>{ex.errataNotesLabel}: </strong>
						{detail.errata.map((e, i) => (
							<code key={i} style={{ marginRight: '0.4rem' }}>
								{e.id || e.category || e.defect_category || e.disposition}
							</code>
						))}
					</span>
				</div>
			)}
			<div className="txp-responses">
				<h3 className="txp-resp-title">{ex.responsesHeading(detail.model_responses.length)}</h3>
				{detail.model_responses.length === 0 ? (
					<p className="empty">{ex.noResponses}</p>
				) : (
					<div className="txp-resp-grid">
						{detail.model_responses.map((resp, idx) => (
							<ModelResponseCard key={`${resp.model}:${resp.attempt}:${resp.run_id ?? idx}`} resp={resp} lang={lang} />
						))}
					</div>
				)}
			</div>
		</div>
	);
}

/**
 * Live single-task inspector used inside the TaskDrawer. Keeps the last good payload visible when the console
 * goes transiently `offline` (the hook only refetches while `mode === 'live'`).
 */
export function LiveTaskInspector({
	familyId,
	taskId,
	mode,
	lang,
	fallback = null,
}: {
	familyId: string;
	taskId: string;
	mode: DataMode;
	lang: Lang;
	/** Rendered when the console cannot serve the task (e.g. data not pulled yet): the static pointer card. */
	fallback?: ReactNode;
}) {
	const d = ui[lang].sf.drawer;
	const { data, loading, error } = useTaskDetail(familyId, taskId, mode === 'live');
	const current = data && data.task_id === taskId ? data : null;
	return (
		<div className="txp-host v6-live">
			{mode === 'offline' && current && (
				<p className="v6-live-note" role="status">
					{d.liveOffline}
				</p>
			)}
			{!current && loading && <p className="v6-muted">{d.liveLoading}</p>}
			{!current && !loading && error && (
				<>
					<p className="v6-live-note">{d.liveError}</p>
					{fallback}
				</>
			)}
			{current && <TaskPayloadView detail={current} lang={lang} compact />}
		</div>
	);
}

/** Live paginated browser of every local task with a split-pane payload view (detail page, console mode only). */
export function LiveTaskBrowser({ familyId, mode, lang }: { familyId: string; mode: DataMode; lang: Lang }) {
	const ex = ui[lang].bench.explorer;
	const enabled = mode === 'live';
	const [bucket, setBucket] = useState<BrowserBucketKey>('all');
	const [searchInput, setSearchInput] = useState('');
	const [q, setQ] = useState('');
	const [page, setPage] = useState(1);
	const [selected, setSelected] = useState<string | null>(null);

	useEffect(() => {
		const timer = window.setTimeout(() => {
			setQ(searchInput);
			setPage(1);
		}, 220);
		return () => window.clearTimeout(timer);
	}, [searchInput]);
	useEffect(() => setPage(1), [bucket]);

	const { data: browser, loading, error } = useTasksBrowser(familyId, enabled, { bucket, q, page, pageSize: 25 });
	useEffect(() => {
		const rows = browser?.rows ?? [];
		if (rows.length === 0) return setSelected(null);
		if (!selected || !rows.some((r) => r.task_id === selected)) setSelected(rows[0].task_id);
	}, [browser?.rows, selected]);
	const { data: detail, loading: detailLoading, error: detailError } = useTaskDetail(familyId, selected, enabled);

	const filters: { key: BrowserBucketKey; label: string }[] = [
		{ key: 'all', label: ex.bucketAll },
		{ key: 'solved', label: ex.bucketSolved },
		{ key: 'capability', label: ex.bucketCapability },
		{ key: 'defect', label: ex.bucketDefect },
		{ key: 'blocked', label: ex.bucketBlocked },
		{ key: 'untested', label: ex.bucketUntested },
	];

	return (
		<div className="txp-host txp-live">
			<div className="txp-controls-row">
				<div className="ops-chip-group" role="group" aria-label={ex.tabLiveBrowser}>
					{filters.map((f) => (
						<button
							key={f.key}
							type="button"
							aria-pressed={bucket === f.key}
							className={`ops-tab-btn${bucket === f.key ? ' active' : ''}`}
							onClick={() => setBucket(f.key)}
						>
							{f.label} <span className="txp-chip-cnt">{browser?.bucket_counts?.[f.key] ?? 0}</span>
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
			{error && <p className="error-note">{error}</p>}
			<div className="txp-split">
				<div className="txp-list-pane">
					<div className="txp-list-head">
						<span className="bd-num">{ex.totalTasksLabel(browser?.total ?? 0)}</span>
						{browser && browser.total_pages > 1 && (
							<div className="txp-pager">
								<button type="button" className="db-ctrl-btn" disabled={page <= 1} onClick={() => setPage((p) => Math.max(1, p - 1))}>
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
					{loading && !browser ? (
						<p className="tonal-muted">{ex.loadingTasks}</p>
					) : !browser || browser.rows.length === 0 ? (
						<p className="empty">{ex.noLiveTasks}</p>
					) : (
						<ul className="txp-task-list">
							{browser.rows.map((row) => {
								const active = row.task_id === selected;
								return (
									<li key={`${row.catalog_id}:${row.task_id}`}>
										<button
											type="button"
											className={`txp-task-row${active ? ' is-selected' : ''}`}
											aria-current={active ? 'true' : undefined}
											onClick={() => setSelected(row.task_id)}
										>
											<div className="txp-row-top">
												<code className="txp-tid">{row.task_id}</code>
												<BucketBadge bucket={row.bucket} lang={lang} />
											</div>
											{row.question_preview && <p className="txp-row-preview">{row.question_preview}</p>}
											<div className="txp-row-foot">
												{row.subtask && <span className="bd-badge">{row.subtask}</span>}
												{row.has_media && <span className="bd-badge">{ex.mediaBadge}</span>}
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
				<div className="txp-detail-pane">
					{!selected ? (
						<p className="empty">{ex.selectTaskPrompt}</p>
					) : detailLoading && (!detail || detail.task_id !== selected) ? (
						<p className="tonal-muted">{ex.loadingDetail}</p>
					) : detailError ? (
						<p className="error-note">{detailError}</p>
					) : detail ? (
						<TaskPayloadView detail={detail} lang={lang} />
					) : null}
				</div>
			</div>
		</div>
	);
}
