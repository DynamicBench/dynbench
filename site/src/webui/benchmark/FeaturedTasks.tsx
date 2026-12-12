// `题目 Tasks` tab (default) of `/benchmarks/<id>/`: real SOTA-Fail task cards first, disputed rows collapsed,
// an honest one-line empty state otherwise, and a local-console browse card (the full live browser in console mode).
import { ui, type Lang } from '../../i18n/ui';
import { link } from '../data';
import type { DataMode, LocalizedText, ShowcaseTask } from '../dataClient';
import { CommandLine } from '../shared/CopyButton';
import { LiveTaskBrowser } from '../shared/LiveTaskInspector';
import { localText } from '../showcase';
import { SotaTaskCard } from '../sotafail/SotaTaskCard';

const PRIMARY = new Set(['active', 'candidate_verified', 'graduated']);
const SHOW_MAX = 24;

export function FeaturedTasks({
	id,
	lang,
	mode,
	tasks,
	total,
	isOnboarded,
	emptyReason,
	funnel,
	selectTarget,
	consoleCmd = null,
	pending = 0,
	hrefFor,
	onOpen,
	openKey,
}: {
	id: string;
	lang: Lang;
	mode: DataMode;
	tasks: ShowcaseTask[];
	total: number | null;
	isOnboarded: boolean;
	emptyReason: LocalizedText | null;
	funnel: { screened: number; fails: number; confirmed: number; excluded: number } | null;
	selectTarget: string;
	consoleCmd?: string | null;
	pending?: number;
	hrefFor: (key: string) => string;
	onOpen: (task: ShowcaseTask) => void;
	openKey: string | null;
}) {
	const v = ui[lang].v6.featured;
	const st = ui[lang].start;
	const primary = tasks.filter((t) => PRIMARY.has(t.status));
	const disputed = tasks.filter((t) => t.status === 'disputed');
	const shown = primary.slice(0, SHOW_MAX);
	const more = Math.max(0, primary.length - shown.length, (total ?? tasks.length) - tasks.length);
	const libraryHref = `${link('sota-fail/', lang)}?bench=${encodeURIComponent(id)}`;
	const live = mode === 'live' || mode === 'offline';

	if (!isOnboarded) {
		return <p className="v6-empty-line">{v.notOnboarded}</p>;
	}

	const explicitReason = localText(emptyReason, lang);
	const reason = explicitReason || (pending > 0 ? v.pendingReason(pending) : funnel ? v.emptyReason(funnel.fails, funnel.excluded) : '');
	// Any explicit v3 `empty_reason` is already a full standalone sentence; never prepend a duplicate prefix.
	const reasonIsFull = Boolean(explicitReason) || /暂无.{0,6}SOTA-Fail|^No\b.{0,16}SOTA-Fail/i.test(reason);

	return (
		<div className="v6-tasks">
			{shown.length > 0 ? (
				<section className="v6-block" aria-labelledby="v6-featured-title">
					<div className="v6-block-head">
						<div>
							<h2 id="v6-featured-title" className="v6-block-title">
								{v.title} <span className="v6-count">{primary.length}</span>
							</h2>
							<p className="v6-block-sub">{v.sub}</p>
						</div>
						<a className="v6-link" href={libraryHref}>
							{v.viewAll} →
						</a>
					</div>
					<div className="sf-grid">
						{shown.map((t) => (
							<SotaTaskCard key={t.key} task={t} lang={lang} href={hrefFor(t.key)} onOpen={onOpen} showBenchmark={false} selected={t.key === openKey} />
						))}
					</div>
					{more > 0 && (
						<p className="v6-more">
							<a href={libraryHref}>{v.more(more)} →</a>
						</p>
					)}
				</section>
			) : (
				<p className="v6-empty-line">
					{reasonIsFull ? (
						<strong>{reason}</strong>
					) : (
						<>
							<strong>{v.empty}</strong>
							{reason && <span> · {reason}</span>}
						</>
					)}
					<a className="v6-link" href={link('sota-fail/', lang)}>
						{v.emptyLink} →
					</a>
				</p>
			)}

			{disputed.length > 0 && (
				<details className="v6-disputed">
					<summary>
						<span className="v6-disputed-title">{v.disputedTitle(disputed.length)}</span>
						<span className="v6-block-sub">{v.disputedSub}</span>
					</summary>
					<div className="sf-grid">
						{disputed.map((t) => (
							<SotaTaskCard key={t.key} task={t} lang={lang} href={hrefFor(t.key)} onOpen={onOpen} showBenchmark={false} selected={t.key === openKey} />
						))}
					</div>
				</details>
			)}

			{live ? (
				<section className="v6-block" aria-labelledby="v6-live-title">
					<h2 id="v6-live-title" className="v6-block-title">
						{v.liveTitle}
					</h2>
					<LiveTaskBrowser familyId={id} mode={mode} lang={lang} />
				</section>
			) : (
				<aside className="v6-browse" aria-labelledby="v6-browse-title">
					<div>
						<h2 id="v6-browse-title" className="v6-browse-title">
							{v.browseTitle}
						</h2>
						<p className="v6-block-sub">{v.browseBody}</p>
					</div>
					<CommandLine cmd={consoleCmd || `dynbench data pull --select ${selectTarget} && dynbench console`} label={st.copy} copiedLabel={st.copied} />
				</aside>
			)}
		</div>
	);
}
