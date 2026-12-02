// Drawing primitives shared by every diagram: text wrapping, a labelled box,
// and FlowGrid, which lays boxes out on a column/row grid and routes
// left-to-right connectors between them. Diagrams describe what to draw as a
// FlowSpec built from the inventory; none of them positions text by hand.

export const WIDTH = 960;
const TITLE = 14;
const SUB = 12.5;
const TITLE_LINE = 18;
const SUB_LINE = 16;
const PAD = 12;

const WIDE = /[⺀-鿿豈-﫿＀-￯　-〿]/;
// One CJK character, or a run of other non-space characters, or spaces.
const TOKENS = /[⺀-鿿豈-﫿＀-￯　-〿]|[^\s⺀-鿿豈-﫿＀-￯　-〿]+|\s+/g;

const round = (v: number) => Math.round(v * 10) / 10;
const cls = (...names: (string | false | undefined)[]) => names.filter(Boolean).join(' ');

/** Estimated rendered width: CJK glyphs are 1em, Latin about 0.56em (0.6em in mono). */
export function textWidth(text: string, size: number, mono = false) {
	let units = 0;
	for (const ch of text) units += WIDE.test(ch) ? 1 : mono ? 0.6 : 0.56;
	return units * size;
}

/** Greedy wrap: CJK may break anywhere, Latin only at spaces; an over-long word gets its own line. */
export function wrap(text: string, width: number, size: number, mono = false): string[] {
	const lines: string[] = [];
	let line = '';
	for (const token of text.match(TOKENS) ?? []) {
		if (!line.trim() || textWidth((line + token).trimEnd(), size, mono) <= width) {
			line += token;
			continue;
		}
		lines.push(line.trimEnd());
		line = token.trimStart();
	}
	if (line.trim()) lines.push(line.trimEnd());
	return lines;
}

export type Tone = 'rose' | 'lavender';

export type BoxProps = {
	x: number;
	y: number;
	w: number;
	h: number;
	title: string;
	sub?: string;
	tone?: Tone;
	/** Not built yet: dashed outline, muted text. */
	planned?: boolean;
	/** Title is an identifier (harness id, layer id) and is set in the mono face. */
	mono?: boolean;
	className?: string;
};

function lines(w: number, title: string, sub?: string, mono?: boolean) {
	const titles = wrap(title, w - PAD * 2, TITLE, mono);
	const subs = sub ? wrap(sub, w - PAD * 2, SUB) : [];
	return { titles, subs, block: titles.length * TITLE_LINE + (subs.length ? 4 + subs.length * SUB_LINE : 0) };
}

/** The least height a box of width w needs for its wrapped text. */
export function boxHeight(w: number, title: string, sub?: string, mono?: boolean) {
	return lines(w, title, sub, mono).block + PAD * 2;
}

export function Box({ x, y, w, h, title, sub, tone, planned, mono, className }: BoxProps) {
	const { titles, subs, block } = lines(w, title, sub, mono);
	const top = y + (h - block) / 2;
	return (
		<g className={cls('dg-node', tone, planned && 'planned', className)}>
			<rect x={round(x)} y={round(y)} width={round(w)} height={round(h)} rx={10} />
			{titles.map((line, i) => (
				<text key={`t${i}`} className={cls('dg-title', mono && 'dg-mono')} x={round(x + PAD)} y={round(top + 13 + i * TITLE_LINE)}>
					{line}
				</text>
			))}
			{subs.map((line, i) => (
				<text key={`s${i}`} className="dg-sub" x={round(x + PAD)} y={round(top + titles.length * TITLE_LINE + 16 + i * SUB_LINE)}>
					{line}
				</text>
			))}
		</g>
	);
}

/** Arrowhead shared by a diagram's connectors; ids are prefixed so several diagrams can share a page. */
export function Arrow({ id }: { id: string }) {
	return (
		<defs>
			<marker id={`${id}-arrow`} viewBox="0 0 8 8" refX={7.5} refY={4} markerWidth={7} markerHeight={7} orient="auto">
				<path className="dg-arrow" d="M0 0.8 L8 4 L0 7.2 z" />
			</marker>
		</defs>
	);
}

/**
 * A connector plus, unless it is planned, a short dash that travels along it.
 * The travelling dash is hidden under prefers-reduced-motion; the line stays.
 */
export function Wire({ d, arrow, planned, tone, index = 0 }: { d: string; arrow?: string; planned?: boolean; tone?: Tone; index?: number }) {
	return (
		<g>
			<path className={cls('dg-edge', planned && 'planned', tone)} d={d} markerEnd={arrow ? `url(#${arrow}-arrow)` : undefined} />
			{!planned && (
				<path className="dg-pulse" d={d} pathLength={100} style={{ animationDelay: `${-round((index * 0.53) % 3.2)}s` }} />
			)}
		</g>
	);
}

export type FlowNode = Omit<BoxProps, 'x' | 'y' | 'w' | 'h'> & {
	id: string;
	col: number;
	/** Row of the top edge; fractions are allowed to centre a box between rows. */
	row: number;
	/** Rows the box is tall. */
	span?: number;
	/** Columns the box is wide. */
	cols?: number;
};
export type FlowEdge = { from: string; to: string; planned?: boolean; tone?: Tone };
export type FlowSpec = {
	id: string;
	/** An empty title draws no column heading. */
	columns: { title: string; width?: number }[];
	/** Space between columns, where connectors turn. */
	gap?: number;
	rows: number;
	rowHeight: number;
	nodes: FlowNode[];
	edges: FlowEdge[];
};

