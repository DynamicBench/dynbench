// `/benchmarks/<id>/` client island. The server renders the lifecycle rail from a compact build-time prop
// (the static header sits outside this island); after hydration the detail feed (static `benchmarks/<id>.json`
// or live `/api/benchmarks/<id>` with 5 s polling) refreshes the rail and fills recipe, CLI and entries.
// Section bodies render only after mount (SectionNav re-aligns deep links) so each page stays <= 16 KB.
import { lazy, Suspense, useEffect, useMemo, useState } from 'react';
import { ui, type Lang } from '../../i18n/ui';
import { isDetailV2, useBenchmarkPage, type PageBootstrap } from '../dataClient';
import { CliBlock, type CliCommands } from './CliBlock';
import { EntriesTable } from './EntriesTable';
import { expandLifecycle, type CompactLifecycle } from './head';
import { LifecycleRail } from './LifecycleRail';
import { ProvenanceFooter } from './ProvenanceFooter';
import { RecipeSection } from './RecipeSection';
import { SectionNav } from './SectionNav';
import './detail.css';

const ScreeningPanel = lazy(() => import('./ScreeningPanel').then((m) => ({ default: m.ScreeningPanel })));
const EvolutionPanel = lazy(() => import('./EvolutionPanel').then((m) => ({ default: m.EvolutionPanel })));
const LedgerPanel = lazy(() => import('./LedgerPanel').then((m) => ({ default: m.LedgerPanel })));
const ProtocolInspector = lazy(() => import('./ProtocolInspector').then((m) => ({ default: m.ProtocolInspector })));

export function BenchmarkDetailPage({
	boot,
	id,
	lifecycle,
	sotaPublished: initialSotaPublished,
}: {
	boot: PageBootstrap;
	id: string;
	lifecycle: CompactLifecycle;
	sotaPublished: boolean;
}) {
	const lang: Lang = boot.lang;
	const b = ui[lang].bench;
	const [mounted, setMounted] = useState(false);
	useEffect(() => setMounted(true), []);
	const { data: detail, mode, error } = useBenchmarkPage(boot, id);
	const v2 = isDetailV2(detail) ? detail : null;

	const cells = useMemo(() => v2?.lifecycle?.stages ?? expandLifecycle(lifecycle), [v2, lifecycle]);
	const sotaPublished = v2?.evolution ? Boolean(v2.evolution.published) : initialSotaPublished;
	const loading = !detail && !error;
	const slots = detail?.recipe ? detail.recipe[lang] || detail.recipe.zh : null;
	const cli: CliCommands | null = v2?.cli ?? (detail?.run_cmd ? { run: detail.run_cmd } : null);
	const upstream = v2?.identity?.upstream ?? null;

	return (
		<article className="bd-page">
			{mounted && <SectionNav lang={lang} ready={mounted} />}
			<LifecycleRail cells={cells} lang={lang} sotaPublished={sotaPublished} live={mode === 'live'} enhanced={mounted} />
			{error && !detail && (
				<p className="error-note">
					{b.loadError}: {error}
				</p>
			)}
			{mounted && (
				<>
					<RecipeSection slots={slots} lang={lang} loading={loading} />
					<CliBlock cli={cli} lang={lang} loading={loading} />
					<Suspense fallback={<p className="empty">{b.loading}</p>}>
						<ScreeningPanel screening={v2?.screening ?? null} sotaPublished={sotaPublished} lang={lang} loading={loading} />
						<EvolutionPanel
							boot={boot}
							id={id}
							evolution={v2?.evolution ?? null}
							sotaPublished={sotaPublished}
							lang={lang}
							loading={loading}
						/>
						<LedgerPanel
							errata={v2?.ledger?.errata ?? []}
							acceleration={v2?.ledger?.acceleration ?? []}
							globalAcceleration={v2?.ledger?.global_acceleration ?? []}
							lang={lang}
							loading={loading}
						/>
						<ProtocolInspector
							protocols={v2?.protocol ?? []}
							selection={v2?.identity?.selection ?? null}
							repo={boot.repo}
							lang={lang}
							loading={loading}
						/>
					</Suspense>
					<EntriesTable
						entries={detail ? detail.entries : null}
						accel={v2?.ledger?.acceleration ?? []}
						sotaRows={v2?.evolution?.tasks_inline ?? []}
						sotaPublished={sotaPublished}
						lang={lang}
						loading={loading}
					/>
					<ProvenanceFooter
						lang={lang}
						repo={boot.repo}
						generatedAt={v2?.provenance?.generated_at ?? null}
						repoHead={v2?.provenance?.repo_head ?? null}
						feedsVersion={v2?.provenance?.feeds_version ?? null}
						upstreamUrl={upstream?.url ?? detail?.upstream ?? null}
						upstreamRev={upstream?.revision_short ?? null}
					/>
				</>
			)}
		</article>
	);
}

export default BenchmarkDetailPage;
