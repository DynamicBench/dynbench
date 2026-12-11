import { useEffect, useState, type KeyboardEvent } from 'react';
import { ui, type Lang } from '../../i18n/ui';
import type { DetailIdentity, GatedText, ProtocolSpec, SkeletonSpec } from '../dataClient';
import { HighlightedTemplate, resolveDoc } from '../format';

const INSPECTOR_TABS = ['prompt', 'judging', 'skeleton'] as const;
type InspectorTab = (typeof INSPECTOR_TABS)[number];

function repoFileUrl(repo: string, repoPath: string | null): string | null {
	if (!repo || !repoPath) return null;
	return `${repo.replace(/\/+$/, '')}/blob/main/${repoPath.replace(/^\/+/, '')}`;
}

function useIsCompactViewport(query = '(max-width: 760px)'): boolean {
	const [compact, setCompact] = useState(false);
	useEffect(() => {
		if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return;
		const mql = window.matchMedia(query);
		setCompact(mql.matches);
		const onChange = (e: MediaQueryListEvent) => setCompact(e.matches);
		mql.addEventListener('change', onChange);
		return () => mql.removeEventListener('change', onChange);
	}, [query]);
	return compact;
}

function TemplateView({
	title,
	gated,
	repo,
	lang,
}: {
	title: string;
	gated: GatedText | null;
	repo: string;
	lang: Lang;
}) {
	const b = ui[lang].bench;
	if (!gated) {
		return (
			<div className="qa-block">
				<h4>{title}</h4>
				<p className="empty">{b.protocolTemplateNone}</p>
			</div>
		);
	}
	const fileLink = repoFileUrl(repo, gated.repo_path);
	return (
		<div className="qa-block">
			<div className="qa-block-head">
				<h4>{title}</h4>
				<span className="bd-num">
					sha256 <code>{gated.sha256.slice(0, 12)}</code>
					{fileLink && (
						<>
							{' · '}
							<a href={fileLink} target="_blank" rel="noreferrer">
								{b.protocolViewInRepo}
							</a>
						</>
					)}
				</span>
			</div>
			{gated.shown && gated.text ? (
				<HighlightedTemplate text={gated.text} />
			) : (
				<div className="qa-gated">
					<strong>{b.protocolGatedTitle}</strong>
					<p>{b.protocolGatedReasons[gated.reason] || gated.reason}</p>
					{gated.placeholders.length > 0 && (
						<div className="qa-ph-list">
							{gated.placeholders.map((ph) => (
								<span key={ph} className="qa-ph">
									⟨{ph}⟩
								</span>
							))}
						</div>
					)}
				</div>
			)}
		</div>
	);
}

function SkeletonView({
	skeleton,
	selection,
	lang,
}: {
	skeleton: SkeletonSpec | null;
	selection: DetailIdentity['selection'];
	lang: Lang;
}) {
	const b = ui[lang].bench;
	return (
		<div className="qa-pane-body">
			<div className="qa-block">
				<div className="qa-block-head">
					<h4>{b.protocolSkeletonTitle}</h4>
					{skeleton && (
						<span className="bd-num">
							{b.protocolTaskIdPattern}: <code>{skeleton.task_id_pattern}</code> · {b.protocolRowsSampled(skeleton.rows_sampled)}
						</span>
					)}
				</div>
				{!skeleton || skeleton.fields.length === 0 ? (
					<p className="empty">{b.protocolSkeletonNone}</p>
				) : (
					<div className="table-wrap">
						<table className="db-table qa-skel-table">
							<thead>
								<tr>
									<th>{b.protocolColPath}</th>
									<th>{b.protocolColType}</th>
									<th>{b.protocolColLen}</th>
									<th>{b.protocolColPointer}</th>
								</tr>
							</thead>
							<tbody>
								{skeleton.fields.map((f) => (
									<tr key={f.path}>
										<td>
											<code>{f.path}</code>
										</td>
										<td className="bd-num">{f.type}</td>
										<td className="bd-num">
											{f.redacted ? <span className="ldg-pill ldg-pointer-badge">{b.protocolRedacted}</span> : f.len_bucket ?? '—'}
										</td>
										<td className="bd-num">
											{f.pointer ? <span className="qa-ph">{f.pointer}</span> : '—'}
										</td>
									</tr>
								))}
							</tbody>
						</table>
					</div>
				)}
			</div>

			{selection && (selection.rule || selection.rule_redacted || selection.upstream_tasks !== null) && (
				<div className="qa-block">
					<div className="qa-block-head">
						<h4>{b.protocolSelectionTitle}</h4>
						{selection.upstream_tasks !== null && selection.tasks !== null && selection.dropped !== null && (
							<span className="bd-num">{b.protocolSelectionCounts(selection.upstream_tasks, selection.tasks, selection.dropped)}</span>
						)}
					</div>
					{selection.rule_redacted ? (
						<p className="ldg-redacted">{b.protocolSelectionRedacted}</p>
					) : selection.rule ? (
						<p className="qa-prose">{selection.rule}</p>
					) : null}
				</div>
			)}

			<p className="bd-pledge">{b.pledge}</p>
		</div>
	);
}

