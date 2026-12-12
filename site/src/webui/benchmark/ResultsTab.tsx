// `模型表现 Results` tab: per-model pass rates (each with n and a 95% Wilson interval), one stacked outcome bar,
// a one-sentence screening funnel, and the survival curve only once at least one task has graduated.
import { ui, type Lang } from '../../i18n/ui';
import type { DetailOutcomeTaxonomy, DetailScreening, KmSummary } from '../dataClient';
import { KmSparkline } from '../shared/KmSparkline';

function wilson(k: number, n: number, z = 1.96): [number, number] {
	if (n <= 0) return [0, 0];
	const p = k / n;
	const den = 1 + (z * z) / n;
	const center = (p + (z * z) / (2 * n)) / den;
	const half = (z * Math.sqrt((p * (1 - p)) / n + (z * z) / (4 * n * n))) / den;
	return [Math.max(0, center - half), Math.min(1, center + half)];
}

const pct = (x: number) => `${(x * 100).toFixed(1)}%`;

const BUCKETS = [
	{ key: 'solved', pick: (t: DetailOutcomeTaxonomy) => t.solved?.tasks ?? 0 },
	{ key: 'capability', pick: (t: DetailOutcomeTaxonomy) => t.unsolved_capability?.tasks ?? 0 },
	{ key: 'defect', pick: (t: DetailOutcomeTaxonomy) => t.unsolved_task_defect?.tasks ?? 0 },
	{ key: 'blocked', pick: (t: DetailOutcomeTaxonomy) => t.unsolved_blocked?.tasks ?? 0 },
] as const;

export function ResultsTab({
	screening,
	taxonomy,
	km,
	funnel,
	lang,
	loading,
	error,
}: {
	screening: DetailScreening | null;
	taxonomy: DetailOutcomeTaxonomy | null;
	km: KmSummary | null;
	funnel: { screened: number; fails: number; confirmed: number; excluded: number } | null;
	lang: Lang;
	loading: boolean;
	error: string | null;
}) {
	const r = ui[lang].v6.results;
	const perModel = [...(screening?.coverage?.per_model ?? [])]
		.filter((m) => m.tasks > 0)
		.sort((a, b) => b.passed / b.tasks - a.passed / a.tasks || b.tasks - a.tasks);
	const total = taxonomy?.dataset_tasks || BUCKETS.reduce((acc, b) => acc + (taxonomy ? b.pick(taxonomy) : 0), 0);
	const f =
		funnel ??
		(screening
			? {
					screened: screening.panel_screened ?? screening.scored ?? 0,
					fails: screening.common_fail ?? 0,
					confirmed: (screening.verified ?? 0) || screening.sota_open || 0,
					excluded: screening.excluded ?? 0,
				}
			: null);

	return (
		<div className="v6-results">
			<section className="v6-block" aria-labelledby="v6-pm-title">
				<div className="v6-block-head">
					<div>
						<h2 id="v6-pm-title" className="v6-block-title">
							{r.perModel}
						</h2>
						<p className="v6-block-sub">{r.perModelSub}</p>
					</div>
				</div>
				{loading && perModel.length === 0 ? (
					<p className="v6-muted">{ui[lang].v6.engineeringLoading}</p>
				) : perModel.length === 0 ? (
					<p className="v6-empty-line">{error ? ui[lang].v6.engineeringError : r.noCoverage}</p>
				) : (
					<ul className="v6-bars">
						{perModel.map((m) => {
							const rate = m.passed / m.tasks;
							const [lo, hi] = wilson(m.passed, m.tasks);
							return (
								<li key={m.model} className="v6-bar-row">
									<code className="v6-bar-model">{m.model}</code>
									<span className="v6-bar-track" aria-hidden="true">
										<span className="v6-bar-ci" style={{ left: pct(lo), width: pct(Math.max(0, hi - lo)) }} />
										<span className="v6-bar-fill" style={{ width: pct(rate) }} />
									</span>
									<span className="v6-bar-val">
										<strong>{pct(rate)}</strong> · {m.passed}/{m.tasks}
									</span>
									<span className="v6-bar-ci-txt">{r.ci(pct(lo), pct(hi))}</span>
								</li>
							);
						})}
					</ul>
				)}
			</section>

			{taxonomy && total > 0 && (
				<section className="v6-block" aria-labelledby="v6-out-title">
					<div className="v6-block-head">
						<h2 id="v6-out-title" className="v6-block-title">
							{r.outcome}
						</h2>
						<span className="v6-block-sub">{r.unit(total)}</span>
					</div>
					<div className="v6-stack" role="img" aria-label={BUCKETS.map((b) => `${r.buckets[b.key]} ${b.pick(taxonomy)}`).join(' · ')}>
						{BUCKETS.map((b) => {
							const n = b.pick(taxonomy);
							return n > 0 ? <span key={b.key} className={`v6-seg v6-seg-${b.key}`} style={{ flexGrow: n }} /> : null;
						})}
					</div>
					<ul className="v6-legend">
						{BUCKETS.map((b) => (
							<li key={b.key}>
								<i className={`v6-seg-dot v6-seg-${b.key}`} aria-hidden="true" />
								<span>{r.buckets[b.key]}</span>
								<strong>{b.pick(taxonomy)}</strong>
							</li>
						))}
					</ul>
				</section>
			)}

			{f && f.screened > 0 && (
				<section className="v6-block" aria-labelledby="v6-funnel-title">
					<h2 id="v6-funnel-title" className="v6-block-title">
						{r.funnelTitle}
					</h2>
					<p className="v6-funnel">{r.funnel(f.screened, f.fails, f.confirmed, f.excluded)}</p>
				</section>
			)}

			{km && km.events > 0 && (
				<section className="v6-block" aria-labelledby="v6-km-title">
					<h2 id="v6-km-title" className="v6-block-title">
						{r.survival}
					</h2>
					<KmSparkline km={km} label={r.survival} width={520} height={120} />
				</section>
			)}
		</div>
	);
}
