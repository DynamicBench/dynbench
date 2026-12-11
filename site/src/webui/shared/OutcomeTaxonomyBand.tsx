// Prominent 4-Bucket Problem/Solution Outcome Taxonomy Dashboard.
// Reused cleanly on BOTH `/benchmarks/` overview (PipelineOutcomeTaxonomy) and
// `/benchmarks/<id>/` detail page (DetailOutcomeTaxonomy).
//
// Hierarchy:
// - Solved (`solved`) — emerald/green accent
// - Unsolved (`unsolved`) — grouped into 3 distinct cards:
//   i.  Blocked / Infra (`unsolved_blocked`) — slate/gray accent
//   ii. Model Capability Gap (`unsolved_capability`) — brand rose accent (active + pending_review badge)
//   iii. Task / GT Defect (`unsolved_task_defect`) — amber accent
import { ui, type Lang } from '../../i18n/ui';
import { numberFmt } from '../data';
import type { DetailOutcomeTaxonomy, OutcomeBucketKey, PipelineOutcomeTaxonomy } from '../dataClient';

type OverviewProps = {
	variant: 'overview';
	taxonomy: PipelineOutcomeTaxonomy | null | undefined;
	lang: Lang;
	selected?: OutcomeBucketKey | null;
	onSelect?: (bucket: OutcomeBucketKey | null) => void;
};

type DetailProps = {
	variant: 'detail';
	taxonomy: DetailOutcomeTaxonomy | null | undefined;
	lang: Lang;
	selected?: OutcomeBucketKey | null;
	onSelect?: (bucket: OutcomeBucketKey | null) => void;
	sectionId?: string;
};

export type OutcomeTaxonomyBandProps = OverviewProps | DetailProps;

function pctLabel(count: number, total: number): string {
	if (total <= 0 || count <= 0) return '0%';
	const pct = (count / total) * 100;
	if (pct < 0.1) return '<0.1%';
	return pct >= 10 ? `${pct.toFixed(0)}%` : `${pct.toFixed(1)}%`;
}

