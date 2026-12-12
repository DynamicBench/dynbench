import { useEffect, useRef, useState, type ReactNode } from 'react';
import { ui, type Lang } from '../i18n/ui';
import { asset, link } from './data';
import { ChevronDownIcon, GithubIcon, GlobeIcon, MoonIcon, SunIcon } from './Icons';

const THEME_KEY = 'starlight-theme';
type Theme = 'light' | 'dark';

function useTheme() {
	const [theme, setTheme] = useState<Theme>('light');
	useEffect(() => {
		setTheme(document.documentElement.dataset.theme === 'dark' ? 'dark' : 'light');
	}, []);
	const toggle = () => {
		const next = theme === 'dark' ? 'light' : 'dark';
		document.documentElement.dataset.theme = next;
		localStorage.setItem(THEME_KEY, next);
		setTheme(next);
	};
	return [theme, toggle] as const;
}

export type Page = 'home' | 'leaderboard' | 'status' | 'sota-fail' | 'console';
const PATHS: Record<Page, string> = {
	home: '',
	leaderboard: 'leaderboard/',
	status: 'benchmarks/',
	'sota-fail': 'sota-fail/',
	console: 'console/',
};

const DOC_GROUPS: Record<Lang, { title: string; items: { label: string; href: string }[] }[]> = {
	zh: [
		{
			title: '架构与上手',
			items: [
				{ label: '架构全景与流程图', href: 'start/vision/' },
				{ label: '快速开始', href: 'start/quickstart/' },
				{ label: '六层注入接口规范', href: 'arch/interfaces/' },
				{ label: '公私配置与数据边界', href: 'arch/site-data-contract/' },
			],
		},
		{
			title: '流程与 SOP',
			items: [
				{ label: '基准接入 SOP', href: 'arch/onboarding-sop/' },
				{ label: '三阶段验收 SOP', href: 'arch/verification-sop/' },
				{ label: 'SOTA-Fail 构建 SOP', href: 'arch/sota-fail-sop/' },
				{ label: '贡献与 Agent 扩展', href: 'contribute/agent-native/' },
			],
		},
		{
			title: '平台与清单',
			items: [
				{ label: '统一桌面与跨平台', href: 'platform/desktop/' },
				{ label: '按需数据下载管理', href: 'arch/on-demand-data/' },
				{ label: '榜单设计总览', href: 'tracks/' },
				{ label: '本地控制台', href: 'console/' },
			],
		},
	],
	en: [
		{
			title: 'Architecture & Start',
			items: [
				{ label: 'Architecture & Flowcharts', href: 'start/vision/' },
				{ label: 'Quickstart', href: 'start/quickstart/' },
				{ label: '6-Layer Injection Spec', href: 'arch/interfaces/' },
				{ label: 'Data & Privacy Boundary', href: 'arch/site-data-contract/' },
			],
		},
		{
			title: 'Workflows & SOPs',
			items: [
				{ label: 'Onboarding SOP', href: 'arch/onboarding-sop/' },
				{ label: 'Verification SOP', href: 'arch/verification-sop/' },
				{ label: 'SOTA-Fail SOP', href: 'arch/sota-fail-sop/' },
				{ label: 'Contributing & Agents', href: 'contribute/agent-native/' },
			],
		},
		{
			title: 'Platforms & Tools',
			items: [
				{ label: 'Desktop & Cross-Platform', href: 'platform/desktop/' },
				{ label: 'On-Demand Lazy Data', href: 'arch/on-demand-data/' },
				{ label: 'Dynamic Tracks', href: 'tracks/' },
				{ label: 'Local Console', href: 'console/' },
			],
		},
	],
};