function PromptPane({
	spec,
	repo,
	lang,
	collapseTemplate = false,
}: {
	spec: ProtocolSpec;
	repo: string;
	lang: Lang;
	collapseTemplate?: boolean;
}) {
	const b = ui[lang].bench;
	const bud = spec.budgets || {};
	const budgetPills: string[] = [];
	if (bud.max_output_tokens) budgetPills.push(`${b.protocolMaxTokens}: ${bud.max_output_tokens} tok`);
	if (bud.timeout_s) budgetPills.push(`${b.protocolTimeout}: ${bud.timeout_s} s`);
	if (bud.memory) budgetPills.push(`${b.protocolMemory}: ${bud.memory}`);
	if (bud.tmpfs_mb) budgetPills.push(`${b.protocolTmpfs}: ${bud.tmpfs_mb} MB`);
	if (bud.network === 'none') budgetPills.push(`${b.protocolNetwork}: ${b.protocolNetworkNone}`);
	if (bud.gpu) budgetPills.push(b.protocolGpu);
	if (bud.host_needs?.length) budgetPills.push(`${b.protocolHostNeeds}: ${bud.host_needs.join(', ')}`);

	return (
		<div className="qa-pane-body">
			<div className="qa-kv-grid">
				<div className="qa-kv">
					<span className="qa-kv-label">{b.protocolInteraction}</span>
					<div className="qa-kv-val">
						<code className="qa-ph">{spec.interaction.type}</code>
						{spec.interaction.max_turns ? <span className="bd-badge">{b.protocolMaxTurns(spec.interaction.max_turns)}</span> : null}
					</div>
					<p className="qa-doc">{resolveDoc(spec.interaction.doc, lang)}</p>
				</div>
				<div className="qa-kv">
					<span className="qa-kv-label">{b.protocolModalities}</span>
					<div className="qa-kv-val">
						{spec.modalities.map((m) => (
							<span key={m} className="bd-badge">
								{m}
							</span>
						))}
					</div>
					{budgetPills.length > 0 && (
						<div className="qa-budgets">
							<span className="qa-kv-label">{b.protocolBudgets}</span>
							<div className="qa-kv-val">
								{budgetPills.map((p) => (
									<span key={p} className="bd-badge bd-num">
										{p}
									</span>
								))}
							</div>
						</div>
					)}
				</div>
			</div>

			{collapseTemplate && spec.template?.shown && spec.template.text ? (
				<details className="qa-template-fold">
					<summary>{b.protocolTemplateFold}</summary>
					<TemplateView title={b.protocolTemplateTitle} gated={spec.template} repo={repo} lang={lang} />
				</details>
			) : (
				<TemplateView title={b.protocolTemplateTitle} gated={spec.template} repo={repo} lang={lang} />
			)}

			{spec.fields.length > 0 && (
				<div className="qa-block">
					<h4>{b.protocolFieldsTitle}</h4>
					<div className="qa-fields">
						{spec.fields.map((f) => (
							<span key={f.name} className="qa-field-chip">
								<code>{f.name}</code>
								<small>{b.protocolFieldSource[f.source] || f.source}</small>
							</span>
						))}
					</div>
				</div>
			)}
		</div>
	);
}

