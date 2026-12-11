// Shared formatting, text-clipping, and template-highlighting helpers used across WebUI pages.
import { createElement, Fragment } from 'react';
import type { Lang } from '../i18n/ui';
import type { LocalizedDoc } from './dataClient';

export function shortDate(iso?: string | null): string {
	return iso ? iso.slice(0, 10) : '—';
}

export function resolveDoc(doc: LocalizedDoc | undefined, lang: Lang): string {
	if (!doc) return '';
	if (typeof doc === 'string') return doc;
	return doc[lang] || doc.zh || doc.en || '';
}

export function fmtNum(n: number | null | undefined, lang: Lang): string {
	if (n === null || n === undefined) return '—';
	return n.toLocaleString(lang === 'zh' ? 'zh-CN' : 'en-US');
}

/** Localized one-line blocker text from `blocker_reason` ({zh,en} of {label,detail} or a string). */
export function formatBlocker(b: unknown, lang: Lang): string | null {
	if (!b) return null;
	if (typeof b === 'string') return b;
	if (typeof b === 'object') {
		const obj = b as Record<string, unknown>;
		if (obj[lang]) return formatBlocker(obj[lang], lang);
		const label = typeof obj.label === 'string' ? obj.label : '';
		const detail = typeof obj.detail === 'string' ? obj.detail : '';
		if (label && detail) return `${label} · ${detail}`;
		return detail || label || null;
	}
	return null;
}

/** Strip inline markdown backticks (e.g. for `<meta name="description">`). */
export function stripBackticks(text: string): string {
	return text.replace(/`/g, '').replace(/\s+/g, ' ').trim();
}

/**
 * Smart prose clipper: breaks on punctuation or word boundaries, never leaves unbalanced
 * markdown backticks, and trims dangling separators before appending an ellipsis.
 */
export function clipProse(text: string, max: number): string {
	const flat = text.replace(/\s+/g, ' ').trim();
	if (!flat) return '';
	if (flat.length <= max) {
		const ticks = (flat.match(/`/g) ?? []).length;
		return ticks % 2 === 1 ? flat.replace(/`([^`]*)$/, '$1') : flat;
	}

	let cut = flat.slice(0, Math.max(1, max - 1));
	const minCut = Math.floor(max * 0.45);

	// Prefer breaking after CJK sentence/clause punctuation or ASCII whitespace/punctuation.
	let breakAt = -1;
	for (let i = cut.length - 1; i >= minCut; i--) {
		const ch = cut[i];
		if (ch === '。' || ch === '！' || ch === '？' || ch === '；') {
			breakAt = i + 1;
			break;
		}
	}
	if (breakAt === -1) {
		for (let i = cut.length - 1; i >= minCut; i--) {
			const ch = cut[i];
			if (ch === ' ' || ch === '，' || ch === '、' || ch === ',' || ch === ';' || ch === '·') {
				breakAt = i;
				break;
			}
			if (ch === '.' && (i === cut.length - 1 || cut[i + 1] === ' ')) {
				breakAt = i + 1;
				break;
			}
		}
	}
	if (breakAt > 0) {
		cut = cut.slice(0, breakAt);
	}

	// Never leave an unclosed markdown inline-code span.
	const tickCount = (cut.match(/`/g) ?? []).length;
	if (tickCount % 2 === 1) {
		const lastTick = cut.lastIndexOf('`');
		if (lastTick >= 0) {
			cut = cut.slice(0, lastTick);
		}
	}

	cut = cut.replace(/[\s·—\-–,，、:：;；/(（]+$/, '').trimEnd();
	if (!cut) {
		cut = flat.slice(0, Math.max(1, max - 1)).replace(/`/g, '').trimEnd();
	}
	return `${cut}…`;
}

/** Highlight `{placeholder}` spans as `.qa-ph` pills without interpreting HTML. */
export function HighlightedTemplate({ text, className = 'qa-pre' }: { text: string; className?: string }) {
	const parts = text.split(/(\{[A-Za-z_][A-Za-z0-9_.-]*\})/g);
	return createElement(
		'pre',
		{ className },
		createElement(
			'code',
			null,
			...parts.map((part, i) =>
				/^\{[A-Za-z_][A-Za-z0-9_.-]*\}$/.test(part)
					? createElement('span', { key: i, className: 'qa-ph' }, `⟨${part.slice(1, -1)}⟩`)
					: createElement(Fragment, { key: i }, part),
			),
		),
	);
}

const TAG_LABELS: Record<string, { zh: string; en: string }> = {
	grader_fidelity: { zh: '评分器保真度', en: 'Grader fidelity' },
	answer_extraction: { zh: '答案抽取', en: 'Answer extraction' },
	answer_extractor: { zh: '答案抽取器', en: 'Answer extractor' },
	upstream_defect: { zh: '上游题目缺陷', en: 'Upstream defect' },
	ground_truth_defect: { zh: '参考答案缺陷', en: 'Ground-truth defect' },
	ground_truth_ambiguity: { zh: '答案歧义', en: 'Ground-truth ambiguity' },
	prompt_alignment: { zh: '提示词对齐', en: 'Prompt alignment' },
	prompt_formatting: { zh: '提示格式', en: 'Prompt formatting' },
	environment_setup: { zh: '环境配置', en: 'Environment setup' },
	container_runtime: { zh: '容器运行态', en: 'Container runtime' },
	container_isolation: { zh: '容器隔离', en: 'Container isolation' },
	timeout_budget: { zh: '超时预算', en: 'Timeout budget' },
	judge_calibration: { zh: '裁判校准', en: 'Judge calibration' },
	judge_prompt: { zh: '裁判提示词', en: 'Judge prompt' },
	dataset_parsing: { zh: '数据解析', en: 'Dataset parsing' },
	dataset_hygiene: { zh: '数据清洗', en: 'Dataset hygiene' },
	schema_mapping: { zh: '字段映射', en: 'Schema mapping' },
	scoring_logic: { zh: '判分逻辑', en: 'Scoring logic' },
	regex_extraction: { zh: '正则抽取', en: 'Regex extraction' },
	excluded: { zh: '已排除', en: 'excluded' },
	regraded: { zh: '已重评', en: 'regraded' },
	fixed: { zh: '已修复', en: 'fixed' },
	capability: { zh: '模型能力不足', en: 'Capability gap' },
	task_defect: { zh: '题目缺陷', en: 'Task defect' },
	infra_error: { zh: '环境异常', en: 'Infra error' },
};

/** Humanize raw `snake_case` category/disposition tags for display while keeping raw code in tooltips. */
export function humanizeTag(raw: string | null | undefined, lang: Lang): string {
	if (!raw) return '—';
	const key = raw.trim().toLowerCase();
	const mapped = TAG_LABELS[key];
	if (mapped) return mapped[lang];
	if (!raw.includes('_') && !raw.includes('-')) return raw;
	const words = raw.replace(/[_-]+/g, ' ').trim();
	return words ? words.charAt(0).toUpperCase() + words.slice(1) : raw;
}