export function Shell({
	page,
	path,
	repo,
	lang,
	wide = false,
	children,
}: {
	page: Page;
	/** Page path under the language prefix when it differs from the section root (e.g. 'benchmarks/<id>/'); keeps the language switch on the same page. */
	path?: string;
	repo: string;
	lang: Lang;
	wide?: boolean;
	children: ReactNode;
}) {
	const [theme, toggleTheme] = useTheme();
	const [docsOpen, setDocsOpen] = useState(false);
	const pagePath = path ?? PATHS[page];
	const [langHref, setLangHref] = useState<string>(() => link(pagePath, lang === 'zh' ? 'en' : 'zh'));
	const menuRef = useRef<HTMLDivElement>(null);
	const closeTimer = useRef<number | null>(null);

	const t = ui[lang];
	const other: Lang = lang === 'zh' ? 'en' : 'zh';
	const current = (p: Page) => (page === p ? 'page' : undefined);

	useEffect(() => {
		if (typeof window !== 'undefined') {
			setLangHref(`${link(pagePath, other)}${window.location.search}${window.location.hash}`);
		}
	}, [pagePath, other]);

	useEffect(() => {
		const onKey = (e: KeyboardEvent) => {
			if (e.key === 'Escape') {
				setDocsOpen(false);
				if (document.activeElement instanceof HTMLElement && menuRef.current?.contains(document.activeElement)) {
					document.activeElement.blur();
				}
			}
		};
		const onClickOut = (e: MouseEvent) => {
			if (menuRef.current && !menuRef.current.contains(e.target as Node)) {
				setDocsOpen(false);
			}
		};
		document.addEventListener('keydown', onKey);
		document.addEventListener('mousedown', onClickOut);
		return () => {
			document.removeEventListener('keydown', onKey);
			document.removeEventListener('mousedown', onClickOut);
		};
	}, []);

	const openMenu = () => {
		if (closeTimer.current) window.clearTimeout(closeTimer.current);
		setDocsOpen(true);
	};
	const scheduleClose = () => {
		if (closeTimer.current) window.clearTimeout(closeTimer.current);
		closeTimer.current = window.setTimeout(() => setDocsOpen(false), 160);
	};

	const groups = DOC_GROUPS[lang];

	return (
		<div className={wide ? 'webui wide' : 'webui'}>
			<header className="topbar db-topbar">
				<a className="brand" href={link('', lang)}>
					<img src={asset('favicon.svg')} alt="" width={28} height={28} />
					<span>DynBench</span>
				</a>
				<nav className="db-nav" aria-label={t.nav.main}>
					<a className="db-nav-link" href={link('', lang)} aria-current={current('home')}>
						{t.nav.home}
					</a>
					<a className="db-nav-link" href={link('benchmarks/', lang)} aria-current={current('status')}>
						{t.nav.benchmarks}
					</a>
					<a className="db-nav-link" href={link('sota-fail/', lang)} aria-current={current('sota-fail')}>
						{t.nav.sotaFail}
					</a>
					<a className="db-nav-link" href={link('leaderboard/', lang)} aria-current={current('leaderboard')}>
						{t.nav.leaderboard}
					</a>
					<div
						ref={menuRef}
						className={`db-dropdown${docsOpen ? ' open' : ''}`}
						onMouseEnter={openMenu}
						onMouseLeave={scheduleClose}
					>
						<div className="db-dropdown-split">
							<a
								className="db-nav-link db-dropdown-link"
								href={link('start/vision/', lang)}
								onFocus={openMenu}
							>
								<span>{t.nav.docs}</span>
							</a>
							<button
								type="button"
								className="db-dropdown-caret"
								aria-label={lang === 'zh' ? '展开文档导航' : 'Toggle docs menu'}
								aria-haspopup="menu"
								aria-expanded={docsOpen}
								onClick={() => setDocsOpen((v) => !v)}
							>
								<ChevronDownIcon size={13} className="db-chevron" />
							</button>
						</div>
						<div className="db-dropdown-panel db-dropdown-mega" role="menu">
							{groups.map((grp) => (
								<div key={grp.title} className="db-dropdown-col">
									<div className="db-dropdown-group-title">{grp.title}</div>
									{grp.items.map((m) => (
										<a key={m.href} role="menuitem" className="db-dropdown-item" href={link(m.href, lang)}>
											{m.label}
										</a>
									))}
								</div>
							))}
						</div>
					</div>
				</nav>
				<div className="db-nav-utils">
					<a className="db-icon-btn" href={repo} aria-label={t.nav.github} title={t.nav.github}>
						<GithubIcon size={16} />
					</a>
					<a
						className="db-util-pill"
						href={langHref}
						hrefLang={other}
						lang={other}
						title={t.switchTo.title}
					>
						<GlobeIcon size={13} />
						<span>{t.switchTo.label}</span>
					</a>
					<button
						type="button"
						className="db-icon-btn"
						onClick={toggleTheme}
						aria-label={theme === 'dark' ? t.nav.toLight : t.nav.toDark}
						title={theme === 'dark' ? t.nav.toLight : t.nav.toDark}
					>
						{theme === 'dark' ? <SunIcon size={16} /> : <MoonIcon size={16} />}
					</button>
				</div>
			</header>
			<main>{children}</main>
			<footer className="footer db-footer">
				<div className="footer-copy">
					<p>
						{t.footer.license}
						<a href={link('project/credits/', lang)}>{t.footer.credits}</a>
						{t.footer.end}
					</p>
					<p className="footer-links">
						<a href={link('start/vision/', lang)}>{lang === 'zh' ? '架构与流程图' : 'Architecture'}</a>
						<a href={link('arch/site-data-contract/', lang)}>{lang === 'zh' ? '数据公私边界' : 'Data Boundary'}</a>
						<a href={link('roadmap/changelog/', lang)}>{t.footer.changelog}</a>
						<a href={`${repo}/issues`}>{t.footer.issue}</a>
						<a href={repo}>{t.nav.github}</a>
					</p>
				</div>
			</footer>
		</div>
	);
}