function JudgingPane({ spec, repo, lang }: { spec: ProtocolSpec; repo: string; lang: Lang }) {
	const b = ui[lang].bench;
	const params = Object.entries(spec.grader.params || {});
	const ctrl = spec.controls;

	return (
		<div className="qa-pane-body">
			<div className="qa-kv-grid">
				<div className="qa-kv">
					<span className="qa-kv-label">{b.protocolGraderTitle}</span>
					<div className="qa-kv-val">
						<code className="qa-ph">{spec.grader.type}</code>
					</div>
					<p className="qa-doc">{resolveDoc(spec.grader.doc, lang)}</p>
				</div>
				<div className="qa-kv">
					<span className="qa-kv-label">{b.protocolExtractor}</span>
					<div className="qa-kv-val">
						<code className="qa-ph">{spec.answer.extract}</code>
						{spec.answer.pattern && <code className="bd-badge">{spec.answer.pattern}</code>}
					</div>
					<p className="qa-doc">{resolveDoc(spec.answer.doc, lang)}</p>
				</div>
			</div>

			{params.length > 0 && (
				<div className="qa-block">
					<h4>{b.protocolParams}</h4>
					<div className="qa-fields">
						{params.map(([k, v]) => (
							<span key={k} className="qa-field-chip">
								<code>{k}</code>
								<small className="bd-num">{String(v)}</small>
							</span>
						))}
					</div>
				</div>
			)}

			{spec.grader.judge_role && (
				<div className="qa-block">
					<h4>{b.protocolJudgeRole}</h4>
					<p className="qa-prose">
						{spec.grader.judge_role.protocol && <code>{spec.grader.judge_role.protocol}</code>}
						{spec.grader.judge_role.needs.length > 0 && ` · [${spec.grader.judge_role.needs.join(', ')}]`}
						{spec.grader.judge_role.note ? ` · ${spec.grader.judge_role.note}` : ''}
					</p>
				</div>
			)}

			{spec.grader.judge_template && (
				<TemplateView title={b.protocolJudgeTemplateTitle} gated={spec.grader.judge_template} repo={repo} lang={lang} />
			)}

			{ctrl && (
				<div className="qa-block">
					<h4>{b.protocolControlsTitle}</h4>
					<div className="qa-ctrl-grid">
						<div>
							<span className={`bd-state ${ctrl.failed.length === 0 ? 'bd-state-certified' : 'bd-state-failed'}`}>
								{ctrl.failed.length === 0
									? b.protocolControlsPass(ctrl.total)
									: b.protocolControlsFail(ctrl.total, ctrl.failed.length)}
							</span>
						</div>
						{ctrl.smoke && (
							<div className="bd-num">
								<strong>{b.protocolSmoke}: </strong>
								{b.protocolSmokeSummary(ctrl.smoke.rows, ctrl.smoke.passed, ctrl.smoke.unscored, ctrl.smoke.truncated)}
								{ctrl.models.length > 0 && ` · ${ctrl.models.join(', ')}`}
								{ctrl.judge && ` · ${b.protocolJudgeLabel} ${ctrl.judge}`}
							</div>
						)}
						{ctrl.fingerprint && (
							<div className="bd-num qa-fp">
								<strong>{b.protocolFingerprints}: </strong>
								{b.protocolFpEntry} <code>{ctrl.fingerprint.entry || '—'}</code> · {b.protocolFpSource}{' '}
								<code>{ctrl.fingerprint.source || '—'}</code> · {b.protocolFpTasks}{' '}
								<code>{ctrl.fingerprint.tasks || '—'}</code>
							</div>
						)}
					</div>
				</div>
			)}

			<div className="qa-block">
				<h4>{b.protocolAlignment}</h4>
				<p className="qa-prose">
					<span className={`bd-state ${spec.alignment.aligned ? 'bd-state-certified' : ''}`}>
						{spec.alignment.aligned ? b.protocolAligned : b.protocolNotAligned}
					</span>
					{spec.alignment.citation && <> · {spec.alignment.citation}</>}
					{spec.alignment.deviations.length > 0 && (
						<>
							{' · '}
							<a href="#ledger">
								{b.protocolDeviations} ({spec.alignment.deviations.length})
							</a>
						</>
					)}
				</p>
			</div>
		</div>
	);
}

