// @ts-check
import { defineConfig, passthroughImageService } from 'astro/config';
import starlight from '@astrojs/starlight';
import react from '@astrojs/react';
import { readFileSync } from 'node:fs';

// The goals, releases and repository URL come from the inventory, so adding a
// goal or a release there needs no edit here (scripts/site/site_sync.py checks the pages exist).
/** @param {string} path */
const json = (path) => JSON.parse(readFileSync(new URL(path, import.meta.url), 'utf-8'));
const inventory = json('../configs/inventory.json');
const { repo } = inventory;

const english = json('../configs/i18n/en.json').strings;
/** @type {Record<string, string>} */
const EN = {
	入门上手: 'Getting Started',
	文档总览与架构导航: 'Docs Overview & Map',
	快速开始: 'Quickstart',
	安装与命令速查: 'Install & CLI Reference',
	本地实时控制台: 'Local Console',
	更新日志: 'Changelog',
	架构与扩展: 'Architecture & Extensions',
	六层注入接口与扩展规范: '6-Layer Injection Spec',
	声明式组合题型与资产注入: 'Composable Tasks & Assets',
	按需数据下载与缓存管理: 'On-Demand Data & Cache',
	'Harness 注入协议与评测方法': 'Harness Protocol & Eval Methods',
	轻量环境档位与等价门禁: 'Lite Profiles & Equivalence',
	站点数据契约与公私配置边界: 'Data Contract & Privacy Boundary',
	评测与榜单: 'Evaluation & Tracks',
	榜单总览: 'Tracks Overview',
	'SOTA-Fail 与 Evolving 构建 SOP': 'SOTA-Fail & Evolving SOP',
	三阶段验收SOP: 'Verification SOP',
	'三阶段验收 SOP': 'Verification SOP',
	提交与验证等级: 'Submissions & Levels',
	'内部校准集 · Control': 'Internal Calibration · Control',
	'MMLU-Pro 历史错题': 'MMLU-Pro History',
	平台与贡献: 'Platforms & Contributing',
	'基准接入 SOP': 'Onboarding SOP',
	统一桌面平台: 'Unified Desktop Platform',
	受限网络与隔离构建: 'Restricted Network & Isolation',
	'让 Agent 来扩展': 'Contributing & Agents',
	'Agent 自动化操作手册': 'AGENTS.md CLI/MCP Guide',
	清册与项目目标: 'Catalogs & Goals',
	'已接入的 Benchmark': 'Onboarded Catalog',
	认证记录明细: 'Certify Records',
	'Harness 清单': 'Harnesses',
	环境与镜像: 'Environments & Images',
	形象来源与署名: 'Portrait Credits',
};
/** @param {string} label */
const en = (label) => {
	const value = EN[label] ?? english[label];
	return value ? { translations: { en: value } } : {};
};
/** @param {string} label @param {string} slug */
const page = (label, slug) => ({ label, slug, ...en(label) });
/** @param {string} label @param {any[]} items @param {boolean} [collapsed] */
const group = (label, items, collapsed = false) => ({ label, items, collapsed, ...en(label) });

const siteUrl = (process.env.SITE_URL || 'https://dynamicbench.vercel.app').replace(/\/+$/, '');
const rawBase = (process.env.SITE_BASE ?? '/DynBench').trim();
const siteBase = rawBase === '' || rawBase === '/' ? '/' : '/' + rawBase.replace(/^\/+|\/+$/g, '');

export default defineConfig({
	site: siteUrl,
	base: siteBase,
	trailingSlash: 'always',
	image: { service: passthroughImageService() },
	integrations: [
		react(),
		starlight({
			title: 'DynBench',
			description: '统一前沿评测注入架构，持续追踪 SOTA-Fail 与 Evolving 动态榜单。',
			logo: { src: './src/assets/logo.svg', alt: 'DynBench' },
			favicon: '/favicon.svg',
			defaultLocale: 'root',
			locales: { root: { label: '简体中文', lang: 'zh-CN' }, en: { label: 'English', lang: 'en' } },
			routeMiddleware: './src/routeData.ts',
			components: {
				Header: './src/components/StarlightHeader.astro',
				MarkdownContent: './src/components/StarlightMarkdownContent.astro',
			},
			social: [{ icon: 'github', label: 'GitHub', href: repo }],
			editLink: { baseUrl: `${repo}/edit/main/site/` },
			lastUpdated: false,
			customCss: ['./src/styles/theme.css'],
			sidebar: [
				group('入门上手', [
					page('文档总览与架构导航', 'start/vision'),
					page('快速开始', 'start/quickstart'),
					page('安装与命令速查', 'start/overview'),
					page('本地实时控制台', 'arch/console'),
					page('更新日志', 'roadmap/changelog'),
				]),
				group('架构与扩展', [
					page('六层注入接口与扩展规范', 'arch/interfaces'),
					page('声明式组合题型与资产注入', 'arch/composable-tasks'),
					page('按需数据下载与缓存管理', 'arch/on-demand-data'),
					page('Harness 注入协议与评测方法', 'arch/harnesses'),
					page('轻量环境档位与等价门禁', 'arch/lite-environments'),
					page('站点数据契约与公私配置边界', 'arch/site-data-contract'),
				]),
				group('评测与榜单', [
					page('榜单总览', 'tracks'),
					...inventory.pipeline.releases
						.filter((r) => r.id !== 'control' && r.scope !== 'internal')
						.map((r) => page(r.track, r.page)),
					page('SOTA-Fail 与 Evolving 构建 SOP', 'arch/sota-fail-sop'),
					page('三阶段验收 SOP', 'arch/verification-sop'),
					page('提交与验证等级', 'tracks/submissions'),
					page('内部校准集 · Control', 'tracks/control'),
					page('MMLU-Pro 历史错题', 'results/history'),
				]),
				group('平台与贡献', [
					page('基准接入 SOP', 'arch/onboarding-sop'),
					page('统一桌面平台', 'platform/desktop'),
					page('受限网络与隔离构建', 'platform/network'),
					page('让 Agent 来扩展', 'contribute/agent-native'),
					page('Agent 自动化操作手册', 'contribute/agents-guide'),
					group('清册与项目目标', [
						page('已接入的 Benchmark', 'arch/catalog'),
						page('认证记录明细', 'arch/status'),
						page('Harness 清单', 'inventory/harnesses'),
						page('环境与镜像', 'inventory/environments'),
						...inventory.goals.map((g) => page(g.title, `goals/${g.id}`)),
						page('形象来源与署名', 'project/credits'),
					], true),
				]),
			],
		}),
	],
});
