// Right-side task drawer shared by `/sota-fail/` and `/benchmarks/<id>/`: forensic diagnosis, per-model outcome
// matrix, audit trail and the L0 license gate (static) or the full local payload (live `dynbench console`).
// Accessible modal dialog: focus moves in on open, Tab is trapped, Esc / backdrop close, focus returns on close.
import { useEffect, useId, useRef, type KeyboardEvent as ReactKeyboardEvent } from 'react';
import { ui, type Lang } from '../../i18n/ui';
import { benchmarkHref } from '../data';
import type { DataMode, ShowcaseTask, SotaShowcaseFeed } from '../dataClient';
import { shortDate } from '../format';
import { CloseIcon } from '../Icons';
import { localText } from '../showcase';
import { CopyButton } from './CopyButton';
import { LicenseGate } from './LicenseGate';
import { LiveTaskInspector } from './LiveTaskInspector';
import { ModelMatrixTable } from './ModelMatrix';
import { StatusBadge } from './StatusBadge';
import './v6.css';

const FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]), select, textarea, summary, [tabindex]:not([tabindex="-1"])';

export function TaskDrawer({
	task,
	lang,
	mode,
	panel,
	onClose,
	shareUrl,
	showBenchmarkLink = true,
}: {
	task: ShowcaseTask | null;
	lang: Lang;
	mode: DataMode;
	panel?: SotaShowcaseFeed['panel'];
	onClose: () => void;
	/** Absolute deep link (`…?task=<key>`) for the copy-link button. */
	shareUrl: string;
	showBenchmarkLink?: boolean;
}) {
	const s = ui[lang].sf;
	const d = s.drawer;
	const titleId = useId();
	const panelRef = useRef<HTMLDivElement>(null);
	const closeRef = useRef<HTMLButtonElement>(null);
	const returnFocus = useRef<HTMLElement | null>(null);
	const open = Boolean(task);

	useEffect(() => {
		if (!open) return;
		returnFocus.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
		const prevOverflow = document.body.style.overflow;
		document.body.style.overflow = 'hidden';
		const raf = window.requestAnimationFrame(() => closeRef.current?.focus());
		return () => {
			window.cancelAnimationFrame(raf);
			document.body.style.overflow = prevOverflow;
			const back = returnFocus.current;
			if (back && document.contains(back)) back.focus();
		};
	}, [open]);

	useEffect(() => {
		panelRef.current?.scrollTo?.({ top: 0 });
	}, [task?.key]);

	if (!task) return null;

	const onKeyDown = (e: ReactKeyboardEvent<HTMLDivElement>) => {
		if (e.key === 'Escape') {
			e.stopPropagation();
			onClose();
			return;
		}
		if (e.key !== 'Tab' || !panelRef.current) return;
		const nodes = [...panelRef.current.querySelectorAll<HTMLElement>(FOCUSABLE)].filter((n) => n.offsetParent !== null || n === document.activeElement);
		if (nodes.length === 0) return;
		const first = nodes[0];
		const last = nodes[nodes.length - 1];
		if (e.shiftKey && document.activeElement === first) {
			e.preventDefault();
			last.focus();
		} else if (!e.shiftKey && document.activeElement === last) {
			e.preventDefault();
			first.focus();
		}
	};

	const diagnosis = localText(task.diagnosis, lang);
	const audit = task.audit ?? {};
	const famHref = benchmarkHref(task.family_id, lang);
	const live = mode === 'live' || mode === 'offline';
	const trail: { label: string; value: string | null | undefined; mono?: boolean }[] = [
		{ label: d.screened, value: audit.screened_at ? shortDate(audit.screened_at) : null },
		{ label: d.audited, value: audit.audited_at ? shortDate(audit.audited_at) : null },
		{ label: task.status === 'disputed' ? d.disputedAt : d.activated, value: audit.activated_at ? shortDate(audit.activated_at) : null },
		{ label: d.graduated, value: audit.graduated_at ? shortDate(audit.graduated_at) : null },
	].filter((x) => x.value);
	const facts: { label: string; value: string }[] = [
		audit.first_solver ? { label: d.firstSolver, value: audit.first_solver } : null,
		audit.review_ref ? { label: d.reviewRef, value: audit.review_ref } : null,
		task.revision_short ? { label: d.revision, value: task.revision_short } : null,
	].filter(Boolean) as { label: string; value: string }[];

	return (
		<div className="v6-drawer-root" onKeyDown={onKeyDown}>
			<div className="v6-drawer-backdrop" onClick={onClose} aria-hidden="true" />
			<div className={`v6-drawer${live ? ' is-live' : ''}`} role="dialog" aria-modal="true" aria-labelledby={titleId} ref={panelRef}>
				<header className="v6-drawer-head">
					<div className="v6-drawer-ids">
						<StatusBadge status={task.status} lang={lang} />
						{showBenchmarkLink ? (
							<a className="v6-chip" href={famHref}>
								{task.benchmark_name || task.family_id}
							</a>
						) : null}
					</div>
					<div className="v6-drawer-actions">
						<CopyButton text={shareUrl} label={d.copyLink} copiedLabel={d.copied} iconOnly />
						<button type="button" className="v6-icon-btn" onClick={onClose} ref={closeRef} aria-label={d.close} title={d.close}>
							<CloseIcon size={16} />
						</button>
					</div>
					<h2 id={titleId} className="v6-drawer-title">
						<span className="v6-sr">{d.dialogLabel(task.task_id)}</span>
						<code aria-hidden="true">{task.task_id}</code>
					</h2>
				</header>

				<div className="v6-drawer-body">
					<section className="v6-dsec" aria-labelledby={`${titleId}-why`}>
						<h3 id={`${titleId}-why`}>{d.why}</h3>
						<p className={diagnosis ? 'v6-diag' : 'v6-diag is-pending'}>{diagnosis || s.diagnosisPending}</p>
						<div className="v6-tags">
							{task.failure_mode && <span className="v6-tag">{s.failureMode[task.failure_mode] || task.failure_mode}</span>}
							{task.area && <span className="v6-tag">{ui[lang].areas[task.area] || task.area}</span>}
							{audit.errata_id && (
								<a className="v6-tag is-link" href={`${famHref}?tab=engineering`}>
									{d.errata} · <code>{audit.errata_id}</code>
								</a>
							)}
						</div>
					</section>

					<section className="v6-dsec" aria-labelledby={`${titleId}-matrix`}>
						<h3 id={`${titleId}-matrix`}>{d.matrix}</h3>
						<ModelMatrixTable models={task.models} lang={lang} panel={panel} />
					</section>

					{(trail.length > 0 || facts.length > 0) && (
						<section className="v6-dsec" aria-labelledby={`${titleId}-audit`}>
							<h3 id={`${titleId}-audit`}>{d.audit}</h3>
							{trail.length > 0 && (
								<ol className="v6-trail">
									{trail.map((t) => (
										<li key={t.label}>
											<span>{t.label}</span>
											<time>{t.value}</time>
										</li>
									))}
								</ol>
							)}
							{facts.length > 0 && (
								<dl className="v6-kv">
									{facts.map((f) => (
										<div key={f.label} className="v6-kv-row">
											<dt>{f.label}</dt>
											<dd>
												<code>{f.value}</code>
											</dd>
										</div>
									))}
								</dl>
							)}
						</section>
					)}

					<section className="v6-dsec" aria-labelledby={`${titleId}-content`}>
						<h3 id={`${titleId}-content`}>{live ? d.liveTitle : d.content}</h3>
						{live ? (
							<LiveTaskInspector
								familyId={task.family_id}
								taskId={task.task_id}
								mode={mode}
								lang={lang}
								fallback={<LicenseGate task={task} lang={lang} />}
							/>
						) : (
							<LicenseGate task={task} lang={lang} />
						)}
					</section>
				</div>
			</div>
		</div>
	);
}
