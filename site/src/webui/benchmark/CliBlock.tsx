import { useState, type KeyboardEvent } from 'react';
import { ui, type Lang } from '../../i18n/ui';
import { CheckIcon, CopyIcon } from '../Icons';

export type CliCommands = Partial<Record<'pull' | 'run' | 'certify', string>>;

const ORDER = ['pull', 'run', 'certify'] as const;

/** Segmented pull / run / certify commands with a copy button (only for onboarded benchmarks). */
export function CliBlock({ cli, lang, loading }: { cli: CliCommands | null; lang: Lang; loading: boolean }) {
	const t = ui[lang];
	const b = t.bench;
	const available = ORDER.filter((k) => cli?.[k]);
	const [tab, setTab] = useState<(typeof ORDER)[number]>('run');
	const [copied, setCopied] = useState(false);
	const active = available.includes(tab) ? tab : available[0];
	const cmd = active ? cli?.[active] ?? '' : '';

	const copy = () => {
		if (!cmd) return;
		navigator.clipboard?.writeText(cmd);
		setCopied(true);
		window.setTimeout(() => setCopied(false), 1500);
	};

	const onKeyDown = (e: KeyboardEvent<HTMLElement>) => {
		if (!active || available.length < 2) return;
		const idx = available.indexOf(active);
		let next = -1;
		if (e.key === 'ArrowRight') next = (idx + 1) % available.length;
		else if (e.key === 'ArrowLeft') next = (idx - 1 + available.length) % available.length;
		else if (e.key === 'Home') next = 0;
		else if (e.key === 'End') next = available.length - 1;
		if (next >= 0) {
			e.preventDefault();
			const nextTab = available[next];
			setTab(nextTab);
			setCopied(false);
			document.getElementById(`bd-cli-tab-${nextTab}`)?.focus();
		}
	};

	return (
		<section className="bd-section" id="reproduce" aria-labelledby="bd-cli-title">
			<div className="bd-section-head">
				<div>
					<h2 id="bd-cli-title" className="viz-title">
						{b.cliTitle}
					</h2>
					<p className="viz-sub">{b.cliSub}</p>
				</div>
			</div>
			{loading ? (
				<p className="bd-empty-bar">{b.loading}</p>
			) : available.length === 0 ? (
				<p className="bd-empty-bar">{b.cliEmpty}</p>
			) : (
				<div className="bd-cli">
					<div className="bd-cli-bar">
						<div className="lb2-sub-tabs" role="tablist" aria-label={b.cliTitle} onKeyDown={onKeyDown}>
							{available.map((k) => (
								<button
									key={k}
									id={`bd-cli-tab-${k}`}
									type="button"
									role="tab"
									aria-selected={active === k}
									aria-controls="bd-cli-panel"
									tabIndex={active === k ? 0 : -1}
									className={`lb2-sub-tab${active === k ? ' active' : ''}`}
									onClick={() => {
										setTab(k);
										setCopied(false);
									}}
								>
									{b.cliTabs[k]}
								</button>
							))}
						</div>
						<button type="button" className="sig-inline-action" onClick={copy}>
							{copied ? <CheckIcon size={13} /> : <CopyIcon size={13} />}
							<span>{copied ? t.start.copied : t.start.copy}</span>
						</button>
					</div>
					<pre
						id="bd-cli-panel"
						className="db-cmd-pre bd-cli-pre"
						role="tabpanel"
						aria-labelledby={active ? `bd-cli-tab-${active}` : undefined}
					>
						{cmd
							.split('\n')
							.filter(Boolean)
							.map((line) => `$ ${line}`)
							.join('\n')}
					</pre>
				</div>
			)}
		</section>
	);
}
