import { useEffect, useRef, useState } from 'react';
import { CheckIcon, CopyIcon } from '../Icons';

/** Small copy-to-clipboard button with a transient "copied" state (announced politely to screen readers). */
export function CopyButton({
	text,
	label,
	copiedLabel,
	className = '',
	iconOnly = false,
}: {
	text: string;
	label: string;
	copiedLabel: string;
	className?: string;
	iconOnly?: boolean;
}) {
	const [copied, setCopied] = useState(false);
	const timer = useRef<number | null>(null);
	useEffect(() => () => {
		if (timer.current) window.clearTimeout(timer.current);
	}, []);
	const onClick = () => {
		try {
			void navigator.clipboard?.writeText(text);
		} catch {
			/* clipboard unavailable: the command stays selectable */
		}
		setCopied(true);
		if (timer.current) window.clearTimeout(timer.current);
		timer.current = window.setTimeout(() => setCopied(false), 1600);
	};
	return (
		<button
			type="button"
			className={`v6-copy ${iconOnly ? 'is-icon' : ''} ${className}`.trim()}
			onClick={onClick}
			aria-label={iconOnly ? (copied ? copiedLabel : label) : undefined}
			title={iconOnly ? label : undefined}
		>
			{copied ? <CheckIcon size={13} /> : <CopyIcon size={13} />}
			{!iconOnly && <span>{copied ? copiedLabel : label}</span>}
			<span className="v6-sr" aria-live="polite">
				{copied ? copiedLabel : ''}
			</span>
		</button>
	);
}

/** A one-line shell command with a copy button (`$ cmd` stays selectable and wraps on narrow screens). */
export function CommandLine({ cmd, label, copiedLabel }: { cmd: string; label: string; copiedLabel: string }) {
	return (
		<div className="v6-cmd">
			<code>
				<span aria-hidden="true">$ </span>
				{cmd}
			</code>
			<CopyButton text={cmd} label={label} copiedLabel={copiedLabel} iconOnly />
		</div>
	);
}
