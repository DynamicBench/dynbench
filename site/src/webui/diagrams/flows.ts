// One builder per diagram: inventory slice in, FlowSpec out. Every box that
// names a benchmark, harness, environment, layer, control or pipeline step
// takes it from the data, so adding one to configs/ redraws the diagrams.
// Titles and captions live in configs/inventory.json under "diagrams".

import { capabilityList, join, say, words, type DiagramData } from './data';
import type { FlowEdge, FlowNode, FlowSpec } from './svg';

const unique = <T,>(items: T[]) => [...new Set(items)];

// The diagrams' own words; everything else in a box comes from the (translated) inventory.
const zh = {
	onboarding: {
		columns: ['来源', '接入方式', '检查', '运行与判分', '输出'],
		source: '上游 benchmark',
		sourceSub: (all: number, integrated: number) => `清单 ${all} 个，已接入 ${integrated} 个`,
		entry: 'catalog 记录',
		entrySub: '已有题型：只加一条记录，固定 revision、许可和切片',
		kind: '题型插件',
		kindSub: '新的提问或判分方式：载入、出题、判分、对照',
		check: '能力检查',
		checkSub: '题目要的输入和动作，harness 给不给得了',
		controls: '无模型对照',
		controlsSub: (n: number) => `${n} 种对照，先确认判分器判得对`,
		harness: 'harness 运行',
		grade: '判分',
		row: '结果行',
		rowSub: '所有题型同一组字段，只存哈希',
	},
	capability: {
		columns: ['任务需要', 'harness 提供', '模型接受'],
		needs: (list: string, harness: string, missing: string) => `需要：${list}${missing ? `；${harness} 还缺${missing}` : ''}`,
		gives: (list: string) => `提供：${list}`,
		model: '模型端点',
		modelSub: (caps: string) => `在模型配置里声明能力（${caps}），bench run 付费调用前核对`,
	},
	judge: {
		columns: ['题目', '被测', '裁判', '判定'],
		verdicts: ['正确', '错误', '未作答'],
		unanswered: '截断的裁判回复同样不计分',
		question: '题面',
		questionSub: '只有问题本身',
		gold: '标准答案',
		goldSub: '不进被测模型的上下文',
		candidate: '被测模型',
		candidateSub: '回答、哈希、用量入账',
		prompt: '裁判提示词',
		promptSub: '上游模板，按 SHA-256 固定',
		judge: '裁判模型',
		judgeSub: '--judge 或 judge role 绑定，换裁判不改代码',
		controls: '无模型对照',
	},
	integration: {
		columns: ['harness 按场景', '宿主', '任务环境按类型'],
		planned: '计划中',
		host: '宿主',
		hostSub: '能力匹配、预算上限、隔离与回收、journal 断点续跑',
	},
	layers: {
		columns: ['系统与运行时', '每次运行', '任务 adapter'],
		machine: (runtime: string, cpus: number, ram: number, disk: number) => `${runtime}；${cpus} CPU，${ram} GB 内存，${disk} GB 磁盘`,
		overlay: '临时 overlay',
		overlaySub: '每次运行一层，结束后丢弃',
		tasks: (n: number) => `${n} 个任务`,
		next: '新的 backbone',
		nextSub: (base: string, adapter: string) => `同样的分层：${base}、可选的${adapter}、运行时镜像，在 desktop.json 登记环境与资源`,
	},
	maintenance: { ledger: '状态账本', ledgerSub: (fields: string) => `SQLite；${fields}` },
	sotaFail: {
		columns: ['候选', '逐级复测'],
		cadence: (track: string, cadence: string) => `${track}（${cadence}）`,
		pool: '候选题',
		poolSub: '新增或改变的题，以及历史共同失败线索',
		confirm: '独立复测',
		confirmSub: '之后被做对的题，换一次独立运行再确认',
	},
	community: {
		columns: ['提交', '契约', 'CI', '审核', '发布'],
		people: '社区贡献者',
		peopleSub: 'Issue 模板或 PR，结果附证据',
		agentSub: '照接入文档逐步执行，人只看结果',
		contract: '接入契约',
		contractSub: 'catalog 记录、题型插件、能力声明、JSON Schema',
		ci: '无密钥校验',
		ciSub: 'bench validate、bench controls、check_contracts、submission 校验',
		review: '维护者审核',
		reviewSub: '只审结果与证据',
		release: '合并与发布',
		releaseSub: '文档站、接入清单和能力表从仓库数据重新生成',
		upstream: '上游新版本',
		upstreamSub: '每日维护发现的变化',
		draft: '草稿 PR',
		draftSub: '自动追踪、提取并开 PR',
	},
};

