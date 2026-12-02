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
	入门与上手: 'Getting Started', 文档总览与架构导航: 'Docs Overview & Map', 快速开始: 'Quickstart', 安装与命令速查: 'Install & CLI Reference',
	评测框架与架构: 'Core Architecture', 六层注入接口与扩展规范: '6-Layer Injection Spec',
	数据与任务层: 'Data & Tasks', 声明式组合题型与资产注入: 'Composable Tasks & Assets', 按需数据下载与缓存管理: 'On-Demand Data & Cache',
	'执行与 Harness 层': 'Execution & Harnesses', 'Harness 注入协议与评测方法': 'Harness Protocol & Eval Methods', 算子优化评测与沙箱: 'Kernel Optimization Sandbox',
	跨平台环境与隔离: 'Platforms & Isolation', 统一桌面平台: 'Unified Desktop Platform', 跨平台验收边界: 'Cross-Platform Limits', 轻量环境档位与等价门禁: 'Lite Profiles & Equivalence', 受限网络与隔离构建: 'Restricted Network & Isolation',
	数据边界与控制台: 'Privacy & Console', 站点数据契约与公私配置边界: 'Data Contract & Privacy Boundary', 本地控制台: 'Local Console',
	'标准流程 · SOP': 'Workflows & SOPs',
	基准接入与维护: 'Onboarding & Maintenance', '全链路自维护 SOP': 'Lifecycle SOP', '基准接入 SOP': 'Onboarding SOP', '接入 Benchmark 开发参考': 'Adding Benchmarks Reference', 自动接入流水线: 'Intake Pipeline',
	'验收与 SOTA-Fail': 'Verification & SOTA-Fail', '三阶段验收 SOP': 'Verification SOP', 'SOTA-Fail 与帕累托构建 SOP': 'SOTA-Fail & Pareto SOP',
	'Agent 协作扩展': 'Agent Collaboration', '让 Agent 来扩展': 'Contributing & Agents', 'Agent 自动化操作手册': 'AGENTS.md CLI/MCP Guide',
	动态榜单体系: 'Dynamic Tracks', 榜单总览: 'Tracks Overview', 提交与验证等级: 'Submissions & Levels', '内部校准集 · Control': 'Internal Calibration · Control',
	清单与项目记录: 'Catalog & Records',
	接入清单: 'Catalogs & Inventories', '已接入的 Benchmark': 'Onboarded Catalog', 认证记录明细: 'Certify Records', 'Benchmark 清单': 'Benchmarks', 'Harness 清单': 'Harnesses', 环境与镜像: 'Environments & Images',
	实测与版本记录: 'Results & Releases', 实测记录: 'Acceptance Runs', 'MMLU-Pro 历史错题': 'MMLU-Pro History',
	已验证功能状态: 'Implementation Status', 公开基准调研参考: 'Benchmark Survey', 更新日志: 'Changelog', 形象来源与署名: 'Portrait Credits',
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

const siteUrl = (process.env.SITE_URL || 'https://dynbench-site.vercel.app').replace(/\/+$/, '');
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
				group('入门与上手', [
					page('文档总览与架构导航', 'start/vision'),
					page('快速开始', 'start/quickstart'),
					page('安装与命令速查', 'start/overview'),
				]),
				group('评测框架与架构', [
					page('六层注入接口与扩展规范', 'arch/interfaces'),
					group('数据与任务层', [
						page('声明式组合题型与资产注入', 'arch/composable-tasks'),
						page('按需数据下载与缓存管理', 'arch/on-demand-data'),
					]),
					group('执行与 Harness 层', [
						page('Harness 注入协议与评测方法', 'arch/harnesses'),
						page('算子优化评测与沙箱', 'arch/kernel-opt'),
					]),
					group('跨平台环境与隔离', [
						page('统一桌面平台', 'platform/desktop'),
						page('跨平台验收边界', 'platform/cross-platform'),
						page('轻量环境档位与等价门禁', 'arch/lite-environments'),
						page('受限网络与隔离构建', 'platform/network'),
					], true),
					group('数据边界与控制台', [
						page('站点数据契约与公私配置边界', 'arch/site-data-contract'),
						page('本地控制台', 'arch/console'),
					], true),
				]),
				group('标准流程 · SOP', [
					group('基准接入与维护', [
						page('全链路自维护 SOP', 'arch/lifecycle-sop'),
						page('基准接入 SOP', 'arch/onboarding-sop'),
						page('接入 Benchmark 开发参考', 'arch/adding-benchmarks'),
						page('自动接入流水线', 'arch/intake'),
					]),
					group('验收与 SOTA-Fail', [
						page('三阶段验收 SOP', 'arch/verification-sop'),
						page('SOTA-Fail 与帕累托构建 SOP', 'arch/sota-fail-sop'),
					]),
					group('Agent 协作扩展', [
						page('让 Agent 来扩展', 'contribute/agent-native'),
						page('Agent 自动化操作手册', 'contribute/agents-guide'),
					], true),
				]),
				group('动态榜单体系', [
					page('榜单总览', 'tracks'),
					...inventory.pipeline.releases
						.filter((r) => r.id !== 'control' && r.scope !== 'internal')
						.map((r) => page(r.track, r.page)),
					page('提交与验证等级', 'tracks/submissions'),
					page('内部校准集 · Control', 'tracks/control'),
				], true),
				group('清单与项目记录', [
					group('接入清单', [
						page('已接入的 Benchmark', 'arch/catalog'),
						page('认证记录明细', 'arch/status'),
						page('Benchmark 清单', 'inventory/benchmarks'),
						page('Harness 清单', 'inventory/harnesses'),
						page('环境与镜像', 'inventory/environments'),
					], true),
					group('实测与版本记录', [
						...inventory.goals.map((g) => page(g.title, `goals/${g.id}`)),
						page('实测记录', 'results/acceptance'),
						page('MMLU-Pro 历史错题', 'results/history'),
						page('已验证功能状态', 'roadmap/status'),
						page('公开基准调研参考', 'roadmap/survey'),
						page('更新日志', 'roadmap/changelog'),
						page('形象来源与署名', 'project/credits'),
					], true),
				], true),
			],
		}),
	],
});
