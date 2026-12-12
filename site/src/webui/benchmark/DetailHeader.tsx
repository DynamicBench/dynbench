import { Fragment, type ReactNode } from 'react';
import { ui, type Lang } from '../../i18n/ui';
import { link, numberFmt } from '../data';
import type { BenchmarkHead } from '../dataClient';
import { Inline } from '../Inline';

function upstreamLabel(url: string): string {
	return url.replace(/^https?:\/\//, '').replace(/\/$/, '');
}

/** Insert `<wbr />` after `/` separators so long HF/GitHub URLs break cleanly at path boundaries. */
function renderUrlWithBreaks(label: string) {
	return label.split('/').map((seg, i) => (
		<Fragment key={i}>
			{i > 0 && (
				<>
					/<wbr />
				</>
			)}
			{seg}
		</Fragment>
	));
}

function pct(k: number, n: number): string {
	return n > 0 ? `${((k / n) * 100).toFixed(1)}%` : '—';
}

/**
 * v6 hero: breadcrumb, H1 with one calm status pill, one-line note, compact metadata line, the "run locally"
 * action (an island passed as `children`) and a ≤ 4 KPI strip where every rate carries its sample size.
 * Rendered at build time as static HTML from the page-head data of `benchmarkRoutes.ts`.
 */
export function DetailHeader({ head, lang, children }: { head: BenchmarkHead; lang: Lang; children?: ReactNode }) {
	const t = ui[lang];
	const b = t.bench;
	const v = t.v6;
	const areaLabel = t.areas[head.area] || head.area;
	const overview = link('benchmarks/', lang);
	const k = head.kpis;
	const pill = head.pill ?? { label: v.statusPill[head.status || 'tracked'] || '', tone: 'slate' };
	const sotaN = k ? k.sota.active : 0;

	return (
		<header className="bd-head v6-hero" id="overview">
			<nav className="bd-crumbs" aria-label={b.breadcrumb}>
				<a href={overview}>{t.nav.benchmarks}</a>
				<span aria-hidden="true">/</span>
				<a href={`${overview}?area=${encodeURIComponent(head.area)}`}>{areaLabel}</a>
			</nav>

			<div className="v6-hero-title">
				<h1 className="page-display bd-title">{head.name}</h1>
				{pill.label && (
					<span className={`v6-pill v6-tone-${pill.tone}`}>
						<i aria-hidden="true" />
						{pill.label}
					</span>
				)}
			</div>

			{head.note && (
				<p className="v6-hero-note">
					<Inline text={head.note} />
				</p>
			)}

			<div className="v6-hero-meta">
				<p className="v6-meta-line">
					<span className="db-tier-chip">{head.tier}</span>
					<span>{areaLabel}</span>
					{head.license && <span>{head.license}</span>}
					{head.pointer_only && <span title={b.pointerOnlyTitle}>{b.pointerOnly}</span>}
					{head.upstream?.url && (
						<a className="v6-meta-up" href={head.upstream.url} target="_blank" rel="noreferrer">
							{renderUrlWithBreaks(upstreamLabel(head.upstream.url))}
							{head.upstream.revision_short && <code>@{head.upstream.revision_short}</code>}
						</a>
					)}
				</p>
				{children && <div className="v6-hero-actions">{children}</div>}
			</div>

			{head.blocker && (
				<p className="drawer-blocker bd-blocker">
					<strong>{b.blocker}</strong> · {head.blocker}
				</p>
			)}

			{k && (
				<dl className="v6-kpis" aria-label={v.kpiLabel}>
					<div className="v6-kpi">
						<dt>
							<a href="?tab=results">{v.kpi.tasks}</a>
						</dt>
						<dd>
							<strong>{k.tasks != null ? numberFmt(k.tasks, lang) : '—'}</strong>
							{(head.funnel?.screened || k.tested) ? <span>{v.kpi.tasksSub(head.funnel?.screened || k.tested || 0)}</span> : null}
						</dd>
					</div>
					<div className="v6-kpi">
						<dt>
							<a href="?tab=results">{v.kpi.best}</a>
						</dt>
						<dd>
							<strong>{k.best ? pct(k.best.passed, k.best.n) : '—'}</strong>
							<span>{k.best ? v.kpi.bestSub(k.best.model, k.best.passed, k.best.n) : v.kpi.none}</span>
						</dd>
					</div>
					<div className={`v6-kpi${sotaN > 0 ? ' is-hot' : ''}`}>
						<dt>
							<a href="?tab=tasks">{v.kpi.sota}</a>
						</dt>
						<dd>
							<strong>{sotaN}</strong>
							<span>{v.kpi.sotaSub(k.sota.disputed, k.sota.graduated, k.sota.candidate ?? 0)}</span>
						</dd>
					</div>
					<div className="v6-kpi">
						<dt>
							<a href="?tab=engineering">{v.kpi.ledger}</a>
						</dt>
						<dd>
							<strong>{k.errata + (k.accel ?? 0)}</strong>
							<span>{k.accel == null ? v.kpi.errataSub(k.errata) : v.kpi.ledgerSub(k.errata, k.accel)}</span>
						</dd>
					</div>
				</dl>
			)}
		</header>
	);
}