const en: typeof zh = {
	onboarding: {
		columns: ['Source', 'How it joins', 'Checks', 'Run and grade', 'Output'],
		source: 'Upstream benchmark',
		sourceSub: (all: number, integrated: number) => `${all} on the list, ${integrated} onboarded`,
		entry: 'Catalog record',
		entrySub: 'Existing kind: add one record, pinning revision, license and slice',
		kind: 'Task-kind plugin',
		kindSub: 'A new way to ask or grade: load, prompt, grade, controls',
		check: 'Capability check',
		checkSub: 'Can the harness provide the inputs and actions the task needs?',
		controls: 'Model-free controls',
		controlsSub: (n: number) => `${n} controls confirm the grader grades correctly first`,
		harness: 'Harness run',
		grade: 'Grading',
		row: 'Result row',
		rowSub: 'Same fields for every kind, hashes only',
	},
	capability: {
		columns: ['Task needs', 'Harness provides', 'Model accepts'],
		needs: (list: string, harness: string, missing: string) => `Needs: ${list}${missing ? `; ${harness} lacks ${missing}` : ''}`,
		gives: (list: string) => `Provides: ${list}`,
		model: 'Model endpoint',
		modelSub: (caps: string) => `Capabilities declared in the model config (${caps}), checked before paid calls in bench run`,
	},
	judge: {
		columns: ['Task', 'Under test', 'Judge', 'Verdict'],
		verdicts: ['Correct', 'Incorrect', 'Not attempted'],
		unanswered: 'A truncated judge reply does not score either',
		question: 'Question',
		questionSub: 'Only the question itself',
		gold: 'Reference answer',
		goldSub: 'Never in the context of the model under test',
		candidate: 'Model under test',
		candidateSub: 'Answer, hashes and usage recorded',
		prompt: 'Judge prompt',
		promptSub: 'Upstream template, pinned by SHA-256',
		judge: 'Judge model',
		judgeSub: 'Bound with --judge or a judge role; swapping judges needs no code',
		controls: 'Model-free controls',
	},
	integration: {
		columns: ['Harnesses by scenario', 'Host', 'Task environments by type'],
		planned: 'Planned',
		host: 'Host',
		hostSub: 'Capability matching, budget caps, isolation and cleanup, journal resume',
	},
	layers: {
		columns: ['OS and runtime', 'Per run', 'Task adapters'],
		machine: (runtime: string, cpus: number, ram: number, disk: number) => `${runtime}; ${cpus} CPU, ${ram} GB RAM, ${disk} GB disk`,
		overlay: 'Temporary overlay',
		overlaySub: 'One layer per run, discarded afterwards',
		tasks: (n: number) => `${n} tasks`,
		next: 'A new backbone',
		nextSub: (base: string, adapter: string) =>
			`Same layers: ${base.toLowerCase()}, an optional ${adapter.toLowerCase()}, a runtime image, registered in desktop.json`,
	},
	maintenance: { ledger: 'State ledger', ledgerSub: (fields: string) => `SQLite; ${fields}` },
	sotaFail: {
		columns: ['Candidates', 'Cascaded re-tests'],
		cadence: (track: string, cadence: string) => `${track} (${cadence.toLowerCase()})`,
		pool: 'Candidate tasks',
		poolSub: 'New or changed tasks, plus historical common-failure leads',
		confirm: 'Independent re-test',
		confirmSub: 'Tasks solved later are confirmed by another independent run',
	},
	community: {
		columns: ['Submit', 'Contract', 'CI', 'Review', 'Release'],
		people: 'Community contributors',
		peopleSub: 'Issue template or PR, with evidence for results',
		agentSub: 'Follows the onboarding docs step by step; people only look at results',
		contract: 'Onboarding contract',
		contractSub: 'Catalog records, task-kind plugins, capability declarations, JSON Schema',
		ci: 'Key-free checks',
		ciSub: 'bench validate, bench controls, check_contracts, submission checks',
		review: 'Maintainer review',
		reviewSub: 'Results and evidence only',
		release: 'Merge and release',
		releaseSub: 'Docs site, onboarding list and capability table regenerated from repository data',
		upstream: 'New upstream version',
		upstreamSub: 'Changes found by daily maintenance',
		draft: 'Draft PR',
		draftSub: 'Tracked, extracted and opened automatically',
	},
};

