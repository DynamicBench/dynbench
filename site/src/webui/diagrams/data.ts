// The slice of public.json the diagrams draw from. Both the homepage (as
// hydrated props) and the goal pages (server-rendered) pass this, so it stays
// small: ids, labels and capability lists, no notes or entry details.

import type { Lang } from '../../i18n/ui';

type PublicData = typeof import('../../data/public.json');
export type Inventory = PublicData['inventory'];

export function diagramData(inv: Inventory, lang: Lang = 'zh') {
	return {
		lang,
		diagrams: inv.diagrams as Record<string, { title: string; caption: string }>,
		labels: {
			kinds: inv.labels.kinds as Record<string, { label: string; grading: string }>,
			capabilities: inv.labels.capabilities as Record<string, string>,
			environments: inv.labels.environments as Record<string, string>,
			layers: inv.labels.layers as Record<string, string>,
		},
		kinds: Object.entries(inv.capabilities.kinds).map(([id, kind]) => ({
			id,
			environment: kind.environment,
			interactive: kind.interactive,
			harness: kind.harness,
		})),
		modelCapabilities: inv.capabilities.model,
		actions: inv.capabilities.actions,
		controls: inv.controls as Record<string, string[]>,
		harnessGroups: inv.harnesses.map((group) => ({
			id: group.id,
			title: group.title,
			items: group.items.map((h) => ({ id: h.id, status: h.status, protocol: h.protocol, model: h.model, actions: h.actions })),
		})),
		benchmarks: inv.benchmarks.flatMap((group) =>
			group.items.map((b) => ({ id: b.id, name: b.name, status: b.status, harnesses: b.harnesses, needs: b.needs, gaps: b.gaps })),
		),
		backbones: inv.environments.backbones.map((b) => ({
			os: b.os,
			title: b.title,
			runtime: b.runtime,
			resources: b.resources,
			layers: b.layers,
			adapters: b.adapters.map((a) => ({ id: a.id, tasks: a.tasks })),
		})),
		plannedEnvironments: inv.environments.images.filter((g) => 'planned' in g && g.planned).flatMap((g) => g.items.map((i) => i.name)),
		pipeline: inv.pipeline,
	};
}

export type DiagramData = ReturnType<typeof diagramData>;

/** A label from one of the inventory's label maps, or the key itself. */
export const say = (map: Record<string, string>, key: string) => map[key] ?? key;

/** A list in the diagram's language: 文本、图像 or Text, Image. */
export const join = (d: DiagramData, items: string[]) => items.join(d.lang === 'zh' ? '、' : ', ');

/** Capability keys as words, e.g. 文本、图像. */
export const words = (d: DiagramData, keys: string[]) => join(d, keys.map((k) => say(d.labels.capabilities, k)));

/** Model inputs, then actions, e.g. 文本、图像；Shell. */
export function capabilityList(d: DiagramData, model: string[], actions: string[] = []) {
	return [words(d, model), words(d, actions)].filter(Boolean).join(d.lang === 'zh' ? '；' : '; ');
}
