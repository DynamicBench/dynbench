import { ui, type Lang } from '../../i18n/ui';
import type { ShowcaseModelOutcome } from '../dataClient';

type DotState = 'fail' | 'pass' | 'unscored';

function dotState(m: ShowcaseModelOutcome): DotState {
	if (!m.attempts) return 'unscored';
	return m.passed > 0 ? 'pass' : 'fail';
}

/** Mini model matrix: one dot per panel model (● fail / ○ pass / ◌ unscored) with a `k/n` tooltip. */
export function ModelDots({ models, lang }: { models: ShowcaseModelOutcome[] | null | undefined; lang: Lang }) {
	const s = ui[lang].sf;
	const list = models ?? [];
	if (list.length === 0) return null;
	const failed = list.filter((m) => dotState(m) === 'fail').length;
	return (
		<span className="v6-dots" role="img" aria-label={s.failedOf(failed, list.length)}>
			{list.map((m) => {
				const st = dotState(m);
				const tip = st === 'unscored' ? s.matrixUnscored(m.model) : s.matrixDot(m.model, m.passed, m.attempts);
				return <i key={m.model} className={`v6-dot is-${st}`} title={tip} />;
			})}
		</span>
	);
}

/** Full matrix table for the drawer: public model label × attempts / passed / truncated. */
export function ModelMatrixTable({
	models,
	lang,
	panel,
}: {
	models: ShowcaseModelOutcome[] | null | undefined;
	lang: Lang;
	panel?: { fingerprint?: string | null; min_attempts?: number | null } | null;
}) {
	const d = ui[lang].sf.drawer;
	const list = models ?? [];
	if (list.length === 0) return <p className="v6-muted">{d.noModels}</p>;
	return (
		<>
			<div className="v6-table-wrap">
				<table className="v6-matrix">
					<thead>
						<tr>
							<th scope="col">{d.matrixModel}</th>
							<th scope="col" className="num">
								{d.matrixAttempts}
							</th>
							<th scope="col" className="num">
								{d.matrixPassed}
							</th>
							<th scope="col" className="num">
								{d.matrixTruncated}
							</th>
						</tr>
					</thead>
					<tbody>
						{list.map((m) => {
							const st = dotState(m);
							return (
								<tr key={m.model}>
									<th scope="row">
										<i className={`v6-dot is-${st}`} aria-hidden="true" />
										<code>{m.model}</code>
									</th>
									<td className="num">{m.attempts}</td>
									<td className={`num ${st === 'fail' ? 'is-zero' : ''}`}>{m.passed}</td>
									<td className="num">{m.truncated ?? 0}</td>
								</tr>
							);
						})}
					</tbody>
				</table>
			</div>
			{(panel?.fingerprint || panel?.min_attempts) && (
				<p className="v6-fine">
					{panel?.fingerprint && (
						<>
							{d.panelFingerprint} <code>{panel.fingerprint}</code>
						</>
					)}
					{panel?.fingerprint && panel?.min_attempts ? ' · ' : ''}
					{panel?.min_attempts ? d.minAttempts(panel.min_attempts) : ''}
				</p>
			)}
		</>
	);
}