const T = { zh, en };
const chain = (ids: string[], extra: Partial<FlowEdge> = {}): FlowEdge[] =>
	ids.slice(1).map((to, i) => ({ from: ids[i], to, ...extra }));

function onboarding(d: DiagramData): FlowSpec {
	const integrated = d.benchmarks.filter((b) => b.status === 'integrated').length;
	const harnesses = d.harnessGroups.flatMap((g) => g.items.map((h) => h.id));
	const graders = unique(d.kinds.map((k) => say(d.labels.environments, k.environment)));
	const controls = unique(Object.values(d.controls).flat()).length;
	const t = T[d.lang].onboarding;
	const widths = [1, 1.2, 1, 1.25, 0.9];
	return {
		id: 'onboarding',
		columns: t.columns.map((title, i) => ({ title, width: widths[i] })),
		rows: 2,
		rowHeight: 100,
		nodes: [
			{ id: 'source', col: 0, row: 0, span: 2, title: t.source, sub: t.sourceSub(d.benchmarks.length, integrated) },
			{ id: 'entry', col: 1, row: 0, title: t.entry, sub: t.entrySub },
			{ id: 'kind', col: 1, row: 1, title: t.kind, sub: t.kindSub, tone: 'lavender' },
			{ id: 'check', col: 2, row: 0, title: t.check, sub: t.checkSub },
			{ id: 'controls', col: 2, row: 1, title: t.controls, sub: t.controlsSub(controls) },
			{ id: 'harness', col: 3, row: 0, title: t.harness, sub: join(d, harnesses) },
			{ id: 'grade', col: 3, row: 1, title: t.grade, sub: join(d, graders) },
			{ id: 'row', col: 4, row: 0, span: 2, title: t.row, sub: t.rowSub, tone: 'rose' },
		],
		edges: [
			{ from: 'source', to: 'entry' },
			{ from: 'source', to: 'kind' },
			{ from: 'entry', to: 'check' },
			{ from: 'kind', to: 'controls' },
			{ from: 'check', to: 'harness' },
			{ from: 'harness', to: 'grade' },
			{ from: 'controls', to: 'grade' },
			{ from: 'grade', to: 'row' },
		],
	};
}

