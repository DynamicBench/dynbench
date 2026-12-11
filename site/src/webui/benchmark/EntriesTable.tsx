import { ui, type Lang } from '../../i18n/ui';
import { numberFmt } from '../data';
import type { AccelRow, EntryDetail, SotaTaskRow } from '../dataClient';
import { LifecyclePips, reachedCount, type PipState } from '../shared/LifecyclePips';
import { shortDate } from '../format';

/**
 * Per-entry lifecycle following §2.1 of the redesign spec: certified → onboarded, a verified non-global
 * speedup naming the entry → optimized, scored tasks → evaluated, an active/graduated public SOTA row →
 * SOTA-Fail. Audit/archive have no per-entry public field yet, so they stay unreached (or unpublished).
 */
function entryPips(e: EntryDetail, accel: AccelRow[], sotaRows: SotaTaskRow[], sotaPublished: boolean): PipState[] {
	const optimized = accel.some((a) => a.catalog_ids.includes(e.id) && a.zero_leak_verified && Boolean(a.equivalence_proof));
	const sota = sotaRows.some((r) => r.catalog_id === e.id && (r.status === 'active' || r.status === 'graduated'));
	const later: PipState = sotaPublished ? 'off' : 'unpublished';
	return [e.state === 'certified' ? 'on' : 'off', optimized ? 'on' : 'skip', e.state === 'certified' && e.tested > 0 ? 'on' : 'off', later, later, sota ? 'on' : later];
}

/** Every catalog entry of the family with kind, certify state, level, coverage and lifecycle pips. */
export function EntriesTable({
	entries,
	accel,
	sotaRows,
	sotaPublished,
	lang,
	loading,
}: {
	entries: EntryDetail[] | null;
	accel: AccelRow[];
	sotaRows: SotaTaskRow[];
	sotaPublished: boolean;
	lang: Lang;
	loading: boolean;
}) {
	const t = ui[lang];
	const b = t.bench;
	return (
		<section className="bd-section" id="entries" aria-labelledby="bd-entries-title">
			<div className="bd-section-head">
				<div>
					<h2 id="bd-entries-title" className="viz-title">
						{b.entriesTitle}
					</h2>
					<p className="viz-sub">{b.entriesSub}</p>
				</div>
				{entries && entries.length > 0 && <span className="bd-count">{b.entries(entries.length)}</span>}
			</div>
			{loading ? (
				<p className="tonal-muted">{b.loading}</p>
			) : !entries || entries.length === 0 ? (
				<p className="tonal-muted">{b.entriesEmpty}</p>
			) : (
				<div className="db-table-wrap">
					<table className="db-table bd-entries">
						<thead>
							<tr>
								<th>{b.col.id}</th>
								<th>{b.col.kind}</th>
								<th>{b.col.state}</th>
								<th>{b.col.level}</th>
								<th>{b.col.coverage}</th>
								<th>{b.col.tested}</th>
								<th>{b.col.license}</th>
								<th>{b.col.certified}</th>
								<th>{b.col.lifecycle}</th>
							</tr>
						</thead>
						<tbody>
							{entries.map((e) => {
								const pips = entryPips(e, accel, sotaRows, sotaPublished);
								return (
									<tr key={e.id}>
										<td>
											<code>{e.id}</code>
										</td>
										<td>{e.kind}</td>
										<td>
											<span className={`bd-state bd-state-${e.state}`}>{t.status.records[e.state] || e.state}</span>
										</td>
										<td title={t.status.levelNotes[Math.max(0, e.level)] || undefined}>L{Math.max(0, e.level)}</td>
										<td>{t.status.coverage[e.coverage] || e.coverage}</td>
										<td className="bd-num">
											{numberFmt(e.tested || 0, lang)} / {e.tasks ? numberFmt(e.tasks, lang) : '—'}
										</td>
										<td>{b.licenseClass[e.license_class] || e.license_class}</td>
										<td className="bd-num">{shortDate(e.certified_at)}</td>
										<td>
											<LifecyclePips states={pips} label={b.lifecycleProgress(reachedCount(pips), pips.length)} />
										</td>
									</tr>
								);
							})}
						</tbody>
					</table>
				</div>
			)}
		</section>
	);
}
