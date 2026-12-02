import { ui, type Lang } from '../i18n/ui';
import { Inline } from './Inline';
import './goal.css';

/** A goal's done and todo lists, side by side when there is room; shared by the homepage and the goal pages. */
export function GoalLists({ done, todo, heading = 'h3', lang = 'zh' }: { done: string[]; todo: string[]; heading?: 'h2' | 'h3'; lang?: Lang }) {
	const Heading = heading;
	const t = ui[lang].goals;
	return (
		<div className="goal-lists">
			{[
				{ id: 'goal-todo', title: t.todo, items: todo, state: 'todo' },
				{ id: 'goal-done', title: t.done, items: done, state: 'done' },
			].map(({ id, title, items, state }) => (
				<section key={id} className="goal-list" aria-labelledby={id}>
					<Heading id={id}>
						{title} <span className="goal-count">{items.length}</span>
					</Heading>
					<ul className={state}>
						{items.map((item) => (
							<li key={item}>
								<Inline text={item} />
							</li>
						))}
					</ul>
				</section>
			))}
		</div>
	);
}