/** Benchmarks grouped by (harness, needs, gap, status), each drawn against the harness it runs on. */
function capability(d: DiagramData): FlowSpec {
	const harnesses = d.harnessGroups.flatMap((g) => g.items);
	const order = harnesses.map((h) => h.id);
	const groups = new Map<string, { names: string[]; harness: string; model: string[]; actions: string[]; missing: string[]; planned: boolean }>();
	for (const b of d.benchmarks) {
		for (const harness of b.harnesses) {
			const missing = b.gaps.find((g) => g.harness === harness)?.missing ?? [];
			const key = JSON.stringify([harness, b.needs, missing, b.status]);
			const group = groups.get(key) ?? { names: [], harness, ...b.needs, missing, planned: b.status !== 'integrated' };
			group.names.push(b.name);
			groups.set(key, group);
		}
	}
	const list = [...groups.values()].sort(
		(a, b) => order.indexOf(a.harness) - order.indexOf(b.harness) || Number(a.planned) - Number(b.planned),
	);

	// Each harness sits level with the benchmarks it serves, never closer than one row to the previous one.
	let last = -1;
	const harnessRow = new Map<string, number>();
	for (const h of order) {
		const rows = list.flatMap((g, i) => (g.harness === h ? [i] : []));
		const want = rows.length ? rows.reduce((a, b) => a + b, 0) / rows.length : last + 1;
		last = Math.max(want, last + 1);
		harnessRow.set(h, last);
	}
	const rows = Math.ceil(Math.max(list.length, last + 1));
	const t = T[d.lang].capability;

	const nodes: FlowNode[] = [
		...list.map((g, i) => ({
			id: `b${i}`,
			col: 0,
			row: i,
			title: join(d, g.names),
			sub: t.needs(capabilityList(d, g.model, g.actions), g.harness, words(d, g.missing)),
			planned: g.planned,
		})),
		...harnesses.map((h) => ({
			id: h.id,
			col: 1,
			row: harnessRow.get(h.id)!,
			title: h.id,
			mono: true,
			sub: t.gives(capabilityList(d, h.model, h.actions)),
		})),
		{
			id: 'model',
			col: 2,
			row: 0,
			span: rows,
			title: t.model,
			sub: t.modelSub(words(d, d.modelCapabilities)),
			tone: 'lavender',
		},
	];
	return {
		id: 'capability',
		columns: [{ title: t.columns[0], width: 1.5 }, { title: t.columns[1] }, { title: t.columns[2], width: 0.8 }],
		gap: 56,
		rows,
		rowHeight: 64,
		nodes,
		edges: [
			...list.map((g, i) => ({ from: `b${i}`, to: g.harness, planned: g.missing.length > 0 })),
			...harnesses.map((h) => ({ from: h.id, to: 'model' })),
		],
	};
}

function judge(d: DiagramData): FlowSpec {
	// Letters and meanings of the upstream SimpleQA grader template.
	const t = T[d.lang].judge;
	const verdicts = [
		['A', t.verdicts[0], 'passed = true'],
		['B', t.verdicts[1], 'passed = false'],
		['C', t.verdicts[2], t.unanswered],
	];
	const widths = [1, 1, 1.2, 0.9];
	return {
		id: 'judge',
		columns: t.columns.map((title, i) => ({ title, width: widths[i] })),
		rows: 3,
		rowHeight: 78,
		nodes: [
			{ id: 'question', col: 0, row: 0, title: t.question, sub: t.questionSub },
			{ id: 'gold', col: 0, row: 1, title: t.gold, sub: t.goldSub },
			{ id: 'candidate', col: 1, row: 0, title: t.candidate, sub: t.candidateSub },
			{ id: 'prompt', col: 2, row: 0, title: t.prompt, sub: t.promptSub, tone: 'lavender' },
			{ id: 'judge', col: 2, row: 1, title: t.judge, sub: t.judgeSub },
			{
				id: 'controls',
				col: 0,
				row: 2,
				cols: 2,
				title: t.controls,
				sub: join(d, d.controls['judge-qa'] ?? []),
			},
			...verdicts.map(([letter, label, sub], i) => ({
				id: letter,
				col: 3,
				row: i,
				title: `${letter} ${label}`,
				sub,
				tone: i === 0 ? ('rose' as const) : undefined,
			})),
		],
		edges: [
			{ from: 'question', to: 'candidate' },
			{ from: 'candidate', to: 'prompt' },
			{ from: 'gold', to: 'prompt' },
			{ from: 'prompt', to: 'judge' },
			{ from: 'controls', to: 'judge' },
			...verdicts.map(([letter]) => ({ from: 'judge', to: letter })),
		],
	};
}

