import { ui } from '../i18n/ui';
import { BenchComposition } from './BenchComposition';
import { useOverviewData, type PageBootstrap } from './dataClient';
import { Hero } from './Hero';
import { QuickstartSection } from './QuickstartSection';
import { Shell } from './Shell';
import { Tracks } from './Tracks';

function HomeSkeleton({ boot, error, retry }: { boot: PageBootstrap; error: string | null; retry: () => void }) {
	const t = ui[boot.lang];
	return (
		<section className="db-hero-stage" aria-labelledby="hero-title">
			<h1 id="hero-title" className="hero-display">
				DynBench
			</h1>
			<p className="hero-sub">{t.description}</p>
			{error ? (
				<p className="error-note" style={{ marginTop: '1rem' }}>
					{t.status.loadError}: {error}{' '}
					<button type="button" className="db-btn db-btn-plain" onClick={retry}>
						{t.status.retry}
					</button>
				</p>
			) : (
				<div className="skel-group" aria-busy="true" aria-label={t.status.loading} style={{ marginTop: '2rem' }}>
					<div className="skel-row">
						<div className="skel skel-card" />
						<div className="skel skel-card" />
						<div className="skel skel-card" />
					</div>
				</div>
			)}
		</section>
	);
}

// Homepage: Mission-first SOTA-Fail narrative -> Animated Archetype Signature Rail -> Multi-Tier Landscape -> Public Tracks -> Quickstart Usage.
export function App({ boot }: { boot: PageBootstrap }) {
	const { data: summary, mode, error, refresh } = useOverviewData(boot);
	return (
		<Shell page="home" repo={summary?.repo || boot.repo} lang={boot.lang} wide>
			{summary ? (
				<>
					<Hero summary={summary} mode={mode} />
					<BenchComposition summary={summary} />
					<Tracks summary={summary} />
					<QuickstartSection lang={boot.lang} />
				</>
			) : (
				<HomeSkeleton boot={boot} error={error} retry={refresh} />
			)}
		</Shell>
	);
}

export default App;
