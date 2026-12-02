// Console data hook: dynamically loads split JSON feeds on static GitHub Pages (`data/*.json`),
// or polls live `/api/*` endpoints (with ETag / If-None-Match 304) every 5s under `dynbench console`.
// Benchmark details and the pass matrix are loaded lazily on demand.

import { useCallback, useEffect, useRef, useState } from 'react';
import {
	POLL_MS,
	detectDataSource,
	fetchLiveJson,
	fetchStaticJson,
	loadMatrixFeed,
	resolveDataBase,
	staticFeedUrl,
	useBenchmarkDetails,
	type BenchmarksIndexFeed,
	type DataMode,
	type OverviewFeed,
	type PageBootstrap,
	type PlanFeed,
	type SiteManifest,
} from '../dataClient';
import { emptyConsoleData, type Bench, type ConsoleData } from './model';

export { POLL_MS };
export type Mode = DataMode;
export const api = fetchLiveJson;

type LiveOverviewApi = {
	generated_at: string;
	repo: ConsoleData['head'];
	funnel: ConsoleData['funnel'];
	activity: ConsoleData['activity'];
	error: string | null;
};

function normalizeItems(items: BenchmarksIndexFeed['items']): Bench[] {
	return items.map((item) => ({ ...item, workers: item.workers ?? [] }));
}

