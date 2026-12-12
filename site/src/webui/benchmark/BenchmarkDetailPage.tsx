// `/benchmarks/<id>/` client island (WebUI v6, task-first). The static hero (title, status pill, KPIs) is
// server-rendered by DetailHeader; this island owns four URL-addressable WAI-ARIA tabs:
//   题目 Tasks (default) · 模型表现 Results · 协议 Protocol · 工程记录 Engineering
// plus the shared TaskDrawer (`?task=<key>`). Works with the slim v3 detail feed (lazy `<id>.protocol.json` /
// `<id>.engineering.json`) and with the legacy v2 feed (same blocks read inline).
import { useCallback, useEffect, useMemo, useRef, useState, type KeyboardEvent } from 'react';
import { ui, type Lang } from '../../i18n/ui';
import { readQueryParam, writeQueryParams } from '../data';
import {
	useBenchmarkPage,
	useDetailPart,
	useSotaShowcase,
	type BenchmarkDetailFeed,
	type BenchmarkDetailFeedV2,
	type DetailEngineeringPart,
	type DetailProtocolPart,
	type PageBootstrap,
	type ShowcaseTask,
} from '../dataClient';
import { shortDate } from '../format';
import { TaskDrawer } from '../shared/TaskDrawer';
import { engineeringFromDetail, featuredFromDetail, featuredTotal, kpisFromDetail, protocolFromDetail, statusRank } from '../showcase';
import { CliBlock } from './CliBlock';
import { EntriesTable } from './EntriesTable';
import { FeaturedTasks } from './FeaturedTasks';
import { expandLifecycle, type CompactLifecycle } from './head';
import { LedgerPanel } from './LedgerPanel';
import { LifecycleRail } from './LifecycleRail';
import { ProtocolInspector } from './ProtocolInspector';
import { ResultsTab } from './ResultsTab';
import '../shared/v6.css';
import '../sotafail/sotafail.css';
import './detail.css';

type AnyDetail = BenchmarkDetailFeed & Partial<BenchmarkDetailFeedV2>;
type TabKey = 'tasks' | 'results' | 'protocol' | 'engineering';
const TAB_ORDER: TabKey[] = ['tasks', 'results', 'protocol', 'engineering'];
/** v5 section anchors → v6 tabs, so old deep links keep landing on the right content. */
const LEGACY_HASH: Record<string, TabKey> = {
	overview: 'tasks',
	explorer: 'tasks',
	taxonomy: 'results',
	screening: 'results',
	evolution: 'results',
	protocol: 'protocol',
	reproduce: 'protocol',
	ledger: 'engineering',
	entries: 'engineering',
	lifecycle: 'engineering',
};

function parseTab(raw: string | null): TabKey | null {
	return raw && (TAB_ORDER as string[]).includes(raw) ? (raw as TabKey) : null;
}

function PanelSkeleton({ label }: { label: string }) {
	return (
		<div className="bd-suspense-skel" role="status" aria-busy="true" aria-label={label}>
			<span className="db-skel-bar w-45" />
			<span className="db-skel-bar w-80" />
			<span className="db-skel-bar w-60" />
		</div>
	);
}

