import { Fragment, useEffect, useRef, useState, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { ui, type Lang } from '../../i18n/ui';

type T = (typeof ui)['zh']['console'];

export const tc = (lang: Lang): T => ui[lang].console;

/** "3 min ago" from an ISO time; '—' when missing. */
export function ago(iso: string | null | undefined, now: number, t: T) {
	if (!iso) return t.none;
	const then = Date.parse(iso);
	if (Number.isNaN(then)) return t.none;
	const s = Math.max(0, Math.round((now - then) / 1000));
	if (s < 60) return t.ago(s, 's');
	if (s < 3600) return t.ago(Math.floor(s / 60), 'm');
	if (s < 86400) return t.ago(Math.floor(s / 3600), 'h');
	return t.ago(Math.floor(s / 86400), 'd');
}

export function duration(seconds: number | null | undefined, t: T) {
	if (seconds === null || seconds === undefined || seconds < 0) return t.none;
	const h = Math.floor(seconds / 3600);
	const m = Math.floor((seconds % 3600) / 60);
	return t.duration(h, m, Math.floor(seconds % 60));
}

/** Local date and time, short. */
export function stamp(iso: string | null | undefined, lang: Lang) {
	if (!iso) return '—';
	const d = new Date(iso);
	if (Number.isNaN(d.getTime())) return iso;
	return d.toLocaleString(lang === 'zh' ? 'zh-CN' : 'en-US', { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false });
}

export type Tone = 'ok' | 'warn' | 'bad' | 'info' | 'live' | 'muted' | 'accent';

/** A status chip: the text always says the state; the colour only repeats it. */
export function Chip({ tone = 'muted', children, title, dot = false }: { tone?: Tone; children: ReactNode; title?: string; dot?: boolean }) {
	return (
		<span className={`chip chip-${tone}`} title={title}>
			{dot && <span className="chip-dot" aria-hidden="true" />}
			{children}
		</span>
	);
}

export const workerTone = (state: string): Tone =>
	({ running: 'live', certifying: 'accent', done: 'ok', failed: 'bad', blocked: 'warn', queued: 'muted' })[state] as Tone ?? 'muted';
export const certifyTone = (result: string | null | undefined): Tone =>
	result === 'pass' ? 'ok' : result === 'pass-with-skips' ? 'info' : result === 'fail' ? 'bad' : 'muted';
export const planTone = (status: string): Tone =>
	({ done: 'ok', usable: 'info', partial: 'warn', todo: 'muted', skipped: 'muted' })[status] as Tone ?? 'muted';
export const runTone = (state: string): Tone => ({ running: 'live', finished: 'ok', failed: 'bad', stopped: 'muted' })[state] as Tone ?? 'muted';

/** A horizontal stacked bar with a text equivalent for screen readers. */
export function StackBar({ parts, total, label }: { parts: { value: number; tone: Tone; label: string }[]; total?: number; label?: string }) {
	const sum = total ?? parts.reduce((n, p) => n + p.value, 0);
	const text = label ?? parts.map((p) => `${p.label} ${p.value}`).join(', ');
	return (
		<span className="stackbar" role="img" aria-label={text} title={text}>
			{sum > 0 &&
				parts.map((p, i) =>
					p.value > 0 ? <span key={i} className={`seg-${p.tone}`} style={{ width: `${(p.value / sum) * 100}%` }} /> : null,
				)}
		</span>
	);
}

export function Kpi({ label, value, sub, tone, children }: { label: string; value: ReactNode; sub?: ReactNode; tone?: Tone; children?: ReactNode }) {
	return (
		<div className={`kpi${tone ? ` kpi-${tone}` : ''}`}>
			<span className="kpi-label">{label}</span>
			<strong className="kpi-value">{value}</strong>
			{sub && <span className="kpi-sub">{sub}</span>}
			{children}
		</div>
	);
}

/** Inline Markdown: `code`, **bold** and [links](url). Everything else stays text. */
export function Inline({ text, onLink }: { text: string; onLink?: (href: string) => boolean }) {
	const out: ReactNode[] = [];
	const pattern = /`([^`]+)`|\*\*([^*]+)\*\*|\[([^\]]+)\]\(([^)\s]+)\)/g;
	let last = 0;
	let match: RegExpExecArray | null;
	let key = 0;
	while ((match = pattern.exec(text))) {
		if (match.index > last) out.push(text.slice(last, match.index));
		if (match[1] !== undefined) out.push(<code key={key++}>{match[1]}</code>);
		else if (match[2] !== undefined) out.push(<strong key={key++}>{match[2]}</strong>);
		else {
			const href = match[4];
			const external = /^https?:\/\//.test(href);
			out.push(
				external ? (
					<a key={key++} href={href} target="_blank" rel="noreferrer">
						{match[3]}
					</a>
				) : onLink ? (
					<a
						key={key++}
						href={`#${href}`}
						onClick={(e) => {
							if (onLink(href)) e.preventDefault();
						}}
					>
						{match[3]}
					</a>
				) : (
					<span key={key++} className="md-link">
						{match[3]}
					</span>
				),
			);
		}
		last = pattern.lastIndex;
	}
	if (last < text.length) out.push(text.slice(last));
	return <>{out}</>;
}

