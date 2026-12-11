// Kaplan–Meier survival sparkline S(t) as a step path. Points come precomputed (≤ 64) from feeds.km_survival;
// the front end only draws. An accessible text alternative is the median line rendered next to it.
import type { KmSummary } from '../dataClient';

export function KmSparkline({ km, label, width = 220, height = 64 }: { km: KmSummary; label: string; width?: number; height?: number }) {
	const pts = km.points;
	if (!pts.length) {
		return (
			<svg className="evo-km evo-km-empty" viewBox={`0 0 ${width} ${height}`} role="img" aria-label={label}>
				<line x1={4} y1={8} x2={width - 4} y2={8} stroke="var(--db-n4)" strokeWidth={1.4} strokeDasharray="3 3" />
				<line x1={4} y1={height - 6} x2={width - 4} y2={height - 6} stroke="var(--db-rule)" strokeWidth={1} />
			</svg>
		);
	}
	const maxDay = Math.max(km.max_days ?? 0, ...pts.map((p) => p[0]), 1);
	const x = (d: number) => 4 + (d / maxDay) * (width - 8);
	const y = (s: number) => 8 + (1 - Math.max(0, Math.min(1, s))) * (height - 14);
	let d = `M ${x(0)} ${y(1)}`;
	for (const [day, s] of pts) d += ` H ${x(day).toFixed(1)} V ${y(s).toFixed(1)}`;
	d += ` H ${x(maxDay).toFixed(1)}`;
	const half = y(0.5);
	return (
		<svg className="evo-km" viewBox={`0 0 ${width} ${height}`} role="img" aria-label={label}>
			<line x1={4} y1={half} x2={width - 4} y2={half} stroke="var(--db-rule)" strokeWidth={1} strokeDasharray="2 3" />
			<line x1={4} y1={height - 6} x2={width - 4} y2={height - 6} stroke="var(--db-rule)" strokeWidth={1} />
			<path d={d} fill="none" stroke="var(--evo-open)" strokeWidth={1.8} strokeLinejoin="round" />
		</svg>
	);
}
