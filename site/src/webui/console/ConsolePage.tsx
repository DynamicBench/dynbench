import { useCallback, useEffect, useState } from 'react';
import { readQueryParam, writeQueryParams } from '../data';
import type { PageBootstrap } from '../dataClient';
import { Benchmarks } from './Benchmarks';
import { Dispatch } from './Dispatch';
import { useConsole, useNow } from './live';
import { Overview } from './Overview';
import { Plan } from './Plan';
import { Inline, tc } from './parts';
import { Runs } from './Runs';
import './console.css';

const TABS = ['overview', 'benchmarks', 'dispatch', 'runs', 'plan'] as const;
type Tab = (typeof TABS)[number];

/** The Console page: dynamically loads split static feeds (`data/*.json`), or polls live `dynbench console` (`/api/*`) every 5s. */
export function ConsolePage({ boot }: { boot: PageBootstrap }) {
	const { data: d, mode, updated, refresh, details, detailLoading, detailErrors, fetchDetail, ensureMatrix, matrixLoading } = useConsole(boot);
	const t = tc(d.lang);
	const now = useNow(1000);
	const [tab, setTab] = useState<Tab>('overview');
	const [stageFilter, setStageFilter] = useState<string | null>(null);
	const [focus, setFocus] = useState<string | null>(null);

	// Read `?stage=` after mount so SSR and initial client hydration match identically.
	useEffect(() => {
		const initialStage = readQueryParam('stage');
		if (initialStage) setStageFilter(initialStage);
	}, []);

	// The tab lives in the URL hash so a reload or shared link opens the same section while preserving query params.
	useEffect(() => {
		const read = () => {
			const hash = location.hash.slice(1) as Tab;
			if (TABS.includes(hash)) setTab(hash);
		};
		read();
		addEventListener('hashchange', read);
		return () => removeEventListener('hashchange', read);
	}, []);

	const go = useCallback((next: string, filter?: string) => {
		const nextTab = next as Tab;
		setTab(nextTab);
		if (nextTab === 'benchmarks') {
			setStageFilter(filter ?? null);
			writeQueryParams({ stage: filter ?? null }, `#${nextTab}`);
		} else {
			setFocus(filter ?? null);
			writeQueryParams({}, `#${nextTab}`);
		}
		window.scrollTo({ top: 0, behavior: 'smooth' });
	}, []);

	const clearFocus = useCallback(() => setFocus(null), []);
	const activeWorkers = d.waves.reduce((n, w) => n + w.workers.filter((x) => x.state === 'running' || x.state === 'certifying').length, 0);
	const badges: Partial<Record<Tab, number>> = { dispatch: activeWorkers, runs: d.runs.filter((r) => r.running).length };
	const seconds = updated ? Math.max(0, Math.round((now - updated.getTime()) / 1000)) : null;

	return (
		<div className="console">
			<section className="console-head">
				<div>
					<h1>{t.title}</h1>
					<p className="muted">{t.intro}</p>
				</div>
				<div className={`mode mode-${mode}`} aria-live="polite">
					{mode === 'live' && (
						<>
							<span className="live-dot" aria-hidden="true" />
							<strong>{t.live}</strong>
							<span className="muted">{t.updated(seconds === null ? '—' : t.ago(seconds, 's'))}</span>
							<button type="button" className="ghost small" onClick={refresh}>
								{t.refresh}
							</button>
						</>
					)}
					{mode === 'offline' && (
						<>
							<span className="live-dot off" aria-hidden="true" />
							<strong>{t.offline}</strong>
						</>
					)}
					{mode === 'detecting' && <span className="muted">{t.detecting}</span>}
					{mode === 'static' && (
						<>
							<span className="snap-dot" aria-hidden="true" />
							<strong>{t.snapshot}</strong>
						</>
					)}
				</div>
			</section>

			{mode === 'static' && (
				<div className="banner" role="status">
					<strong>
						{t.snapshotBanner[0]}
						<code>{t.snapshotBanner[1].replace(/`/g, '')}</code>
						{t.snapshotBanner[2]}
					</strong>
					<span>{t.snapshotNote}</span>
				</div>
			)}
			{d.live && d.head && (
				<p className="repo-line muted">
					<span aria-hidden="true">⎇</span> {t.branch(d.head.branch ?? '?', d.head.head ?? '?', d.head.dirty)}
				</p>
			)}
			{d.error && (
				<p className="error-note">
					<Inline text={d.error} />
				</p>
			)}

			<nav className="tabs" role="tablist" aria-label={t.tabsLabel}>
				{/* Compact live indicator, shown in the sticky bar on narrow panes where the head scrolls away. */}
				<span className={`tabs-mode mode-${mode}`} aria-hidden="true">
					<span className={mode === 'live' ? 'live-dot' : mode === 'offline' ? 'live-dot off' : 'snap-dot'} />
					{mode === 'live' ? (seconds === null ? t.live : t.ago(seconds, 's')) : mode === 'static' ? t.snapshot : ''}
				</span>
				{TABS.map((k) => (
					<a
						key={k}
						href={`#${k}`}
						role="tab"
						aria-selected={tab === k}
						className={tab === k ? 'active' : ''}
						onClick={(e) => {
							e.preventDefault();
							go(k);
						}}
					>
						{t.tabs[k]}
						{badges[k] ? <span className="tab-badge">{badges[k]}</span> : null}
					</a>
				))}
			</nav>

			<div className="tab-body" role="tabpanel" aria-label={t.tabs[tab]}>
				{!d.ready ? (
					<div className="skel-group" aria-busy="true">
						<div className="skel-row">
							<div className="skel skel-card" />
							<div className="skel skel-card" />
							<div className="skel skel-card" />
						</div>
						<div className="skel skel-panel" />
					</div>
				) : (
					<>
						{tab === 'overview' && <Overview d={d} now={now} jump={go} />}
						{tab === 'benchmarks' && (
							<Benchmarks
								d={d}
								stageFilter={stageFilter}
								setStageFilter={setStageFilter}
								details={details}
								detailLoading={detailLoading}
								detailErrors={detailErrors}
								fetchDetail={fetchDetail}
								ensureMatrix={ensureMatrix}
								matrixLoading={matrixLoading}
							/>
						)}
						{tab === 'dispatch' && <Dispatch d={d} now={now} focus={focus} clearFocus={clearFocus} />}
						{tab === 'runs' && <Runs d={d} now={now} focus={focus} clearFocus={clearFocus} />}
						{tab === 'plan' && <Plan d={d} />}
					</>
				)}
			</div>
		</div>
	);
}