export function OutcomeTaxonomyBand(props: OutcomeTaxonomyBandProps) {
	const { taxonomy, lang, selected = null, onSelect } = props;
	if (!taxonomy) return null;

	const tx = ui[lang].bench.taxonomy;
	const isOverview = props.variant === 'overview';
	const solvedTasks = taxonomy.solved.tasks;
	const blockedTasks = taxonomy.unsolved_blocked.tasks;
	const capTasks = taxonomy.unsolved_capability.tasks;
	const defectTasks = taxonomy.unsolved_task_defect.tasks;
	const classifiedTotal = solvedTasks + blockedTasks + capTasks + defectTasks;
	const denom = isOverview
		? classifiedTotal
		: Math.max(props.taxonomy?.dataset_tasks ?? 0, classifiedTotal);

	const segWidth = (n: number) => (denom > 0 && n > 0 ? Math.max(0.8, (n / denom) * 100) : 0);

	const handleToggle = (key: OutcomeBucketKey) => {
		if (!onSelect) return;
		onSelect(selected === key ? null : key);
	};

	const renderCard = (
		key: OutcomeBucketKey,
		tone: 'solved' | 'blocked' | 'capability' | 'defect',
		indexTag: string | null,
		primaryMetric: string,
		secondaryMetric: string,
		metaItems: (string | null)[],
		badge?: string | null,
		disabled?: boolean,
	) => {
		const meta = tx.buckets[key];
		const isSelected = selected === key;
		const interactive = Boolean(onSelect) && !disabled;
		const Tag = interactive ? 'button' : 'div';
		const filteredMeta = metaItems.filter((x): x is string => Boolean(x));

		return (
			<Tag
				key={key}
				{...(interactive
					? {
							type: 'button' as const,
							'aria-pressed': isSelected,
							onClick: () => handleToggle(key),
						}
					: {})}
				className={`tax-card tax-tone-${tone}${interactive ? ' is-interactive' : ''}${isSelected ? ' is-active' : ''}`}
			>
				<div className="tax-card-top">
					<span className="tax-card-label">
						<i className={`tax-dot tax-dot-${tone}`} aria-hidden="true" />
						{indexTag && <span className="tax-roman">{indexTag}</span>}
						<span>{meta.title}</span>
					</span>
					{badge && <span className={`tax-pill tax-pill-${tone}`}>{badge}</span>}
				</div>
				<div className="tax-card-nums">
					<strong className="tax-primary-num">{primaryMetric}</strong>
					<span className="tax-secondary-num">{secondaryMetric}</span>
				</div>
				<p className="tax-card-desc">{meta.desc}</p>
				{filteredMeta.length > 0 && (
					<div className="tax-card-meta">
						{filteredMeta.map((m, idx) => (
							<span key={idx} className="tax-meta-chip">
								{m}
							</span>
						))}
					</div>
				)}
			</Tag>
		);
	};

	// Build card metrics for overview vs detail
	let solvedCard;
	let blockedCard;
	let capCard;
	let defectCard;

	if (isOverview) {
		const ov = props.taxonomy as PipelineOutcomeTaxonomy;
		solvedCard = renderCard(
			'solved',
			'solved',
			null,
			tx.benchmarksUnit(numberFmt(ov.solved.benchmarks, lang)),
			tx.tasksUnit(numberFmt(ov.solved.tasks, lang)),
			[
				ov.solved.graduated > 0 ? tx.graduatedMeta(ov.solved.graduated) : null,
				ov.solved.median_resolution_days !== null ? tx.medianDays(ov.solved.median_resolution_days.toFixed(1)) : null,
			],
			null,
			ov.solved.benchmarks === 0 && ov.solved.tasks === 0,
		);

		blockedCard = renderCard(
			'unsolved_blocked',
			'blocked',
			'i.',
			tx.benchmarksUnit(numberFmt(ov.unsolved_blocked.benchmarks, lang)),
			tx.tasksUnit(numberFmt(ov.unsolved_blocked.tasks, lang)),
			[
				ov.unsolved_blocked.blocked_benchmarks_tracked > 0 || ov.unsolved_blocked.blocked_benchmarks_onboarded > 0
					? tx.blockedTrackedOnboarded(
							ov.unsolved_blocked.blocked_benchmarks_tracked,
							ov.unsolved_blocked.blocked_benchmarks_onboarded,
						)
					: null,
				ov.unsolved_blocked.unscored_or_infra_tasks > 0
					? tx.unscoredInfraMeta(ov.unsolved_blocked.unscored_or_infra_tasks)
					: null,
			],
			null,
			ov.unsolved_blocked.benchmarks === 0 && ov.unsolved_blocked.tasks === 0,
		);

		capCard = renderCard(
			'unsolved_capability',
			'capability',
			'ii.',
			tx.benchmarksUnit(numberFmt(ov.unsolved_capability.benchmarks, lang)),
			tx.tasksUnit(numberFmt(ov.unsolved_capability.tasks, lang)),
			[tx.activeCount(ov.unsolved_capability.active)],
			ov.unsolved_capability.pending_review > 0
				? tx.pendingReviewBadge(ov.unsolved_capability.pending_review)
				: null,
			ov.unsolved_capability.benchmarks === 0 && ov.unsolved_capability.tasks === 0,
		);

		defectCard = renderCard(
			'unsolved_task_defect',
			'defect',
			'iii.',
			tx.benchmarksUnit(numberFmt(ov.unsolved_task_defect.benchmarks, lang)),
			tx.tasksUnit(numberFmt(ov.unsolved_task_defect.tasks, lang)),
			[
				ov.unsolved_task_defect.disputed > 0 ? tx.disputedMeta(ov.unsolved_task_defect.disputed) : null,
				ov.unsolved_task_defect.audited_excluded > 0 ? tx.excludedMeta(ov.unsolved_task_defect.audited_excluded) : null,
				ov.unsolved_task_defect.errata_records > 0 ? tx.errataMeta(ov.unsolved_task_defect.errata_records) : null,
			],
			null,
			ov.unsolved_task_defect.benchmarks === 0 && ov.unsolved_task_defect.tasks === 0,
		);
	} else {
		const dt = props.taxonomy as DetailOutcomeTaxonomy;
		const reasonLabels = (dt.unsolved_blocked.reasons || []).map((r) => tx.reasons[r] || r);

		solvedCard = renderCard(
			'solved',
			'solved',
			null,
			tx.tasksUnit(numberFmt(dt.solved.tasks, lang)),
			denom > 0 ? tx.shareOfDataset(pctLabel(dt.solved.tasks, denom)) : '—',
			[
				dt.solved.graduated > 0 ? tx.graduatedMeta(dt.solved.graduated) : null,
				dt.solved.median_resolution_days !== null ? tx.medianDays(dt.solved.median_resolution_days.toFixed(1)) : null,
				dt.solved.first_solvers.length > 0 ? tx.firstSolvers(dt.solved.first_solvers.slice(0, 3).join(', ')) : null,
			],
			null,
			false,
		);

		blockedCard = renderCard(
			'unsolved_blocked',
			'blocked',
			'i.',
			tx.tasksUnit(numberFmt(dt.unsolved_blocked.tasks, lang)),
			denom > 0 ? tx.shareOfDataset(pctLabel(dt.unsolved_blocked.tasks, denom)) : '—',
			[
				dt.unsolved_blocked.unscored_or_infra_tasks > 0
					? tx.unscoredInfraMeta(dt.unsolved_blocked.unscored_or_infra_tasks)
					: null,
				...reasonLabels.slice(0, 2),
			],
			dt.unsolved_blocked.is_blocked ? tx.blockedStatus : null,
			false,
		);

		capCard = renderCard(
			'unsolved_capability',
			'capability',
			'ii.',
			tx.tasksUnit(numberFmt(dt.unsolved_capability.tasks, lang)),
			denom > 0 ? tx.shareOfDataset(pctLabel(dt.unsolved_capability.tasks, denom)) : '—',
			[tx.activeCount(dt.unsolved_capability.active)],
			dt.unsolved_capability.pending_review > 0
				? tx.pendingReviewBadge(dt.unsolved_capability.pending_review)
				: null,
			false,
		);

		defectCard = renderCard(
			'unsolved_task_defect',
			'defect',
			'iii.',
			tx.tasksUnit(numberFmt(dt.unsolved_task_defect.tasks, lang)),
			denom > 0 ? tx.shareOfDataset(pctLabel(dt.unsolved_task_defect.tasks, denom)) : '—',
			[
				dt.unsolved_task_defect.disputed > 0 ? tx.disputedMeta(dt.unsolved_task_defect.disputed) : null,
				dt.unsolved_task_defect.audited_excluded > 0 ? tx.excludedMeta(dt.unsolved_task_defect.audited_excluded) : null,
				dt.unsolved_task_defect.errata_count > 0 ? tx.errataMeta(dt.unsolved_task_defect.errata_count) : null,
			],
			null,
			false,
		);
	}

	const headingId = isOverview ? 'tax-overview-title' : 'bd-taxonomy-title';
	const wrapperClass = isOverview ? 'viz-surface tax-band' : 'bd-section tax-band tax-band-detail';

	return (
		<section
			id={!isOverview ? (props.sectionId ?? 'taxonomy') : undefined}
			className={wrapperClass}
			aria-labelledby={headingId}
		>
			<div className="viz-head-row tax-head">
				<div>
					<span className="db-eyebrow">{tx.eyebrow}</span>
					<h2 id={headingId} className="viz-title">
						{isOverview ? tx.overviewTitle : tx.detailTitle}
					</h2>
					<p className="viz-sub">{isOverview ? tx.overviewSub : tx.detailSub}</p>
				</div>
				{selected && onSelect && (
					<button type="button" className="db-ctrl-btn" onClick={() => onSelect(null)}>
						{tx.clearFilter}
					</button>
				)}
			</div>

			{/* Proportional 4-Bucket Stacked Bar */}
			{denom > 0 && (
				<div className="tax-bar-wrap" role="img" aria-label={`${tx.buckets.solved.short} ${pctLabel(solvedTasks, denom)} · ${tx.buckets.unsolved_blocked.short} ${pctLabel(blockedTasks, denom)} · ${tx.buckets.unsolved_capability.short} ${pctLabel(capTasks, denom)} · ${tx.buckets.unsolved_task_defect.short} ${pctLabel(defectTasks, denom)}`}>
					<div className="tax-stack-bar">
						{solvedTasks > 0 && (
							<span
								className="tax-seg tax-seg-solved"
								style={{ width: `${segWidth(solvedTasks)}%` }}
								title={`${tx.buckets.solved.title}: ${numberFmt(solvedTasks, lang)}`}
							/>
						)}
						{capTasks > 0 && (
							<span
								className="tax-seg tax-seg-capability"
								style={{ width: `${segWidth(capTasks)}%` }}
								title={`${tx.buckets.unsolved_capability.title}: ${numberFmt(capTasks, lang)}`}
							/>
						)}
						{defectTasks > 0 && (
							<span
								className="tax-seg tax-seg-defect"
								style={{ width: `${segWidth(defectTasks)}%` }}
								title={`${tx.buckets.unsolved_task_defect.title}: ${numberFmt(defectTasks, lang)}`}
							/>
						)}
						{blockedTasks > 0 && (
							<span
								className="tax-seg tax-seg-blocked"
								style={{ width: `${segWidth(blockedTasks)}%` }}
								title={`${tx.buckets.unsolved_blocked.title}: ${numberFmt(blockedTasks, lang)}`}
							/>
						)}
					</div>
				</div>
			)}

			{/* Two-Part Hierarchy: Solved (left) + Unsolved 3-Category Group (right) */}
			<div className="tax-layout">
				<div className="tax-group tax-group-solved">
					<span className="tax-group-label">{tx.solvedGroup}</span>
					{solvedCard}
				</div>
				<div className="tax-group tax-group-unsolved">
					<span className="tax-group-label">{tx.unsolvedGroup}</span>
					<div className="tax-unsolved-grid">
						{blockedCard}
						{capCard}
						{defectCard}
					</div>
				</div>
			</div>

			{isOverview && selected && (
				<p className="lc-hint">{tx.filteredNotice(tx.buckets[selected].title)}</p>
			)}
		</section>
	);
}
