import { useEffect, useState } from 'react';
import { ui, type Lang } from '../../i18n/ui';

export const DETAIL_SECTIONS = ['lifecycle', 'taxonomy', 'explorer', 'ledger', 'screening', 'evolution', 'reproduce', 'protocol', 'entries'] as const;
export type DetailSection = (typeof DETAIL_SECTIONS)[number];

/** Sticky in-page anchor navigation; tracks scroll position deterministically so exactly one tab is active, including the bottom section. */
export function SectionNav({ lang, ready = true, sections = DETAIL_SECTIONS }: { lang: Lang; ready?: boolean; sections?: readonly DetailSection[] }) {
	const b = ui[lang].bench;
	const [current, setCurrent] = useState<string>(sections[0]);

	useEffect(() => {
		if (typeof window === 'undefined' || sections.length === 0) return;

		const hash = window.location.hash.slice(1);
		const wantsHash = Boolean(hash && (sections as readonly string[]).includes(hash));
		if (wantsHash) setCurrent(hash);
		let scrolledToHash = false;

		const computeActive = () => {
			// When scrolled near the bottom of the page, highlight the last present section (e.g. `entries`).
			const atBottom = window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 28;
			if (atBottom) {
				for (let i = sections.length - 1; i >= 0; i--) {
					if (document.getElementById(sections[i])) {
						setCurrent(sections[i]);
						return;
					}
				}
			}

			// Otherwise pick the last section whose top has crossed the sticky header offset.
			const offset = 136;
			let active: string | null = null;
			let firstFound: string | null = null;
			for (const id of sections) {
				const el = document.getElementById(id);
				if (!el) continue;
				if (!firstFound) firstFound = id;
				if (el.getBoundingClientRect().top <= offset) {
					active = id;
				}
			}
			if (active) setCurrent(active);
			else if (firstFound) setCurrent(firstFound);
		};

		const tryHashScroll = () => {
			if (!wantsHash || !ready || scrolledToHash) return;
			const el = document.getElementById(hash);
			if (el) {
				scrolledToHash = true;
				el.scrollIntoView();
				setCurrent(hash);
			}
		};

		let rafId = 0;
		const onScroll = () => {
			if (rafId) return;
			rafId = window.requestAnimationFrame(() => {
				rafId = 0;
				computeActive();
			});
		};

		tryHashScroll();
		computeActive();
		window.addEventListener('scroll', onScroll, { passive: true });
		window.addEventListener('resize', onScroll, { passive: true });

		let mut: MutationObserver | null = null;
		if (typeof MutationObserver !== 'undefined') {
			const root = document.querySelector('.bd-page') ?? document.body;
			mut = new MutationObserver(() => {
				tryHashScroll();
				computeActive();
			});
			mut.observe(root, { childList: true, subtree: true });
		}

		return () => {
			if (rafId) window.cancelAnimationFrame(rafId);
			window.removeEventListener('scroll', onScroll);
			window.removeEventListener('resize', onScroll);
			mut?.disconnect();
		};
	}, [sections, ready]);

	return (
		<div className="bd-nav-wrap">
			<nav className="bd-nav" aria-label={b.navLabel}>
				{sections.map((id) => (
					<a
						key={id}
						href={`#${id}`}
						className={current === id ? 'active' : undefined}
						aria-current={current === id ? 'location' : undefined}
						onClick={() => setCurrent(id)}
					>
						{b.nav[id]}
					</a>
				))}
			</nav>
		</div>
	);
}
