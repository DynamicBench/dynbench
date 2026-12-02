import { Arrow, Box, Wire } from '../diagrams/svg';
import '../diagrams/diagrams.css';

const WIDTH = 960;
const GAP = 34;
const BOX_H = 62;
const BAND_TOP = BOX_H + 42;
const BAND_H = 132;

/**
 * The onboarding funnel: one labelled box per stage joined by flow connectors (the diagram primitives), and under
 * it a band whose height follows each stage's count (square-root scale, so small stages stay visible). Every bar
 * carries its count as text; a stage is a button that filters the benchmark view.
 */
export function Funnel({ stages, label, onSelect, active }: { stages: { id: string; label: string; count: number; sub?: string }[]; label: string; onSelect?: (id: string) => void; active?: string | null }) {
	const n = stages.length;
	const w = (WIDTH - GAP * (n - 1)) / n;
	const max = Math.max(1, ...stages.map((s) => s.count));
	const x = (i: number) => i * (w + GAP);
	const h = (c: number) => Math.max(6, BAND_H * Math.sqrt(c / max));
	const mid = BAND_TOP + BAND_H / 2;
	const height = BAND_TOP + BAND_H + 34;
 	const share = (c: number) => `${Math.max(2, Math.sqrt(c / max) * 100)}%`;
	return (
		<div className="funnel-wrap">
		{/* Narrow containers get the same data as a vertical list of bars (CSS picks one). */}
		<ol className="funnel-list" aria-label={label}>
			{stages.map((s) => (
				<li key={s.id} className={`${active === s.id ? 'active' : ''}${s.id === 'certified' ? ' certified' : ''}`}>
					{onSelect ? (
						<button type="button" onClick={() => onSelect(s.id)} aria-pressed={active === s.id}>
							<span className="fl-label">{s.label}</span>
							<span className="fl-bar" aria-hidden="true">
								<span style={{ width: share(s.count) }} />
							</span>
							<strong className="fl-count">{s.count}</strong>
						</button>
					) : (
						<span className="fl-row">
							<span className="fl-label">{s.label}</span>
							<span className="fl-bar" aria-hidden="true">
								<span style={{ width: share(s.count) }} />
							</span>
							<strong className="fl-count">{s.count}</strong>
						</span>
					)}
				</li>
			))}
		</ol>
		<svg className="funnel" viewBox={`0 0 ${WIDTH} ${height}`} role="group" aria-label={label}>
			<Arrow id="funnel" />
			{stages.slice(1).map((s, i) => (
				<Wire key={`w${s.id}`} d={`M${x(i) + w} ${BOX_H / 2} H${x(i + 1)}`} arrow="funnel" index={i} />
			))}
			{stages.map((s, i) => (
				<Box key={s.id} x={x(i)} y={0} w={w} h={BOX_H} title={s.label} sub={s.sub} tone={s.id === 'onboarding' || active === s.id ? 'lavender' : undefined} planned={s.count === 0} />
			))}
			{stages.slice(1).map((s, i) => {
				const a = h(stages[i].count);
				const b = h(s.count);
				const x1 = x(i) + w;
				const x2 = x(i + 1);
				return <path key={`b${s.id}`} className="funnel-band" d={`M${x1} ${mid - a / 2} C${x1 + GAP / 2} ${mid - a / 2} ${x2 - GAP / 2} ${mid - b / 2} ${x2} ${mid - b / 2} V${mid + b / 2} C${x2 - GAP / 2} ${mid + b / 2} ${x1 + GAP / 2} ${mid + a / 2} ${x1} ${mid + a / 2} Z`} />;
			})}
			{stages.map((s, i) => {
				const bh = h(s.count);
				const select = () => onSelect?.(s.id);
				return (
					<g
						key={`bar${s.id}`}
						className={`funnel-bar${active === s.id ? ' active' : ''}${s.id === 'certified' ? ' certified' : ''}`}
						role={onSelect ? 'button' : undefined}
						tabIndex={onSelect ? 0 : undefined}
						aria-label={`${s.label}: ${s.count}`}
						aria-pressed={onSelect ? active === s.id : undefined}
						onClick={select}
						onKeyDown={(e) => (e.key === 'Enter' || e.key === ' ') && (e.preventDefault(), select())}
					>
						<rect x={x(i)} y={mid - bh / 2} width={w} height={bh} rx={8} />
						<text className="funnel-count" x={x(i) + w / 2} y={bh > 34 ? mid + 9 : mid - bh / 2 - 8} textAnchor="middle">
							{s.count}
						</text>
						<text className="funnel-label" x={x(i) + w / 2} y={BAND_TOP + BAND_H + 24} textAnchor="middle">
							{s.label}
						</text>
					</g>
				);
			})}
		</svg>
		</div>
	);
}
