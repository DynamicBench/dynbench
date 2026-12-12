import { ui, type Lang } from '../../i18n/ui';
import type { ShowcaseTask } from '../dataClient';
import { consoleCommand, isPermissive } from '../showcase';
import { CommandLine } from './CopyButton';

function LockIcon({ open, size = 13 }: { open: boolean; size?: number }) {
	return (
		<svg width={size} height={size} viewBox="0 0 16 16" fill="none" aria-hidden="true" focusable="false">
			<rect x="3" y="7" width="10" height="7" rx="1.6" stroke="currentColor" strokeWidth="1.4" />
			<path
				d={open ? 'M5.5 7V5a2.5 2.5 0 0 1 4.9-.7' : 'M5.5 7V5a2.5 2.5 0 0 1 5 0v2'}
				stroke="currentColor"
				strokeWidth="1.4"
				strokeLinecap="round"
			/>
		</svg>
	);
}

/** 🔓 permissive / 🔒 pointer-only glyph with an accessible label and hint. */
export function LicenseGlyph({ task, lang, withLabel = false }: { task: ShowcaseTask; lang: Lang; withLabel?: boolean }) {
	const s = ui[lang].sf;
	const open = isPermissive(task);
	const label = open ? s.license.preview : s.license.pointer;
	const hint = open ? s.licenseHint.preview : s.licenseHint.pointer;
	return (
		<span className={`v6-lic ${open ? 'is-open' : 'is-locked'}`} title={`${task.license?.spdx ? `${task.license.spdx} · ` : ''}${hint}`}>
			<LockIcon open={open} />
			{withLabel ? <span>{label}</span> : <span className="v6-sr">{label}</span>}
		</span>
	);
}

function hostPath(url: string): string {
	return url.replace(/^https?:\/\//, '').replace(/\/$/, '');
}

/**
 * Static L0 disclosure card: upstream pointer, SPDX badge and the one-click local console command. Never renders
 * third-party task content (prompt, reference, responses); the live inspector replaces it under `dynbench console`.
 */
export function LicenseGate({ task, lang }: { task: ShowcaseTask; lang: Lang }) {
	const d = ui[lang].sf.drawer;
	const url = task.upstream?.url ?? null;
	const row = task.upstream?.row_url ?? null;
	return (
		<div className="v6-gate">
			<div className="v6-gate-head">
				<LicenseGlyph task={task} lang={lang} withLabel />
				{task.license?.spdx && <code className="v6-spdx">{task.license.spdx}</code>}
			</div>
			<p className="v6-gate-title">{d.pointerTitle}</p>
			<p className="v6-gate-body">{d.pointerBody}</p>
			{(url || row) && (
				<dl className="v6-kv">
					{url && (
						<>
							<dt>{d.upstream}</dt>
							<dd>
								<a href={url} target="_blank" rel="noreferrer" className="v6-break">
									{hostPath(url)}
								</a>
							</dd>
						</>
					)}
					{row && (
						<>
							<dt>{d.upstreamRow}</dt>
							<dd>
								<a href={row} target="_blank" rel="noreferrer" className="v6-break">
									{hostPath(row)}
								</a>
							</dd>
						</>
					)}
				</dl>
			)}
			<CommandLine cmd={consoleCommand(task)} label={d.copyCmd} copiedLabel={d.copied} />
		</div>
	);
}
