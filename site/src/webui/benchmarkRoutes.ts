// Build-time only (imported from .astro pages): the route list of `/benchmarks/<id>/` and the < 1 KB
// page-head data each detail page server-renders (header + lifecycle rail + <meta>). Everything below the
// header is loaded by the client island from `benchmarks/<id>.json` (or `/api/benchmarks/<id>` live).
import { existsSync, readFileSync } from 'node:fs';
import { join, resolve } from 'node:path';
import type { Lang } from '../i18n/ui';
import { headFromDetail } from './benchmark/head';
import type { BenchmarkDetailFeed, BenchmarkDetailFeedV2, BenchmarkHead } from './dataClient';

/** Family ids are already validated by `site_sync._validate_route_ids`; re-checked so a bad id never becomes a path. */
const ID_RE = /^[a-z0-9][a-z0-9._-]*$/;
/** Names that collide with `/api/benchmarks/index` or reserved shells. */
const RESERVED = new Set(['index', '_', 'pipeline']);

let dataDirCache: string | null = null;
/** `site/public/data/` whether the build runs from `site/` (npm --prefix site) or from the repository root. */
function dataDir(): string {
	if (dataDirCache) return dataDirCache;
	const candidates = [resolve(process.cwd(), 'public/data'), resolve(process.cwd(), 'site/public/data')];
	const found = candidates.find((dir) => existsSync(join(dir, 'manifest.json')));
	if (!found) throw new Error('benchmarkRoutes: site/public/data/manifest.json not found, run scripts/site/site_sync.py first');
	dataDirCache = found;
	return found;
}

function readJson<T>(rel: string): T {
	return JSON.parse(readFileSync(join(dataDir(), rel), 'utf-8')) as T;
}

export function benchmarkIds(): string[] {
	const index = readJson<{ items: { id: string }[] }>('benchmarks-index.zh.json');
	return index.items.map((it) => it.id).filter((id) => ID_RE.test(id) && !RESERVED.has(id));
}

export function benchmarkStaticPaths() {
	return benchmarkIds().map((id) => ({ params: { id }, props: { id } }));
}

let sotaCache: boolean | null = null;
function sotaPublished(): boolean {
	if (sotaCache === null) {
		const manifest = readJson<{ counts?: { sota_published?: boolean } }>('manifest.json');
		sotaCache = Boolean(manifest.counts?.sota_published);
	}
	return sotaCache;
}

/** Page-head data for one family in one language, read from detail v2 (v1 payloads degrade to nulls). */
export function benchmarkHead(id: string, lang: Lang): BenchmarkHead {
	const detail = readJson<BenchmarkDetailFeed & Partial<BenchmarkDetailFeedV2>>(`benchmarks/${id}.json`);
	return headFromDetail(id, detail, lang, sotaPublished());
}
