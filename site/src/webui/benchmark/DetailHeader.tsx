import { Fragment } from 'react';
import { ui, type Lang } from '../../i18n/ui';
import { link, numberFmt } from '../data';
import type { BenchmarkHead } from '../dataClient';
import { shortDate } from '../format';
import { Inline } from '../Inline';

function upstreamLabel(url: string): string {
	return url.replace(/^https?:\/\//, '').replace(/\/$/, '');
}

/** Insert `<wbr />` after `/` separators so long HF/GitHub URLs break cleanly at path boundaries. */
function renderUrlWithBreaks(label: string) {
	const parts = label.split('/');
	return parts.map((seg, i) => (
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

/**
 * Breadcrumb, badge row, H1, mono metadata line, note and the upstream pin card. Rendered at build time as
 * static HTML (no hydration, no serialized props) from the page-head data of `benchmarkRoutes.ts`.
 */
export function DetailHeader({ head, lang }: { head: BenchmarkHead; lang: Lang }) {
	const t = ui[lang];
	const b = t.bench;
	const areaLabel = t.areas[head.area] || head.area;
	const overview = link('benchmarks/', lang);
	const certifiedAt = head.lifecycle?.onboarded?.reached ? head.lifecycle.onboarded.at : null;
	const licenseText = [head.license, b.licenseClass[head.license_class] || head.license_class].filter(Boolean).join(' · ');

	return (
		<header className="bd-head" id="overview">
			<div className="bd-topline">
				<nav className="bd-crumbs" aria-label={b.breadcrumb}>
					<a href={overview}>{b.titleSuffix}</a>
					<span aria-hidden="true">/</span>
					<a href={`${overview}?area=${encodeURIComponent(head.area)}`}>{areaLabel}</a>
					<span aria-hidden="true">/</span>
					<span aria-current="page">{head.name}</span>
				</nav>
				<a className="bd-back" href={overview}>
					← {b.back}
				</a>
			</div>

			<div className="bd-head-grid">
				<div className="bd-head-main">
					<div className="bd-badges">
						<span className="db-tier-chip">{head.tier}</span>
						<span className={`ops-rung-pill ops-rung-${head.rung}`}>
							<i className={`db-dot db-dot-${head.rung}`} />
							{b.rung[head.rung] || head.rung}
						</span>
						<span className={`bd-badge bd-license-${head.license_class}`}>{licenseText}</span>
					</div>
					<h1 className="page-display bd-title">{head.name}</h1>
					<p className="bd-meta">
						<code>{head.id}</code>
						<span>{areaLabel}</span>
						{head.tasks ? <span>{b.tasks(numberFmt(head.tasks, lang))}</span> : null}
						{head.entries > 0 && <span>{b.entries(head.entries)}</span>}
						{certifiedAt && <span>{b.certifiedOn(shortDate(certifiedAt))}</span>}
						{head.pointer_only && (
							<span className="bd-meta-pointer" title={b.pointerOnlyTitle}>
								{b.pointerOnly}
							</span>
						)}
					</p>
					{head.note && (
						<p className="ed-lead bd-note">
							<Inline text={head.note} />
						</p>
					)}
					{head.blocker && (
						<p className="drawer-blocker bd-blocker">
							<strong>{b.blocker}</strong> · {head.blocker}
						</p>
					)}
				</div>

				{head.upstream && (
					<aside className="bd-pin" aria-label={b.upstreamPin}>
						<span className="tonal-label">{b.upstreamPin}</span>
						{head.upstream.url ? (
							<a className="bd-pin-url" href={head.upstream.url} target="_blank" rel="noreferrer">
								{renderUrlWithBreaks(upstreamLabel(head.upstream.url))}
							</a>
						) : null}
						<code className="bd-pin-rev">{head.upstream.revision_short ? `@ ${head.upstream.revision_short}` : b.unpinned}</code>
					</aside>
				)}
			</div>
		</header>
	);
}