/** Block Markdown for reports: headings, paragraphs, lists, tables and fenced code. */
export function Markdown({ text, onLink }: { text: string; onLink?: (href: string) => boolean }) {
	const blocks: ReactNode[] = [];
	const lines = text.replace(/\r/g, '').split('\n');
	let i = 0;
	let key = 0;
	while (i < lines.length) {
		const line = lines[i];
		if (!line.trim()) {
			i++;
			continue;
		}
		if (line.startsWith('```')) {
			const body: string[] = [];
			i++;
			while (i < lines.length && !lines[i].startsWith('```')) body.push(lines[i++]);
			i++;
			blocks.push(<pre key={key++}>{body.join('\n')}</pre>);
			continue;
		}
		const heading = /^(#{1,4})\s+(.*)$/.exec(line);
		if (heading) {
			const level = Math.min(6, heading[1].length + 2);
			const H = `h${level}` as 'h3';
			blocks.push(
				<H key={key++}>
					<Inline text={heading[2]} onLink={onLink} />
				</H>,
			);
			i++;
			continue;
		}
		if (line.trim().startsWith('|')) {
			const rows: string[][] = [];
			while (i < lines.length && lines[i].trim().startsWith('|')) {
				const cells = lines[i].trim().replace(/^\||\|$/g, '').split('|').map((c) => c.trim());
				if (!cells.every((c) => /^:?-{2,}:?$/.test(c))) rows.push(cells);
				i++;
			}
			if (!rows.length) continue;
			const [head, ...body] = rows;
			blocks.push(
				<div className="md-table" key={key++}>
					<table>
						<thead>
							<tr>
								{head.map((c, j) => (
									<th key={j} scope="col">
										<Inline text={c} onLink={onLink} />
									</th>
								))}
							</tr>
						</thead>
						<tbody>
							{body.map((r, k) => (
								<tr key={k}>
									{r.map((c, j) => (
										<td key={j}>
											<Inline text={c} onLink={onLink} />
										</td>
									))}
								</tr>
							))}
						</tbody>
					</table>
				</div>,
			);
			continue;
		}
		if (/^\s*([-*]|\d+\.)\s+/.test(line)) {
			const ordered = /^\s*\d+\./.test(line);
			const items: string[] = [];
			while (i < lines.length && lines[i].trim() && !lines[i].trim().startsWith('|') && !/^#{1,4}\s/.test(lines[i])) {
				if (/^\s*([-*]|\d+\.)\s+/.test(lines[i])) items.push(lines[i].replace(/^\s*([-*]|\d+\.)\s+/, ''));
				else items[items.length - 1] += ` ${lines[i].trim()}`;
				i++;
			}
			const L = ordered ? 'ol' : 'ul';
			blocks.push(
				<L key={key++}>
					{items.map((item, j) => (
						<li key={j}>
							<Inline text={item} onLink={onLink} />
						</li>
					))}
				</L>,
			);
			continue;
		}
		const para: string[] = [];
		while (i < lines.length && lines[i].trim() && !/^(#{1,4}\s|```|\s*\||\s*([-*]|\d+\.)\s)/.test(lines[i])) para.push(lines[i++]);
		if (!para.length) para.push(lines[i++]);
		blocks.push(
			<p key={key++}>
				{para.map((p, j) => (
					<Fragment key={j}>
						{j > 0 && ' '}
						<Inline text={p} onLink={onLink} />
					</Fragment>
				))}
			</p>,
		);
	}
	return <div className="md">{blocks}</div>;
}

/** A side panel over the page; Escape or the close button dismisses it and focus returns to the opener. */
export function Drawer({ title, sub, onClose, closeLabel, children, actions }: { title: ReactNode; sub?: ReactNode; onClose: () => void; closeLabel: string; children: ReactNode; actions?: ReactNode }) {
	const ref = useRef<HTMLDivElement>(null);
	const closeRef = useRef(onClose);
	closeRef.current = onClose;
	useEffect(() => {
		const opener = document.activeElement as HTMLElement | null;
		ref.current?.focus();
		const onKey = (e: KeyboardEvent) => e.key === 'Escape' && closeRef.current();
		document.addEventListener('keydown', onKey);
		return () => {
			document.removeEventListener('keydown', onKey);
			opener?.focus?.();
		};
	}, []);
	// Rendered into <body>, so container queries and sticky headers on the page never trap the fixed panel.
	return createPortal(
		<div className="drawer-wrap">
			<div className="drawer-scrim" onClick={onClose} aria-hidden="true" />
			<div className="drawer" role="dialog" aria-modal="true" aria-label={typeof title === 'string' ? title : undefined} tabIndex={-1} ref={ref}>
				<header className="drawer-head">
					<div>
						<h2>{title}</h2>
						{sub && <p className="drawer-sub">{sub}</p>}
					</div>
					<div className="drawer-actions">
						{actions}
						<button type="button" className="ghost" onClick={onClose}>
							{closeLabel} <span aria-hidden="true">✕</span>
						</button>
					</div>
				</header>
				<div className="drawer-body">{children}</div>
			</div>
		</div>,
		document.body,
	);
}

/** True while the viewport is at most `px` wide (false during the static render). */
export function useNarrow(px = 760) {
	const [narrow, setNarrow] = useState(false);
	useEffect(() => {
		const query = matchMedia(`(max-width: ${px}px)`);
		const update = () => setNarrow(query.matches);
		update();
		query.addEventListener('change', update);
		return () => query.removeEventListener('change', update);
	}, [px]);
	return narrow;
}

const ACRONYMS = new Set(['gpt', 'glm', 'llm', 'ai', 'oss', 'qwq']);
/** A short, readable model name from a routed id: "provider/tier/claude-sonnet" → "Claude Sonnet", "gateway/gpt-5" → "GPT-5". */
export function modelLabel(id: string | null | undefined) {
	if (!id) return '—';
	const words = (id.split('/').pop() ?? id).split(/[-_\s]+/).filter(Boolean);
	const out: string[] = [];
	for (const w of words) {
		const lower = w.toLowerCase();
		if (ACRONYMS.has(lower)) out.push(w.toUpperCase());
		else if (/^[\d.]+[a-z]?$/i.test(w) && out.length && ACRONYMS.has(out[out.length - 1].toLowerCase())) out[out.length - 1] += `-${w}`;
		else out.push(/^\d/.test(w) ? w : w[0].toUpperCase() + w.slice(1));
	}
	return out.join(' ');
}

/** A section heading with an optional note and right-aligned controls. */
export function Section({ title, note, controls, children, id }: { title: ReactNode; note?: ReactNode; controls?: ReactNode; children: ReactNode; id?: string }) {
	return (
		<section className="c-section" aria-labelledby={id}>
			<div className="c-section-head">
				<div>
					<h2 id={id}>{title}</h2>
					{note && <p className="c-note">{note}</p>}
				</div>
				{controls && <div className="c-controls">{controls}</div>}
			</div>
			{children}
		</section>
	);
}
