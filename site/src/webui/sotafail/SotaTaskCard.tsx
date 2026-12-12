import type { MouseEvent } from 'react';
import { ui, type Lang } from '../../i18n/ui';
import type { ShowcaseTask } from '../dataClient';
import { LicenseGlyph } from '../shared/LicenseGate';
import { ModelDots } from '../shared/ModelMatrix';
import { StatusBadge } from '../shared/StatusBadge';
import { localText, shortTaskId } from '../showcase';

/**
 * ~96 px task card. Rendered as a real link to the `?task=<key>` deep link (middle-click / copy keeps working);
 * a plain click opens the shared TaskDrawer in place.
 */
export function SotaTaskCard({
	task,
	lang,
	href,
	onOpen,
	showBenchmark = true,
	selected = false,
}: {
	task: ShowcaseTask;
	lang: Lang;
	href: string;
	onOpen: (task: ShowcaseTask) => void;
	showBenchmark?: boolean;
	selected?: boolean;
}) {
	const s = ui[lang].sf;
	const diagnosis = localText(task.diagnosis, lang);
	const onClick = (e: MouseEvent<HTMLAnchorElement>) => {
		if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
		e.preventDefault();
		onOpen(task);
	};
	return (
		<a
			className={`v6-card${selected ? ' is-selected' : ''} v6-card-${task.status}`}
			href={href}
			onClick={onClick}
			aria-haspopup="dialog"
		>
			<span className="v6-card-top">
				<code className="v6-card-tid" title={task.task_id}>
					{shortTaskId(task)}
				</code>
				<StatusBadge status={task.status} lang={lang} short />
			</span>
			<span className={`v6-card-diag${diagnosis ? '' : ' is-pending'}`}>{diagnosis || s.diagnosisPending}</span>
			<span className="v6-card-foot">
				{showBenchmark && <span className="v6-chip is-static">{task.benchmark_name || task.family_id}</span>}
				{task.area && <span className="v6-card-area">{ui[lang].areas[task.area] || task.area}</span>}
				<span className="v6-card-end">
					<ModelDots models={task.models} lang={lang} />
					<LicenseGlyph task={task} lang={lang} />
				</span>
			</span>
		</a>
	);
}