export function BenchmarkDetailPage({
	boot,
	id,
	lifecycle,
	sotaPublished: initialSotaPublished,
	isOnboarded: initialIsOnboarded = false,
	funnel = null,
}: {
	boot: PageBootstrap;
	id: string;
	lifecycle: CompactLifecycle;
	sotaPublished: boolean;
	isOnboarded?: boolean;
	funnel?: { screened: number; fails: number; confirmed: number; excluded: number } | null;
}) {
	const lang: Lang = boot.lang;
	const t = ui[lang];
	const v = t.v6;
	const [tab, setTab] = useState<TabKey>('tasks');
	const [openKey, setOpenKey] = useState<string | null>(null);
	const [ready, setReady] = useState(false);
	const tablistRef = useRef<HTMLDivElement>(null);

	const { data: detail, mode, error } = useBenchmarkPage(boot, id);
	const d = detail as AnyDetail | null;
	const isV3 = d?.schema === 'dynbench-benchmark-detail/v3';
	const onboarded = d ? d.stage === 'onboarded' : initialIsOnboarded;
	const loading = !d && !error;

	// Initial tab / drawer state from the URL (?tab=, ?task=, legacy #anchors).
	useEffect(() => {
		const hash = typeof window !== 'undefined' ? window.location.hash.replace(/^#/, '') : '';
		const fromHash = LEGACY_HASH[hash] ?? null;
		setTab(parseTab(readQueryParam('tab')) ?? fromHash ?? 'tasks');
		setOpenKey(readQueryParam('task'));
		if (fromHash) writeQueryParams({}, '');
		setReady(true);
		const onHash = () => {
			const next = LEGACY_HASH[window.location.hash.replace(/^#/, '')];
			if (!next) return;
			setTab(next);
			writeQueryParams({}, '');
		};
		window.addEventListener('hashchange', onHash);
		return () => window.removeEventListener('hashchange', onHash);
	}, []);

	useEffect(() => {
		if (!ready) return;
		writeQueryParams({ tab: tab === 'tasks' ? null : tab, task: openKey, bucket: null });
	}, [ready, tab, openKey]);

	const featured = useMemo(() => featuredFromDetail(d), [d]);
	const total = useMemo(() => featuredTotal(d, featured.length), [d, featured.length]);
	// v3 ships ≤ 6 featured rows inline; when the family has more, pull its full slice from the shared showcase feed.
	const needFull = ready && total > featured.length;
	const { data: showcase } = useSotaShowcase(boot, needFull);
	const tasks = useMemo(() => {
		const full = (showcase?.tasks ?? []).filter((x) => x.family_id === id);
		if (full.length <= featured.length) return featured;
		const name = d?.name_i18n?.[lang] || d?.name || id;
		return full.map((x) => ({ ...x, benchmark_name: x.benchmark_name || name })).sort((a, b) => statusRank(a.status) - statusRank(b.status) || a.task_id.localeCompare(b.task_id, undefined, { numeric: true }));
	}, [showcase, featured, id, d, lang]);
	const inlineProto = useMemo(() => protocolFromDetail(d), [d]);
	const inlineEng = useMemo(() => engineeringFromDetail(d), [d]);
	const proto = useDetailPart<DetailProtocolPart>(boot, id, 'protocol', ready && isV3 && tab === 'protocol', inlineProto);
	const eng = useDetailPart<DetailEngineeringPart>(
		boot,
		id,
		'engineering',
		ready && isV3 && (tab === 'engineering' || tab === 'results'),
		inlineEng,
	);

	const tabs = useMemo<TabKey[]>(() => {
		if (!onboarded) return ['tasks', 'engineering'];
		const hasProtocol = isV3 ? d?.has_protocol !== false : Boolean(inlineProto?.protocol.length) || !d;
		return TAB_ORDER.filter((k) => k !== 'protocol' || hasProtocol);
	}, [onboarded, isV3, d, inlineProto]);
	const activeTab: TabKey = tabs.includes(tab) ? tab : 'tasks';

	const selectTab = useCallback((next: TabKey, focus = false) => {
		setTab(next);
		if (focus) window.requestAnimationFrame(() => document.getElementById(`v6-tab-${next}`)?.focus());
	}, []);

	// KPI links in the static hero (`?tab=…`) switch tabs in place instead of reloading the page.
	useEffect(() => {
		const onClick = (e: MouseEvent) => {
			if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey) return;
			const a = (e.target as HTMLElement | null)?.closest?.('a[href^="?tab="]') as HTMLAnchorElement | null;
			if (!a) return;
			const next = parseTab(new URLSearchParams(a.getAttribute('href') ?? '').get('tab'));
			if (!next) return;
			e.preventDefault();
			selectTab(next);
			tablistRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' });
		};
		document.addEventListener('click', onClick);
		return () => document.removeEventListener('click', onClick);
	}, [selectTab]);

	const onTabKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
		const idx = tabs.indexOf(activeTab);
		let next = -1;
		if (e.key === 'ArrowRight') next = (idx + 1) % tabs.length;
		else if (e.key === 'ArrowLeft') next = (idx - 1 + tabs.length) % tabs.length;
		else if (e.key === 'Home') next = 0;
		else if (e.key === 'End') next = tabs.length - 1;
		if (next < 0) return;
		e.preventDefault();
		selectTab(tabs[next], true);
	};

	const hrefFor = useCallback(
		(key: string) => {
			if (typeof window === 'undefined') return `?task=${encodeURIComponent(key)}`;
			const params = new URLSearchParams(window.location.search);
			params.set('task', key);
			return `${window.location.pathname}?${params.toString()}`;
		},
		// eslint-disable-next-line react-hooks/exhaustive-deps
		[tab, openKey],
	);
	const sotaCount = useMemo(() => {
		const listed = tasks.filter((x) => x.status === 'active' || x.status === 'graduated' || x.status === 'candidate_verified').length;
		const ft = d?.featured_total;
		const declared = ft && typeof ft === 'object' ? (ft.active ?? 0) + (ft.graduated ?? 0) + (ft.candidate ?? 0) : 0;
		return Math.max(listed, declared);
	}, [tasks, d]);
	const openTask = useMemo(() => (openKey ? tasks.find((x) => x.key === openKey || x.task_id === openKey) ?? null : null), [tasks, openKey]);
	const shareUrl =
		typeof window !== 'undefined' && openTask ? `${window.location.origin}${window.location.pathname}?task=${encodeURIComponent(openTask.key)}` : '';

	const engData = eng.data;
	const lifecycleCells = useMemo(() => engData?.lifecycle?.stages ?? expandLifecycle(lifecycle), [engData, lifecycle]);
	const sotaPublished = engData?.evolution ? Boolean(engData.evolution.published) : initialSotaPublished;
	const entries = engData?.entries ?? d?.entries ?? [];
	const provenance = engData?.provenance ?? d?.provenance ?? null;
	const selectTarget = d?.entry_ids?.[0] || entries[0]?.id || id;
	const accelHref = `${boot.repo.replace(/\/$/, '')}/blob/main/configs/benchmarks/acceleration.json`;

	return (
		<article className="bd-page v6-detail">
			{error && !d && (
				<p className="error-note" role="alert">
					{t.bench.loadError}: {error}
				</p>
			)}

			<div className="v6-tabs" role="tablist" aria-label={v.tabsLabel} onKeyDown={onTabKeyDown} ref={tablistRef}>
				{tabs.map((k) => {
					const selected = k === activeTab;
					const count = k === 'tasks' && sotaCount > 0 ? sotaCount : null;
					return (
						<button
							key={k}
							id={`v6-tab-${k}`}
							type="button"
							role="tab"
							aria-selected={selected}
							aria-controls={`v6-panel-${k}`}
							tabIndex={selected ? 0 : -1}
							className={`v6-tab${selected ? ' is-active' : ''}`}
							onClick={() => selectTab(k)}
						>
							{v.tabs[k]}
							{count != null && <span className="v6-tab-n">{count}</span>}
						</button>
					);
				})}
			</div>

			<div id={`v6-panel-${activeTab}`} role="tabpanel" aria-labelledby={`v6-tab-${activeTab}`} tabIndex={0} className="v6-panel">
				{loading ? (
					<PanelSkeleton label={t.bench.loading} />
				) : activeTab === 'tasks' ? (
					<FeaturedTasks
						id={id}
						lang={lang}
						mode={mode}
						tasks={tasks}
						total={total}
						isOnboarded={onboarded}
						emptyReason={d?.empty_reason ?? null}
						funnel={funnel}
						selectTarget={selectTarget}
						consoleCmd={d?.console_cmd ?? null}
						pending={kpisFromDetail(d)?.sota.candidate ?? 0}
						hrefFor={hrefFor}
						onOpen={(task: ShowcaseTask) => setOpenKey(task.key)}
						openKey={openKey}
					/>
				) : activeTab === 'results' ? (
					<ResultsTab
						screening={engData?.screening ?? d?.screening ?? null}
						taxonomy={d?.outcome_taxonomy ?? null}
						km={engData?.evolution?.km ?? d?.evolution?.km ?? null}
						funnel={funnel}
						lang={lang}
						loading={eng.loading}
						error={eng.error}
					/>
				) : activeTab === 'protocol' ? (
					proto.data ? (
						<div className="v6-stack-col">
							<CliBlock cli={proto.data.cli ?? null} lang={lang} loading={false} />
							<ProtocolInspector
								protocols={proto.data.protocol ?? []}
								selection={proto.data.selection ?? d?.identity?.selection ?? null}
								repo={boot.repo}
								lang={lang}
								loading={false}
							/>
						</div>
					) : proto.error ? (
						<p className="v6-empty-line">{v.protocolError}</p>
					) : (
						<PanelSkeleton label={v.protocolLoading} />
					)
				) : (
					<div className="v6-stack-col">
						{eng.loading && !engData ? (
							<PanelSkeleton label={v.engineeringLoading} />
						) : (
							<>
								{eng.error && !engData && <p className="v6-empty-line">{v.engineeringError}</p>}
								{(engData || onboarded) && (
									<LedgerPanel
										errata={engData?.errata ?? []}
										acceleration={engData?.acceleration ?? []}
										globalAcceleration={[]}
										lang={lang}
										loading={false}
									/>
								)}
								{onboarded && (
									<p className="v6-fine-link">
										<a href={accelHref} target="_blank" rel="noreferrer">
											{v.globalLink} ↗
										</a>
									</p>
								)}
								{onboarded && <LifecycleRail cells={lifecycleCells} lang={lang} sotaPublished={sotaPublished} live={mode === 'live'} enhanced />}
								{entries.length > 1 ? (
									<EntriesTable entries={entries} accel={engData?.acceleration ?? []} sotaRows={[]} sotaPublished={sotaPublished} lang={lang} loading={false} />
								) : entries.length === 1 ? (
									<p className="v6-empty-line">
										{v.entriesOne(entries[0].id, (t.status.records as Record<string, string>)[entries[0].state] || entries[0].state)}
									</p>
								) : null}
							</>
						)}
					</div>
				)}
			</div>

			{provenance && (
				<p className="v6-provenance">
					{v.provenance(shortDate(provenance.generated_at), provenance.repo_head ?? '—')}
				</p>
			)}

			<TaskDrawer
				task={openTask}
				lang={lang}
				mode={mode}
				panel={showcase?.panel ?? null}
				onClose={() => setOpenKey(null)}
				shareUrl={shareUrl}
				showBenchmarkLink={false}
			/>
		</article>
	);
}

export default BenchmarkDetailPage;
