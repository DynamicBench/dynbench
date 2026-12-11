import { useState } from 'react';
import { ui, type Lang } from '../../i18n/ui';
import type { AccelRow, ErrataRow } from '../dataClient';

type GlobalAccelRow = Pick<AccelRow, 'id' | 'title' | 'measured_speedup' | 'verified_at'>;

function shortDate(iso: string | null | undefined): string {
	return iso ? iso.slice(0, 10) : '—';
}

function ErrataCard({ row, lang }: { row: ErrataRow; lang: Lang }) {
	const b = ui[lang].bench;
	const [open, setOpen] = useState(false);
	const kindLabel = b.ledgerKind[row.kind] || row.kind;
	const sevLabel = b.ledgerSeverity[row.severity] || row.severity;

	return (
		<li className="ldg-item">
			<div className="ldg-item-top">
				<div className="ldg-item-badges">
					<span className={`ldg-pill ldg-kind-${row.kind}`}>{kindLabel}</span>
					<span className={`ldg-pill ldg-sev-${row.severity}`}>{sevLabel}</span>
					<code className="ldg-cat">{row.category}</code>
					{lang === 'zh' && <span className="ldg-lang-tag">{b.ledgerOriginalEnglish}</span>}
				</div>
				<div className="ldg-item-meta">
					<span className="bd-num">{shortDate(row.fixed_at)}</span>
					{row.fix_commit ? (
						<a href={row.fix_commit.url} target="_blank" rel="noreferrer" className="ldg-commit">
							<code>{row.fix_commit.short}</code> ↗
						</a>
					) : (
						<span className="ldg-pill ldg-pointer-badge">{b.ledgerUpstreamUnfixed}</span>
					)}
				</div>
			</div>

			<div className={`ldg-item-body ${open ? 'open' : ''}`}>
				<p className="ldg-line">
					<strong>{b.ledgerRootCause}: </strong>
					{row.root_cause_redacted ? (
						<em className="ldg-redacted">{b.ledgerRedactedExcerpt}</em>
					) : (
						row.root_cause
					)}
				</p>
				{open && (
					<>
						<p className="ldg-line">
							<strong>{b.ledgerResolution}: </strong>
							{row.resolution}
						</p>
						<p className="ldg-line">
							<strong>{b.ledgerVerification}: </strong>
							{row.verification_evidence}
						</p>
						{row.task_refs && row.task_refs.length > 0 && (
							<div className="ldg-refs">
								<span className="ldg-refs-label">{b.ledgerTaskRefs(row.task_refs.length)}</span>
								<div className="ldg-refs-list">
									{row.task_refs.map((tr) => (
										<code key={`${tr.task_id}:${tr.disposition}`} className="qa-ph">
											{tr.task_id} ({tr.disposition})
										</code>
									))}
								</div>
							</div>
						)}
					</>
				)}
			</div>

			<button type="button" className="ldg-toggle" aria-expanded={open} onClick={() => setOpen((v) => !v)}>
				{open ? b.ledgerCollapse : b.ledgerExpand}
			</button>
		</li>
	);
}

function AccelCard({ row, lang }: { row: AccelRow; lang: Lang }) {
	const b = ui[lang].bench;
	return (
		<li className="ldg-item">
			<div className="ldg-item-top">
				<div className="ldg-item-badges">
					{row.speedup_x !== null && <span className="ldg-speedup">{row.speedup_x}×</span>}
					<strong className="ldg-title">{row.title}</strong>
					{lang === 'zh' && <span className="ldg-lang-tag">{b.ledgerOriginalEnglish}</span>}
				</div>
				<div className="ldg-item-meta">
					<span className="bd-num">{shortDate(row.verified_at)}</span>
					{row.commits.map((c) => (
						<a key={c.sha} href={c.url} target="_blank" rel="noreferrer" className="ldg-commit">
							<code>{c.short}</code> ↗
						</a>
					))}
				</div>
			</div>
			<div className="ldg-item-body open">
				<p className="ldg-line">
					<strong>{b.ledgerBaseline}: </strong>
					{row.baseline_summary}
				</p>
				<p className="ldg-line">
					<strong>{b.ledgerOptimization}: </strong>
					{row.optimization_summary}
				</p>
				<p className="ldg-line">
					<strong>{b.ledgerEquivalence}: </strong>
					{row.equivalence_proof}
				</p>
			</div>
			<div className="ldg-item-foot">
				{row.measured_speedup && <span className="bd-num">{row.measured_speedup}</span>}
				{row.zero_leak_verified && <span className="ldg-pill ldg-ok">✓ {b.ledgerZeroLeak}</span>}
			</div>
		</li>
	);
}

export function LedgerPanel({
	errata,
	acceleration,
	globalAcceleration,
	lang,
	loading,
}: {
	errata: ErrataRow[];
	acceleration: AccelRow[];
	globalAcceleration: GlobalAccelRow[];
	lang: Lang;
	loading: boolean;
}) {
	const b = ui[lang].bench;

	return (
		<section id="ledger" className="bd-section" aria-labelledby="bd-ledger-h">
			<div className="bd-section-head">
				<div>
					<span className="db-eyebrow">{b.nav.ledger}</span>
					<h2 id="bd-ledger-h" className="viz-title">
						{b.ledgerTitle}
					</h2>
					<p className="viz-sub">{b.ledgerSub}</p>
				</div>
				{!loading && (
					<span className="bd-count">
						{b.ledgerErrataHeading} {errata.length} · {b.ledgerAccelHeading} {acceleration.length}
					</span>
				)}
			</div>

			{loading ? (
				<p className="empty">{b.loading}</p>
			) : (
				<>
					<div className="ldg-grid">
						<div className="ldg-col">
							<h3 className="ldg-col-title">
								{b.ledgerErrataHeading} <span className="bd-num">{errata.length}</span>
							</h3>
							{errata.length === 0 ? (
								<p className="empty">{b.ledgerErrataEmpty}</p>
							) : (
								<ul className="ldg-list">
									{errata.map((row) => (
										<ErrataCard key={row.id} row={row} lang={lang} />
									))}
								</ul>
							)}
						</div>

						<div className="ldg-col">
							<h3 className="ldg-col-title">
								{b.ledgerAccelHeading} <span className="bd-num">{acceleration.length}</span>
							</h3>
							{acceleration.length === 0 ? (
								<p className="empty">{b.ledgerAccelEmpty}</p>
							) : (
								<ul className="ldg-list">
									{acceleration.map((row) => (
										<AccelCard key={row.id} row={row} lang={lang} />
									))}
								</ul>
							)}
						</div>
					</div>

					{globalAcceleration.length > 0 && (
						<details className="ldg-global">
							<summary>{b.ledgerGlobalAccel(globalAcceleration.length)}</summary>
							<ul className="ldg-global-list">
								{globalAcceleration.map((g) => (
									<li key={g.id}>
										<strong>{g.title}</strong>
										<span className="bd-num">{g.measured_speedup}</span>
										<span className="bd-num">{shortDate(g.verified_at)}</span>
									</li>
								))}
							</ul>
						</details>
					)}
				</>
			)}
		</section>
	);
}
