import type { DiagramData } from './data';
import { flows } from './flows';
import { FlowGrid } from './svg';
import './diagrams.css';

/** One diagram with its title and caption from configs/inventory.json. */
export function Diagram({ id, d, heading = 'h3' }: { id: string; d: DiagramData; heading?: 'h2' | 'h3' | 'h4' }) {
	const build = flows[id];
	const meta = d.diagrams[id];
	if (!build || !meta) throw new Error(`unknown diagram ${id}`);
	const Heading = heading;
	return (
		<figure className="dg">
			<Heading className="dg-heading">{meta.title}</Heading>
			<div className="dg-canvas">
				<FlowGrid spec={build(d)} label={meta.title} />
			</div>
			<figcaption>{meta.caption}</figcaption>
		</figure>
	);
}