export function useConsole(boot: PageBootstrap) {
	const [data, setData] = useState<ConsoleData>(() => emptyConsoleData(boot.lang, boot.repo));
	const [mode, setMode] = useState<Mode>('detecting');
	const [manifest, setManifest] = useState<SiteManifest | null>(null);
	const [dataBase, setDataBase] = useState<string>(() => resolveDataBase(boot.baseUrl));
	const [updated, setUpdated] = useState<Date | null>(null);
	const [matrixLoading, setMatrixLoading] = useState(false);

	const liveRef = useRef(false);
	const matrixWantedRef = useRef(false);
	const matrixLoadingRef = useRef(false);
	const matrixAttemptedRef = useRef(false);

	const { details, loading: detailLoading, errors: detailErrors, fetchDetail } = useBenchmarkDetails(mode, manifest, dataBase);

	const loadMatrix = useCallback(
		async (forceMode?: Mode, mf?: SiteManifest | null, db?: string) => {
			matrixWantedRef.current = true;
			const activeMode = forceMode ?? mode;
			if (activeMode === 'detecting' || matrixLoadingRef.current) return;
			matrixLoadingRef.current = true;
			matrixAttemptedRef.current = true;
			setMatrixLoading(true);
			try {
				const mat = await loadMatrixFeed(activeMode, mf ?? manifest, db ?? dataBase);
				setData((prev) => ({
					...prev,
					coverageCells: mat.coverage?.cells ?? [],
					runCells: mat.runs?.cells ?? [],
					matrixLoaded: true,
				}));
			} catch {
				// Keep existing matrix state on transient error without tight retry loop.
			} finally {
				matrixLoadingRef.current = false;
				setMatrixLoading(false);
			}
		},
		[mode, manifest, dataBase],
	);

	const fetchLive = useCallback(async () => {
		const lang = boot.lang;
		const [overview, index, dispatch, runs, plan] = await Promise.all([
			fetchLiveJson<LiveOverviewApi>('/api/overview'),
			fetchLiveJson<BenchmarksIndexFeed>(`/api/benchmarks/index?lang=${lang}`),
			fetchLiveJson<{ waves: ConsoleData['waves']; rounds: ConsoleData['rounds'] }>('/api/dispatch'),
			fetchLiveJson<{ runs: ConsoleData['runs'] }>('/api/runs'),
			fetchLiveJson<PlanFeed>('/api/plan'),
		]);
		const matrixPromise = matrixWantedRef.current ? fetchLiveJson<{ coverage: { cells: ConsoleData['coverageCells'] }; runs: { cells: ConsoleData['runCells'] } }>('/api/matrix') : null;
		const mat = matrixPromise ? await matrixPromise.catch(() => null) : null;
		liveRef.current = true;
		setData((prev) => ({
			...prev,
			lang,
			repo: boot.repo,
			live: true,
			ready: true,
			generatedAt: overview.generated_at,
			head: overview.repo,
			stages: index.stages ?? prev.stages,
			access: index.access ?? prev.access,
			newKinds: index.new_kinds ?? prev.newKinds,
			counts: index.counts ?? prev.counts,
			benchmarks: normalizeItems(index.items ?? []),
			funnel: index.funnel?.length ? index.funnel : overview.funnel ?? prev.funnel,
			coverageCells: mat ? mat.coverage?.cells ?? [] : prev.coverageCells,
			runCells: mat ? mat.runs?.cells ?? [] : prev.runCells,
			matrixLoaded: mat ? true : prev.matrixLoaded,
			waves: dispatch.waves ?? [],
			rounds: dispatch.rounds ?? [],
			runs: runs.runs ?? [],
			plan: { stages: plan.stages ?? [], checklist: plan.checklist ?? { sections: [], done: 0, todo: 0 } },
			activity: overview.activity ?? [],
			error: index.error ?? overview.error ?? null,
		}));
		setMode('live');
		setUpdated(new Date());
	}, [boot.lang, boot.repo]);

	const fetchStatic = useCallback(
		async (mf: SiteManifest | null, db: string) => {
			const lang = boot.lang;
			const [overview, index, plan] = await Promise.all([
				fetchStaticJson<OverviewFeed>(staticFeedUrl(`overview.${lang}`, `overview.${lang}.json`, mf, db)),
				fetchStaticJson<BenchmarksIndexFeed>(staticFeedUrl(`benchmarks-index.${lang}`, `benchmarks-index.${lang}.json`, mf, db)),
				fetchStaticJson<PlanFeed>(staticFeedUrl('plan', 'plan.json', mf, db)),
			]);
			const mat = matrixWantedRef.current
				? await loadMatrixFeed('static', mf, db).catch(() => null)
				: null;
			setData((prev) => ({
				...prev,
				lang,
				repo: overview.repo || boot.repo,
				live: false,
				ready: true,
				generatedAt: index.generated_at ?? overview.generated_at ?? null,
				head: null,
				stages: index.stages ?? {},
				access: index.access ?? {},
				newKinds: index.new_kinds ?? {},
				counts: index.counts,
				benchmarks: normalizeItems(index.items ?? []),
				funnel: index.funnel ?? [],
				coverageCells: mat ? mat.coverage?.cells ?? [] : prev.coverageCells,
				runCells: [],
				matrixLoaded: mat ? true : prev.matrixLoaded,
				waves: [],
				rounds: [],
				runs: [],
				plan: { stages: plan.stages ?? [], checklist: plan.checklist ?? { sections: [], done: 0, todo: 0 } },
				activity: overview.activity ?? [],
				error: null,
			}));
			setMode('static');
			setUpdated(new Date());
		},
		[boot.lang, boot.repo],
	);

	const refresh = useCallback(async () => {
		try {
			const detected = await detectDataSource(boot.baseUrl);
			setManifest(detected.manifest);
			setDataBase(detected.dataBase);
			if (detected.mode === 'live') {
				await fetchLive();
			} else {
				await fetchStatic(detected.manifest, detected.dataBase);
			}
		} catch (err) {
			if (liveRef.current) {
				setMode('offline');
			} else {
				setMode('static');
				setData((prev) => ({ ...prev, ready: true, error: err instanceof Error ? err.message : String(err) }));
			}
		}
	}, [boot.baseUrl, fetchLive, fetchStatic]);

	useEffect(() => {
		let stopped = false;
		let timer: ReturnType<typeof setTimeout> | undefined;
		const run = async () => {
			try {
				const detected = await detectDataSource(boot.baseUrl);
				if (stopped) return;
				setManifest(detected.manifest);
				setDataBase(detected.dataBase);
				if (detected.mode === 'live') {
					await fetchLive();
					if (!stopped) {
						const tick = async () => {
							try {
								await fetchLive();
							} catch {
								if (!stopped) setMode('offline');
							}
							if (!stopped) timer = setTimeout(tick, document.hidden ? POLL_MS * 3 : POLL_MS);
						};
						timer = setTimeout(tick, POLL_MS);
					}
				} else {
					await fetchStatic(detected.manifest, detected.dataBase);
				}
			} catch (err) {
				if (!stopped) {
					setMode(liveRef.current ? 'offline' : 'static');
					setData((prev) => ({ ...prev, ready: true, error: err instanceof Error ? err.message : String(err) }));
				}
			}
		};
		run();
		return () => {
			stopped = true;
			if (timer) clearTimeout(timer);
		};
	}, [boot.baseUrl, fetchLive, fetchStatic]);

	const ensureMatrix = useCallback(() => {
		if (!data.matrixLoaded && !matrixLoadingRef.current && !matrixAttemptedRef.current) {
			loadMatrix();
		} else {
			matrixWantedRef.current = true;
		}
	}, [data.matrixLoaded, loadMatrix]);

	return {
		data,
		mode,
		updated,
		refresh,
		details,
		detailLoading,
		detailErrors,
		fetchDetail,
		ensureMatrix,
		matrixLoading,
	};
}

/** Re-renders every `ms` so relative times ("3 min ago", elapsed) stay current between polls. */
export function useNow(ms = 1000) {
	const [now, setNow] = useState(() => Date.now());
	useEffect(() => {
		const id = setInterval(() => setNow(Date.now()), ms);
		return () => clearInterval(id);
	}, [ms]);
	return now;
}
