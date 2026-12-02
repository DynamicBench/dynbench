import { useState } from 'react';
import { ui } from '../i18n/ui';
import { link, type Summary } from './data';
import { Diagram } from './diagrams/Diagram';
import { GoalLists } from './GoalLists';

// The contribution goals as tabs. Each shows its flow diagrams one at a
// time, then what is done and what is left; the goal page has all of it.
export function Goals({ summary }: { summary: Summary }) {
	const { goals, diagrams, sections, lang } = summary;
	const t = ui[lang].goals;
	const [active, setActive] = useState(goals[0].id);
	const [shown, setShown] = useState<Record<string, string>>({});
	const goal = goals.find((g) => g.id === active)!;
	const diagram = shown[goal.id] ?? goal.diagrams[0];

	return (
		<section className="section" aria-labelledby="goals-title">
			<header className="section-head">
				<h2 id="goals-title">{sections.goals.title}</h2>
				<p>{sections.goals.summary}</p>
			</header>

			<div className="goal-tabs" role="tablist" aria-label={t.tabs}>
				{goals.map((g, i) => (
					<button
						key={g.id}
						type="button"
						role="tab"
						id={`goal-tab-${g.id}`}
						aria-selected={g.id === active}
						aria-controls="goal-panel"
						onClick={() => setActive(g.id)}
					>
						<span className="goal-index">{i + 1}</span>
						<span className="goal-tab-text">
							{g.title}
							<span className="goal-progress">
								<span className="meter" aria-hidden="true">
									<span style={{ width: `${(100 * g.done.length) / (g.done.length + g.todo.length)}%` }} />
								</span>
								{t.progress(g.done.length, g.todo.length)}
							</span>
						</span>
					</button>
				))}
			</div>

			<div className="goal-panel" id="goal-panel" role="tabpanel" aria-labelledby={`goal-tab-${goal.id}`}>
				<p className="goal-summary">{goal.summary}</p>
				{goal.diagrams.length > 1 && (
					<div className="filters" role="group" aria-label={t.diagrams}>
						{goal.diagrams.map((id) => (
							<button key={id} type="button" aria-pressed={id === diagram} onClick={() => setShown({ ...shown, [goal.id]: id })}>
								{diagrams.diagrams[id].title}
							</button>
						))}
					</div>
				)}
				<Diagram key={diagram} id={diagram} d={diagrams} />

				<details className="fold-panel subtle">
					<summary>{t.detailsToggle(goal.done.length, goal.todo.length)}</summary>
					<div className="fold-body">
						<GoalLists done={goal.done} todo={goal.todo} lang={lang} />
					</div>
				</details>
				<p className="section-foot">
					<a href={link(`${goal.page}/`, lang)}>{t.open(goal.title)}</a>
				</p>
			</div>
			<p className="section-foot">
				<a href={link('roadmap/changelog/', lang)}>{t.allTodos(summary.counts.todos)}</a>
			</p>
		</section>
	);
}
