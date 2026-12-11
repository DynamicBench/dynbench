import { useEffect, useState } from 'react';
import { ui, type Lang } from '../../i18n/ui';

export const DETAIL_SECTIONS = ['lifecycle', 'taxonomy', 'explorer', 'ledger', 'screening', 'evolution', 'reproduce', 'protocol', 'entries'] as const;
export type DetailSection = (typeof DETAIL_SECTIONS)[number];

/** Sticky in-page anchor navigation; IntersectionObserver highlights the section in view. */
export function SectionNav({ lang, ready = true, sections = DETAIL_SECTIONS }: { lang: Lang; ready?: boolean; sections?: readonly DetailSection[] }) {
	const b = ui[lang].bench;
	const [current, setCurrent] = useState<string>(sections[0]);

	useEffect(() => {
		if (typeof IntersectionObserver === 'undefined') return;
		const hash = window.location.hash.slice(1);
		const wantsHash = Boolean(hash && (sections as readonly string[]).includes(hash));
		if (wantsHash) setCurrent(hash);
		let scrolledToHash = false;

		const visible = new Map<string, number>();
		const observer = new IntersectionObserver(
			(entries) => {
				for (const e of entries) {
					if (e.isIntersecting) visible.set(e.target.id, e.boundingClientRect.top);
					else visible.delete(e.target.id);
				}
				const first = sections.find((id) => visible.has(id));
				if (first) setCurrent(first);
			},
			{ rootMargin: '-72px 0px -55% 0px', threshold: 0 },
		);

		const observed = new Set<string>();
		const scan = () => {
			for (const id of sections) {
				if (observed.has(id)) continue;
				const el = document.getElementById(id);
				if (!el) continue;
				observed.add(id);
				observer.observe(el);
				if (wantsHash && ready && !scrolledToHash && id === hash) {
					scrolledToHash = true;
					el.scrollIntoView();
				}
			}
			return observed.size >= sections.length;
		};

		let mut: MutationObserver | null = null;
		if (!scan() && typeof MutationObserver !== 'undefined') {
			const root = document.querySelector('.bd-page') ?? document.body;
			mut = new MutationObserver(() => {
				if (scan() && mut) {
					mut.disconnect();
					mut = null;
				}
			});
			mut.observe(root, { childList: true, subtree: true });
		}

		return () => {
			mut?.disconnect();
			observer.disconnect();
		};
	}, [sections, ready]);

	return (
		<nav className="bd-nav" aria-label={b.navLabel}>
			{sections.map((id) => (
				<a key={id} href={`#${id}`} className={current === id ? 'active' : undefined} aria-current={current === id ? 'location' : undefined}>
					{b.nav[id]}
				</a>
			))}
		</nav>
	);
}