type Rect = { x: number; y: number; w: number; h: number };

/**
 * Connector from a to b. When b sits above or below a and spans a's centre, it
 * runs straight up or down. Otherwise it leaves the side of a facing b, turns
 * in the gap next to b's column and enters b from that side, so edges into
 * one box share a vertical run.
 */
function route(a: Rect, b: Rect, gap: number) {
	const cx = a.x + a.w / 2;
	if (cx >= b.x && cx <= b.x + b.w && (b.y >= a.y + a.h || b.y + b.h <= a.y)) {
		const x = round(cx);
		return b.y > a.y ? `M${x} ${round(a.y + a.h)} V${round(b.y)}` : `M${x} ${round(a.y)} V${round(b.y + b.h)}`;
	}
	const dir = b.x >= a.x + a.w ? 1 : -1;
	const [x1, y1, x2, y2] = [dir > 0 ? a.x + a.w : a.x, a.y + a.h / 2, dir > 0 ? b.x : b.x + b.w, b.y + b.h / 2].map(round);
	if (Math.abs(y1 - y2) < 1) return `M${x1} ${y1} H${x2}`;
	const xm = round(x2 - (dir * gap) / 2);
	const r = Math.min(8, Math.abs(y2 - y1) / 2);
	const s = Math.sign(y2 - y1);
	return `M${x1} ${y1} H${round(xm - dir * r)} Q${xm} ${y1} ${xm} ${round(y1 + s * r)} V${round(y2 - s * r)} Q${xm} ${y2} ${round(xm + dir * r)} ${y2} H${x2}`;
}

export function FlowGrid({ spec, label }: { spec: FlowSpec; label: string }) {
	const gap = spec.gap ?? 44;
	const head = spec.columns.some((c) => c.title) ? 24 : 0;
	const weights = spec.columns.map((c) => c.width ?? 1);
	const unit = (WIDTH - gap * (weights.length - 1)) / weights.reduce((a, b) => a + b, 0);
	const xs = weights.map((_, i) => weights.slice(0, i).reduce((a, b) => a + b * unit + gap, 0));
	const span = (col: number, cols: number) => {
		const last = col + cols - 1;
		return xs[last] + weights[last] * unit - xs[col];
	};
	const need = (n: FlowNode) => boxHeight(span(n.col, n.cols ?? 1), n.title, n.sub, n.mono) + 10;
	const whole = (n: FlowNode) => Number.isInteger(n.row) && (n.span ?? 1) === 1;
	// rowHeight is a floor: a row grows to fit its tallest single-row box.
	const heights = Array.from({ length: spec.rows }, (_, row) =>
		Math.max(spec.rowHeight, ...spec.nodes.filter((n) => whole(n) && n.row === row).map(need)),
	);
	// y of a (possibly fractional) row boundary.
	const rowY = (r: number) => {
		const i = Math.min(Math.floor(r), heights.length - 1);
		return head + heights.slice(0, i).reduce((a, b) => a + b, 0) + (r - i) * heights[i];
	};
	// A box over several rows, or part of one, grows the rows it covers, in
	// proportion to how much of each it covers.
	for (const n of spec.nodes.filter((n) => !whole(n))) {
		const [top, bottom] = [n.row, n.row + (n.span ?? 1)];
		const short = need(n) - (rowY(bottom) - rowY(top));
		if (short <= 0) continue;
		const cover = heights.map((_, i) => Math.max(0, Math.min(bottom, i + 1) - Math.max(top, i)));
		// The box gains c * growth from a row it covers a fraction c of.
		const total = cover.reduce((a, c) => a + c * c, 0);
		cover.forEach((c, i) => (heights[i] += (short * c) / total));
	}
	const height = head + heights.reduce((a, b) => a + b, 0);
	const rects = new Map<string, Rect>(
		spec.nodes.map((n) => {
			const top = rowY(n.row);
			return [n.id, { x: xs[n.col], y: top + 5, w: span(n.col, n.cols ?? 1), h: rowY(n.row + (n.span ?? 1)) - top - 10 }];
		}),
	);
	const at = (id: string) => {
		const rect = rects.get(id);
		if (!rect) throw new Error(`diagram ${spec.id}: no node ${id}`);
		return rect;
	};

	return (
		<svg viewBox={`0 0 ${WIDTH} ${round(height)}`} role="img" aria-label={label}>
			<Arrow id={spec.id} />
			{spec.columns.map(
				(c, i) =>
					c.title && (
						<text key={i} className="dg-col" x={round(xs[i])} y={14}>
							{c.title}
						</text>
					),
			)}
			{spec.edges.map((e, i) => (
				<Wire key={`${e.from}>${e.to}`} d={route(at(e.from), at(e.to), gap)} arrow={spec.id} planned={e.planned} tone={e.tone} index={i} />
			))}
			{spec.nodes.map(({ id, col, row, span, cols, ...box }) => (
				<Box key={id} {...at(id)} {...box} />
			))}
		</svg>
	);
}