function integration(d: DiagramData): FlowSpec {
	const environments = unique(d.kinds.map((k) => k.environment));
	const t = T[d.lang].integration;
	const targets = [
		...environments.map((env) => ({
			id: `env-${env}`,
			title: say(d.labels.environments, env),
			sub: join(d, d.kinds.filter((k) => k.environment === env).map((k) => d.labels.kinds[k.id]?.label ?? k.id)),
			planned: false,
		})),
		...d.plannedEnvironments.map((name, i) => ({ id: `planned-${i}`, title: name, sub: t.planned, planned: true })),
	];
	const rows = Math.max(targets.length, d.harnessGroups.length);
	const share = rows / d.harnessGroups.length;
	return {
		id: 'integration',
		columns: [{ title: t.columns[0], width: 1.3 }, { title: t.columns[1], width: 0.9 }, { title: t.columns[2], width: 1.1 }],
		gap: 64,
		rows,
		rowHeight: 54,
		nodes: [
			...d.harnessGroups.map((g, i) => ({
				id: g.id,
				col: 0,
				row: i * share + (share - 1) / 2,
				title: g.title,
				sub: join(d, g.items.map((h) => h.id)),
			})),
			{ id: 'host', col: 1, row: 0, span: rows, title: t.host, sub: t.hostSub, tone: 'lavender' },
			...targets.map((t, i) => ({ ...t, col: 2, row: i })),
		],
		edges: [
			...d.harnessGroups.map((g) => ({ from: g.id, to: 'host' })),
			...targets.map((t) => ({ from: 'host', to: t.id, planned: t.planned })),
		],
	};
}

function layers(d: DiagramData): FlowSpec {
	const nodes: FlowNode[] = [];
	const edges: FlowEdge[] = [];
	const t = T[d.lang].layers;
	d.backbones.forEach((b, row) => {
		const r = b.resources;
		const base = b.layers.filter((l) => l.kind === 'base');
		const extra = b.layers.filter((l) => l.kind !== 'base');
		const ids = [`${b.os}-os`, `${b.os}-base`, ...(extra.length ? [`${b.os}-extra`] : []), `${b.os}-run`, `${b.os}-task`];
		nodes.push(
			{ id: ids[0], col: 0, row, title: b.title, sub: t.machine(b.runtime, r.cpus, r.ram_gb, r.disk_gb) },
			{ id: `${b.os}-base`, col: 1, row, title: join(d, base.map((l) => l.id)), mono: true, sub: say(d.labels.layers, 'base') },
			{ id: `${b.os}-run`, col: 3, row, title: t.overlay, sub: t.overlaySub, tone: 'lavender' },
			{
				id: `${b.os}-task`,
				col: 4,
				row,
				title: join(d, b.adapters.map((a) => a.id)),
				mono: true,
				sub: join(d, b.adapters.map((a) => t.tasks(a.tasks))),
			},
		);
		if (extra.length) nodes.push({ id: `${b.os}-extra`, col: 2, row, title: join(d, extra.map((l) => l.id)), mono: true, sub: join(d, unique(extra.map((l) => say(d.labels.layers, l.kind)))) });
		edges.push(...chain(ids));
	});
	nodes.push({
		id: 'next',
		col: 0,
		row: d.backbones.length,
		cols: 5,
		title: t.next,
		sub: t.nextSub(say(d.labels.layers, 'base'), say(d.labels.layers, 'adapter')),
		planned: true,
	});
	return {
		id: 'layers',
		columns: [{ title: t.columns[0], width: 1.5 }, { title: say(d.labels.layers, 'base') }, { title: say(d.labels.layers, 'adapter') }, { title: t.columns[1] }, { title: t.columns[2] }],
		rows: d.backbones.length + 1,
		rowHeight: 76,
		nodes,
		edges,
	};
}

/** The daily steps snake across two rows and end in the state ledger. */
function maintenance(d: DiagramData): FlowSpec {
	const steps = d.pipeline.daily;
	const across = Math.ceil((steps.length + 1) / 2);
	const place = (i: number) => (i < across ? { col: i, row: 0 } : { col: 2 * across - 1 - i, row: 1 });
	return {
		id: 'maintenance',
		columns: Array.from({ length: across }, () => ({ title: '' })),
		rows: 2,
		rowHeight: 112,
		nodes: [
			...steps.map((s, i) => ({ id: s.id, ...place(i), title: s.title, sub: s.detail })),
			{
				id: 'ledger',
				...place(steps.length),
				title: T[d.lang].maintenance.ledger,
				sub: T[d.lang].maintenance.ledgerSub(join(d, d.pipeline.status.map((s) => s.field))),
				tone: 'lavender',
			},
		],
		edges: chain([...steps.map((s) => s.id), 'ledger']),
	};
}

