import { ui, type Lang } from '../../i18n/ui';

/** Calm status pill for a SOTA-Fail task (`active` / `candidate_verified` / `graduated` / `disputed` / `retired`). */
export function StatusBadge({ status, lang, short = false }: { status: string; lang: Lang; short?: boolean }) {
	const s = ui[lang].sf;
	const label = (short ? s.statusShort[status] : s.status[status]) || status;
	return (
		<span className={`v6-status v6-status-${status}`} title={s.statusHint[status] || undefined}>
			<i aria-hidden="true" />
			{label}
		</span>
	);
}
