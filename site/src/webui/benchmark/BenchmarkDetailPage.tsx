// `/benchmarks/<id>/` client island. The server renders the lifecycle rail from a compact build-time prop
// (the static header sits outside this island); after hydration the detail feed (static `benchmarks/<id>.json`
// or live `/api/benchmarks/<id>` with 5 s polling) refreshes the rail and fills the 4-bucket outcome taxonomy,
// unified QA & Answer Explorer, errata/optimization ledger, and reproduction commands.
// Section bodies render only after mount (SectionNav re-aligns deep links) so each page stays <= 16 KB.
import { lazy, Suspense, useCallback, useEffect, useMemo, useState } from 'react';
import { ui, type Lang } from '../../i18n/ui';
import { isDetailV2, useBenchmarkPage, type OutcomeBucketKey, type PageBootstrap } from '../dataClient';
import { OutcomeTaxonomyBand } from '../shared/OutcomeTaxonomyBand';
import { CliBlock, type CliCommands } from './CliBlock';
import { EntriesTable } from './EntriesTable';
import { expandLifecycle, type CompactLifecycle } from './head';
import { LifecycleRail } from './LifecycleRail';
import { ProvenanceFooter } from './ProvenanceFooter';
import { RecipeSection } from './RecipeSection';
import { DETAIL_SECTIONS, SectionNav, type DetailSection } from './SectionNav';
import './detail.css';

const TaskExplorer = lazy(() => import('./TaskExplorer').then((m) => ({ default: m.TaskExplorer })));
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
	const [selectedBucket, setSelectedBucket] = useState<OutcomeBucketKey | null>(null);
	useEffect(() => setMounted(true), []);
	const { data: detail, mode, error } = useBenchmarkPage(boot, id);
	const v2 = isDetailV2(detail) ? detail : null;

	const cells = useMemo(() => v2?.lifecycle?.stages ?? expandLifecycle(lifecycle), [v2, lifecycle]);
	const sotaPublished = v2?.evolution ? Boolean(v2.evolution.published) : initialSotaPublished;
	const loading = !detail && !error;
	const isOnboarded = !detail || detail.stage === 'onboarded';
	const slots = detail?.recipe ? detail.recipe[lang] || detail.recipe.zh : null;
	const cli: CliCommands | null = v2?.cli ?? (detail?.run_cmd ? { run: detail.run_cmd } : null);
	const upstream = v2?.identity?.upstream ?? null;
	const hasEntries = Boolean(detail && detail.entries.length > 0);
	const hasLedgerRecords = Boolean(
		v2?.ledger && (v2.ledger.errata.length > 0 || v2.ledger.acceleration.length > 0),
	);

	const visibleSections = useMemo<readonly DetailSection[]>(() => {
		if (isOnboarded) return DETAIL_SECTIONS;
		const list: DetailSection[] = ['lifecycle'];
		if (v2?.outcome_taxonomy) list.push('taxonomy');
		if (hasLedgerRecords) list.push('ledger');
		if (hasEntries) list.push('entries');
		return list;
	}, [isOnboarded, v2?.outcome_taxonomy, hasLedgerRecords, hasEntries]);

	const handleSelectBucket = useCallback(
		(bucket: OutcomeBucketKey | null) => {
			setSelectedBucket(bucket);
			if (bucket && isOnboarded && typeof document !== 'undefined') {
				document.getElementById('explorer')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
			}
		},
		[isOnboarded],
	);

	return (
		<article className="bd-page">
			{mounted && <SectionNav lang={lang} ready={mounted} sections={visibleSections} />}
			<LifecycleRail cells={cells} lang={lang} sotaPublished={sotaPublished} live={mode === 'live'} enhanced={mounted} />
			{error && !detail && (
				<p className="error-note">
					{b.loadError}: {error}
				</p>
			)}
			{mounted && (
				<>
					{/* Compact single-line active capability layers strip (zero 6-layer tutorial clutter) */}
					<RecipeSection slots={slots} lang={lang} loading={loading} />

					{/* Prominent 4-Bucket Problem/Solution Outcome Taxonomy Breakdown */}
					<OutcomeTaxonomyBand
						variant="detail"
						taxonomy={v2?.outcome_taxonomy}
						lang={lang}
						selected={selectedBucket}
						onSelect={isOnboarded ? handleSelectBucket : undefined}
						sectionId="taxonomy"
					/>

					{/* Unified Platform Interactive QA & Detailed Answer Explorer (onboarded benchmarks) */}
					{isOnboarded && (
						<Suspense fallback={<p className="empty">{b.loading}</p>}>
							<TaskExplorer
								boot={boot}
								id={id}
								mode={mode}
								qaShowcase={v2?.qa_showcase ?? null}
								protocols={v2?.protocol ?? []}
								evolution={v2?.evolution ?? null}
								entryIds={v2?.entry_ids ?? []}
								selectedTaxonomyBucket={selectedBucket}
								lang={lang}
								loading={loading}
							/>
						</Suspense>
					)}

					{/* Errata & Optimization Ledger (always for onboarded; only if non-empty for tracked) */}
					{(isOnboarded || hasLedgerRecords) && (
						<Suspense fallback={<p className="empty">{b.loading}</p>}>
							<LedgerPanel
								errata={v2?.ledger?.errata ?? []}
								acceleration={v2?.ledger?.acceleration ?? []}
								globalAcceleration={v2?.ledger?.global_acceleration ?? []}
								lang={lang}
								loading={loading}
							/>
						</Suspense>
					)}

					{/* Screening, Evolution, CLI, Protocol (onboarded benchmarks only — zero empty boilerplate on tracked) */}
					{isOnboarded && (
						<>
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
							</Suspense>
							<CliBlock cli={cli} lang={lang} loading={loading} />
							<Suspense fallback={<p className="empty">{b.loading}</p>}>
								<ProtocolInspector
									protocols={v2?.protocol ?? []}
									selection={v2?.identity?.selection ?? null}
									repo={boot.repo}
									lang={lang}
									loading={loading}
								/>
							</Suspense>
						</>
					)}

					{(isOnboarded || hasEntries) && (
						<EntriesTable
							entries={detail ? detail.entries : null}
							accel={v2?.ledger?.acceleration ?? []}
							sotaRows={v2?.evolution?.tasks_inline ?? []}
							sotaPublished={sotaPublished}
							lang={lang}
							loading={loading}
						/>
					)}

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