function sotaFail(d: DiagramData): FlowSpec {
	const { cascade, releases } = d.pipeline;
	const internalSuites = d.pipeline.internal_suites ?? [];
	const allTracks = [...releases, ...internalSuites];
	// The diagram shows how the two public tracks and the internal Control QA suite feed each other.
	const track = (id: string) => {
		const found = allTracks.find((r) => r.id === id);
		if (!found) throw new Error(`diagram sota-fail: no track ${id} in pipeline.releases / internal_suites`);
		return found;
	};
	const [sota, evolving, control] = ['sota-fail', 'evolving', 'control'].map(track);
	const last = cascade.length;
	const t = T[d.lang].sotaFail;
	return {
		id: 'sota-fail',
		columns: Array.from({ length: last + 1 }, (_, i) => ({ title: t.columns[i] ?? '' })),
		rows: 2,
		rowHeight: 112,
		nodes: [
			{ id: 'pool', col: 0, row: 0, title: t.pool, sub: t.poolSub },
			...cascade.map((s, i) => ({ id: s.id, col: i + 1, row: 0, title: s.title, sub: s.detail })),
			{ id: 'sota', col: last, row: 1, title: t.cadence(sota.track, sota.cadence), sub: sota.rule, tone: 'rose' },
			{ id: 'confirm', col: last - 1, row: 1, title: t.confirm, sub: t.confirmSub },
			{ id: 'evolving', col: last - 2, row: 1, title: t.cadence(evolving.track, evolving.cadence), sub: evolving.rule, tone: 'lavender' },
			{ id: 'control', col: 0, row: 1, title: t.cadence(control.track, control.cadence), sub: control.rule },
		],
		edges: [
			...chain(['pool', ...cascade.map((s) => s.id), 'sota'], { tone: 'rose' }),
			...chain(['sota', 'confirm', 'evolving'], { tone: 'lavender' }),
			{ from: 'control', to: cascade[0].id },
		],
	};
}

function community(d: DiagramData): FlowSpec {
	const t = T[d.lang].community;
	return {
		id: 'community',
		columns: t.columns.map((title) => ({ title })),
		rows: 3,
		rowHeight: 84,
		nodes: [
			{ id: 'people', col: 0, row: 0, title: t.people, sub: t.peopleSub },
			{ id: 'agent', col: 0, row: 1, title: 'Agent', sub: t.agentSub },
			{ id: 'contract', col: 1, row: 0, span: 2, title: t.contract, sub: t.contractSub, tone: 'lavender' },
			{ id: 'ci', col: 2, row: 0, span: 2, title: t.ci, sub: t.ciSub },
			{ id: 'review', col: 3, row: 0, span: 2, title: t.review, sub: t.reviewSub },
			{ id: 'release', col: 4, row: 0, span: 2, title: t.release, sub: t.releaseSub, tone: 'rose' },
			{ id: 'upstream', col: 0, row: 2, title: t.upstream, sub: t.upstreamSub, planned: true },
			{ id: 'draft', col: 1, row: 2, title: t.draft, sub: t.draftSub, planned: true },
		],
		edges: [
			{ from: 'people', to: 'contract' },
			{ from: 'agent', to: 'contract' },
			...chain(['contract', 'ci', 'review', 'release']),
			...chain(['upstream', 'draft', 'ci'], { planned: true }),
		],
	};
}

export const flows: Record<string, (d: DiagramData) => FlowSpec> = {
	onboarding,
	capability,
	judge,
	integration,
	layers,
	maintenance,
	'sota-fail': sotaFail,
	community,
};
