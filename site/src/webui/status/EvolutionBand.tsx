// Dynamic SOTA-Fail & Evolving band on /benchmarks/: open / graduated counts, Kaplan-Meier median resolution
// time and survival sparkline, recent graduations, and first-solver leaders. When `pipeline.sota_published`
// is false, renders an honest "Not yet published" state with zero fabricated numbers.
import { ui, type Lang } from '../../i18n/ui';
import { benchmarkHref, link, numberFmt } from '../data';
import type { PipelineFeed } from '../dataClient';
import { KmSparkline } from '../shared/KmSparkline';

function formatMedian(km: PipelineFeed['evolution']['km'], published: boolean, lang: Lang): string {
	const o = ui[lang].ops;
	if (!published) return '—';
	if (km.median_days !== null) return o.evoDays(km.median_days.toFixed(1));
	if ((km.censored > 0 || km.events > 0) && km.max_days != null) return o.evoNotReached(km.max_days.toFixed(1));
	return '—';
}

export function EvolutionBand({ pipeline, lang }: { pipeline: PipelineFeed | null; lang: Lang }) {
	const t = ui[lang];
	const o = t.ops;
	const published = Boolean(pipeline?.sota_published);
	const evo = pipeline?.evolution ?? {
		open: 0,
		graduated: 0,
		disputed: 0,
		retired: 0,
		km: { points: [], median_days: null, censored: 0, events: 0, max_days: null },
		longest_open: null,
		recent_graduations: [],
		first_solvers: [],
	};
	const medianLabel = formatMedian(evo.km, published, lang);

	return (
		<section className="viz-surface evo-band" aria-labelledby="evo-band-title">
			<div className="viz-head-row">
				<div>
					<span className="db-eyebrow">{o.evoEyebrow}</span>
					<h2 id="evo-band-title" className="viz-title">
						{o.evoTitle}
					</h2>
				</div>
				{!published && <span className="evo-status-pill">{t.bench.notPublished}</span>}
			</div>

			<div className="evo-grid">
				<div className="evo-kpis">
					<div className="evo-kpi">
						<span className="evo-kpi-label">{o.evoOpen}</span>
						<strong className={`evo-kpi-val${published ? ' evo-val-open' : ''}`}>{published ? numberFmt(evo.open, lang) : '—'}</strong>
						{published && evo.longest_open && (
							<a className="evo-kpi-sub" href={benchmarkHref(evo.longest_open.family, lang)}>
								{o.evoLongest(evo.longest_open.days.toFixed(1))}
							</a>
						)}
					</div>
					<div className="evo-kpi">
						<span className="evo-kpi-label">{o.evoGraduated}</span>
						<strong className={`evo-kpi-val${published ? ' evo-val-grad' : ''}`}>{published ? numberFmt(evo.graduated, lang) : '—'}</strong>
						{published && (evo.disputed > 0 || evo.retired > 0) && (
							<span className="evo-kpi-sub">{o.evoOther(evo.disputed, evo.retired)}</span>
						)}
					</div>
					<div className="evo-kpi">
						<span className="evo-kpi-label">{o.evoMedian}</span>
						<strong className="evo-kpi-val">{medianLabel}</strong>
						<span className="evo-kpi-sub">{published ? o.evoKmMeta(evo.km.events, evo.km.censored) : t.bench.notPublished}</span>
					</div>
				</div>

				<div className="evo-curve">
					<div className="evo-curve-head">
						<span className="tonal-label">{o.evoCurveLabel}</span>
						<span className="evo-curve-meta">{published ? medianLabel : t.bench.notPublished}</span>
					</div>
					<KmSparkline km={published ? evo.km : { points: [], median_days: null, censored: 0, events: 0 }} label={`${o.evoCurveLabel} · ${medianLabel}`} />
				</div>
			</div>

			{published ? (
				<div className="evo-lists">
					<div className="evo-list-col">
						<span className="tonal-label">{o.evoRecentTitle}</span>
						{evo.recent_graduations.length > 0 ? (
							<ul className="evo-list">
								{evo.recent_graduations.slice(0, 5).map((g) => (
									<li key={`${g.family}:${g.task_id}`}>
										<a href={`${benchmarkHref(g.family, lang)}#entries`}>
											<code>{g.task_id}</code>
										</a>
										<span>
											{g.solver} · {o.evoDays(g.days.toFixed(1))}
										</span>
									</li>
								))}
							</ul>
						) : (
							<p className="evo-empty-line">{o.evoNone}</p>
						)}
					</div>
					<div className="evo-list-col">
						<span className="tonal-label">{o.evoSolversTitle}</span>
						{evo.first_solvers.length > 0 ? (
							<ul className="evo-solvers">
								{evo.first_solvers.slice(0, 8).map((s) => (
									<li key={s.model}>
										<code>{s.model}</code>
										<strong>{numberFmt(s.count, lang)}</strong>
									</li>
								))}
							</ul>
						) : (
							<p className="evo-empty-line">{o.evoNone}</p>
						)}
					</div>
				</div>
			) : (
				<div className="evo-notice" role="status">
					<span>{o.evoUnpublishedNotice}</span>
					<a href={link('arch/sota-fail-sop/', lang)}>{o.evoSopLink} →</a>
				</div>
			)}

			<table className="visually-hidden">
				<caption>{o.evoTitle}</caption>
				<tbody>
					<tr>
						<th>{o.evoOpen}</th>
						<td>{published ? evo.open : t.bench.notPublished}</td>
					</tr>
					<tr>
						<th>{o.evoGraduated}</th>
						<td>{published ? evo.graduated : t.bench.notPublished}</td>
					</tr>
					<tr>
						<th>{o.evoMedian}</th>
						<td>{medianLabel}</td>
					</tr>
				</tbody>
			</table>
		</section>
	);
}
