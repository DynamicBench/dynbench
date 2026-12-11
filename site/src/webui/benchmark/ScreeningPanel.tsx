import { useState } from 'react';
import { ui, type Lang } from '../../i18n/ui';
import type { DetailScreening } from '../dataClient';
import { fmtNum } from '../format';

function fmtPct(rate: number | null | undefined): string {
	if (rate === null || rate === undefined || Number.isNaN(rate)) return '—';
	return `${Math.round(rate * 1000) / 10}%`;
}

export function ScreeningPanel({
	screening,
	sotaPublished,
	lang,
	loading,
}: {
	screening: DetailScreening | null;
	sotaPublished: boolean;
	lang: Lang;
	loading: boolean;
}) {
	const b = ui[lang].bench;
	const [expanded, setExpanded] = useState(false);

	const total = screening?.tasks_total ?? 0;
	const scored = screening?.scored ?? 0;
	const perModel = screening?.coverage?.per_model ?? [];
	const hasAnyData = Boolean(
		screening && (total > 0 || scored > 0 || (screening.outcomes?.passed ?? 0) + (screening.outcomes?.failed ?? 0) > 0),
	);

	const isPublicSota = Boolean(sotaPublished && screening?.source === 'public-sota');

	const funnelRows: { key: string; label: string; value: number | null; note?: string | null; tone: string }[] = screening
		? [
				{ key: 'total', label: b.screeningFunnel.total, value: total, tone: 'var(--lc-1)' },
				{ key: 'scored', label: b.screeningFunnel.scored, value: scored, tone: 'var(--lc-3)' },
				...(isPublicSota
					? [
							{ key: 'panel', label: b.screeningFunnel.panel, value: screening.panel_screened, tone: 'var(--lc-4)' },
							{ key: 'common', label: b.screeningFunnel.commonFail, value: screening.common_fail, tone: 'var(--lc-5)' },
							{
								key: 'verified',
								label: b.screeningFunnel.verified,
								value: screening.verified,
								note:
									screening.suspect !== null || screening.excluded !== null
										? b.screeningSuspectExcluded(screening.suspect ?? 0, screening.excluded ?? 0)
										: null,
								tone: 'var(--lc-5)',
							},
							{
								key: 'sota',
								label: b.screeningFunnel.sota,
								value: screening.sota_open + screening.sota_graduated,
								note: b.screeningSotaSplit(screening.sota_open, screening.sota_graduated),
								tone: 'var(--lc-6)',
							},
						]
					: []),
			]
		: [];

	const maxVal = Math.max(1, ...funnelRows.map((r) => r.value ?? 0));
	const barWidth = (v: number | null) => {
		if (v === null || v <= 0) return 0;
		// Sqrt scale matches PipelineRail so narrow funnels stay legible while exact counts sit alongside.
		return Math.max(2, Math.min(100, (Math.sqrt(v) / Math.sqrt(maxVal)) * 100));
	};

	const passed = screening?.outcomes?.passed ?? 0;
	const failed = screening?.outcomes?.failed ?? 0;
	const unscored = screening?.outcomes?.unscored ?? 0;
	const outcomeTotal = passed + failed + unscored;
	const perModelScoredSum = perModel.reduce((acc, m) => acc + (m.tasks || 0), 0);
	const unitLabel = b.screeningUnitMap[screening?.outcomes?.unit ?? ''] ?? screening?.outcomes?.unit ?? '';

	return (
		<section id="screening" className="bd-section" aria-labelledby="bd-screening-h">
			<div className="bd-section-head">
				<div>
					<span className="db-eyebrow">{b.nav.screening}</span>
					<h2 id="bd-screening-h" className="viz-title">
						{b.screeningTitle}
					</h2>
					<p className="viz-sub">{b.screeningSub}</p>
				</div>
				{screening && hasAnyData && (
					<span className="bd-count">
						<span className={`bd-badge ${isPublicSota ? 'bd-live' : ''}`}>
							{isPublicSota ? b.screeningSourceSota : b.screeningSourceCoverage}
						</span>
					</span>
				)}
			</div>

			{loading ? (
				<p className="bd-empty-bar">{b.loading}</p>
			) : !screening || !hasAnyData ? (
				<p className="bd-empty-bar">{b.screeningEmpty}</p>
			) : (
				<div className="scr-body">
					<ol className="scr-funnel" aria-label={b.screeningTitle}>
						{funnelRows.map((row) => (
							<li key={row.key} className="scr-row">
								<span className="scr-label">{row.label}</span>
								<span className="scr-bar-wrap" aria-hidden="true">
									<span className="scr-bar" style={{ width: `${barWidth(row.value)}%`, background: row.tone }} />
								</span>
								<span className="scr-val">
									<strong>{fmtNum(row.value, lang)}</strong>
									{row.note && <small className="scr-note">{row.note}</small>}
								</span>
							</li>
						))}
					</ol>

					{outcomeTotal > 0 && (
						<div className="scr-outcomes">
							<div className="scr-subhead">
								<h3>{b.screeningOutcomesTitle}</h3>
								<span className="bd-num">
									n = {fmtNum(outcomeTotal, lang)} {unitLabel}
								</span>
							</div>
							<div className="scr-stack" role="img" aria-label={`${b.screeningPassed} ${passed}, ${b.screeningFailed} ${failed}`}>
								{passed > 0 && (
									<span
										className="scr-seg scr-seg-pass"
										style={{ width: `${(passed / outcomeTotal) * 100}%` }}
										title={`${b.screeningPassed}: ${fmtNum(passed, lang)} (${fmtPct(passed / outcomeTotal)})`}
									/>
								)}
								{failed > 0 && (
									<span
										className="scr-seg scr-seg-fail"
										style={{ width: `${(failed / outcomeTotal) * 100}%` }}
										title={`${b.screeningFailed}: ${fmtNum(failed, lang)} (${fmtPct(failed / outcomeTotal)})`}
									/>
								)}
								{unscored > 0 && (
									<span
										className="scr-seg scr-seg-unscored"
										style={{ width: `${(unscored / outcomeTotal) * 100}%` }}
										title={`${b.screeningUnscored}: ${fmtNum(unscored, lang)} (${fmtPct(unscored / outcomeTotal)})`}
									/>
								)}
							</div>
							<div className="scr-legend">
								<span>
									<i className="scr-dot scr-seg-pass" />
									{b.screeningPassed} <strong>{fmtNum(passed, lang)}</strong> · {fmtPct(passed / outcomeTotal)}
								</span>
								<span>
									<i className="scr-dot scr-seg-fail" />
									{b.screeningFailed} <strong>{fmtNum(failed, lang)}</strong> · {fmtPct(failed / outcomeTotal)}
								</span>
								{screening.outcomes.unscored !== null && (
									<span>
										<i className="scr-dot scr-seg-unscored" />
										{b.screeningUnscored} <strong>{fmtNum(unscored, lang)}</strong> · {fmtPct(unscored / outcomeTotal)}
									</span>
								)}
							</div>
						</div>
					)}

					<div className="scr-coverage">
						<div className="scr-cov-bar">
							<div className="scr-cov-stats">
								<h3>{b.screeningCoverageTitle}</h3>
								<div className="scr-cov-metrics">
									<span className="bd-badge">{b.screeningModels(screening.coverage.models)}</span>
									<span>
										{b.screeningMedianRate} <strong>{fmtPct(screening.coverage.median_rate)}</strong>
									</span>
									<span>
										{b.screeningBestRate} <strong>{fmtPct(screening.coverage.best_rate)}</strong>
										{screening.coverage.best_ci95 && (
											<small className="bd-num">
												{' · '}
												{lang === 'zh' ? '95% 置信区间' : '95% Wilson'} [{fmtPct(screening.coverage.best_ci95[0])},{' '}
												{fmtPct(screening.coverage.best_ci95[1])}]
											</small>
										)}
									</span>
								</div>
							</div>
							{perModel.length > 0 && (
								<button
									type="button"
									className="db-ctrl-btn"
									aria-expanded={expanded}
									onClick={() => setExpanded((v) => !v)}
								>
									{expanded ? b.screeningCollapseModels : b.screeningExpandModels}
								</button>
							)}
						</div>

						{expanded && perModel.length > 0 && (
							<div className="table-wrap scr-table-wrap">
								<table className="db-table">
									<thead>
										<tr>
											<th>{b.screeningModelCol}</th>
											<th className="num">{b.screeningScoredCol}</th>
											<th className="num">{b.screeningPassedCol}</th>
											<th className="num">{b.screeningRateCol}</th>
										</tr>
									</thead>
									<tbody>
										{perModel
											.slice()
											.sort((a, c) => (c.tasks > 0 ? c.passed / c.tasks : -1) - (a.tasks > 0 ? a.passed / a.tasks : -1))
											.map((m) => (
												<tr key={m.model}>
													<td>
														<code>{m.model}</code>
													</td>
													<td className="num bd-num">{fmtNum(m.tasks, lang)}</td>
													<td className="num bd-num">{fmtNum(m.passed, lang)}</td>
													<td className="num bd-num">{m.tasks > 0 ? fmtPct(m.passed / m.tasks) : '—'}</td>
												</tr>
											))}
									</tbody>
								</table>
								{unscored > 0 && (
									<p className="scr-reconcile-note bd-num">
										{b.screeningReconcile(perModelScoredSum, unscored, perModelScoredSum + unscored)}
									</p>
								)}
							</div>
						)}
					</div>
				</div>
			)}
		</section>
	);
}