export function ProtocolInspector({
	protocols,
	selection,
	repo,
	lang,
	loading,
	hasExplorer = false,
}: {
	protocols: ProtocolSpec[];
	selection: DetailIdentity['selection'];
	repo: string;
	lang: Lang;
	loading: boolean;
	hasExplorer?: boolean;
}) {
	const b = ui[lang].bench;
	const [entryIdx, setEntryIdx] = useState(0);
	const [tab, setTab] = useState<InspectorTab>('prompt');
	const isMobile = useIsCompactViewport('(max-width: 760px)');

	const active = protocols[Math.min(entryIdx, Math.max(0, protocols.length - 1))] ?? null;

	const onTabKeyDown = (e: KeyboardEvent<HTMLElement>) => {
		const idx = INSPECTOR_TABS.indexOf(tab);
		let next = -1;
		if (e.key === 'ArrowRight') next = (idx + 1) % INSPECTOR_TABS.length;
		else if (e.key === 'ArrowLeft') next = (idx - 1 + INSPECTOR_TABS.length) % INSPECTOR_TABS.length;
		else if (e.key === 'Home') next = 0;
		else if (e.key === 'End') next = INSPECTOR_TABS.length - 1;
		if (next >= 0) {
			e.preventDefault();
			const nextTab = INSPECTOR_TABS[next];
			setTab(nextTab);
			document.getElementById(`qa-tab-${nextTab}`)?.focus();
		}
	};

	return (
		<section id="protocol" className="bd-section" aria-labelledby="bd-protocol-h">
			<div className="bd-section-head">
				<div>
					<span className="db-eyebrow">{b.nav.protocol}</span>
					<h2 id="bd-protocol-h" className="viz-title">
						{b.protocolTitle}
					</h2>
					<p className="viz-sub">{b.protocolSub}</p>
				</div>
				{protocols.length > 1 && (
					<label className="qa-entry-select">
						<span>{b.protocolEntrySelect}</span>
						<select value={entryIdx} onChange={(e) => setEntryIdx(Number(e.target.value))}>
							{protocols.map((p, idx) => (
								<option key={p.catalog_id} value={idx}>
									{p.catalog_id}
								</option>
							))}
						</select>
					</label>
				)}
			</div>

			{loading ? (
				<p className="bd-empty-bar">{b.loading}</p>
			) : !active ? (
				<p className="bd-empty-bar">{b.protocolEmpty}</p>
			) : isMobile ? (
				<div className="qa-mobile-stack">
					<details className="qa-accordion" open>
						<summary>{b.protocolTabs.prompt}</summary>
						<PromptPane spec={active} repo={repo} lang={lang} collapseTemplate={hasExplorer} />
					</details>
					<details className="qa-accordion">
						<summary>{b.protocolTabs.judging}</summary>
						<JudgingPane spec={active} repo={repo} lang={lang} />
					</details>
					<details className="qa-accordion">
						<summary>{b.protocolTabs.skeleton}</summary>
						<SkeletonView skeleton={active.skeleton} selection={selection} lang={lang} />
					</details>
				</div>
			) : (
				<div className="qa-desktop-tabs">
					<div className="ops-tabs" role="tablist" aria-label={b.protocolTitle} onKeyDown={onTabKeyDown}>
						{INSPECTOR_TABS.map((t) => (
							<button
								key={t}
								id={`qa-tab-${t}`}
								type="button"
								role="tab"
								aria-selected={tab === t}
								aria-controls="qa-tabpanel"
								tabIndex={tab === t ? 0 : -1}
								className={`ops-tab-btn ${tab === t ? 'active' : ''}`}
								onClick={() => setTab(t)}
							>
								{b.protocolTabs[t]}
							</button>
						))}
					</div>
					<div id="qa-tabpanel" className="qa-panel" role="tabpanel" aria-labelledby={`qa-tab-${tab}`}>
						{tab === 'prompt' && <PromptPane spec={active} repo={repo} lang={lang} collapseTemplate={hasExplorer} />}
						{tab === 'judging' && <JudgingPane spec={active} repo={repo} lang={lang} />}
						{tab === 'skeleton' && <SkeletonView skeleton={active.skeleton} selection={selection} lang={lang} />}
					</div>
				</div>
			)}
		</section>
	);
}
