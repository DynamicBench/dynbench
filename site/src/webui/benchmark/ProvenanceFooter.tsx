import { ui, type Lang } from '../../i18n/ui';

/** Anti-leak pledge plus data provenance: generation time, repository commit pin, feed version, upstream. */
export function ProvenanceFooter({
	lang,
	repo,
	generatedAt,
	repoHead,
	feedsVersion,
	upstreamUrl,
	upstreamRev,
}: {
	lang: Lang;
	repo: string;
	generatedAt: string | null;
	repoHead: string | null;
	feedsVersion: string | null;
	upstreamUrl: string | null;
	upstreamRev: string | null;
}) {
	const b = ui[lang].bench;
	return (
		<footer className="bd-provenance">
			<p className="bd-pledge">{b.pledge}</p>
			<p className="bd-prov-meta">
				{generatedAt && (
					<span>
						{b.generated} <code>{generatedAt.replace('+00:00', 'Z')}</code>
					</span>
				)}
				{repoHead && (
					<span>
						{b.repo}{' '}
						<a href={`${repo}/commit/${repoHead}`} target="_blank" rel="noreferrer">
							<code>{repoHead}</code>
						</a>
					</span>
				)}
				{feedsVersion && (
					<span>
						{b.feed} <code>v{feedsVersion}</code>
					</span>
				)}
				{upstreamUrl && (
					<span>
						{b.upstream}{' '}
						<a href={upstreamUrl} target="_blank" rel="noreferrer">
							{upstreamUrl.replace(/^https?:\/\//, '')}
						</a>
						{upstreamRev && <code> @ {upstreamRev}</code>}
					</span>
				)}
			</p>
		</footer>
	);
}
