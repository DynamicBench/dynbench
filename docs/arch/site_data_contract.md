# WebUI Split Data Contract & GitHub Pages Workflow

DynBench's interactive WebUI pages (Homepage `/`, Onboarding Status `/benchmarks/`, Leaderboard `/leaderboard/`, and Console `/console/`, in both `zh` and `en`) load data dynamically from small, split JSON feeds rather than inlining monolithic `public.json` into Astro HTML at build time.

The **exact same JSON schemas** are produced by:
- **Static generator**: `scripts/site/site_sync.py` → `site/public/data/` (copied verbatim into `site/dist/data/` by Astro for GitHub Pages and `astro preview`)
- **Live server**: `dynbench console` (`src/dynbench/service/console.py`) → `/api/*` (live repository & `.local` state with `ETag` / `If-None-Match` HTTP 304 revalidation)

Both share `src/dynbench/benchmarks/feeds.py` (standard library only), guaranteeing schema parity.

## Split JSON Feeds

| Logical Feed | Static Path (`site/public/data/`) | Live Endpoint (`dynbench console`) | Schema | Purpose & Scale Budget |
|---|---|---|---|---|
| Manifest | `manifest.json` | `/api/manifest` | `dynbench-site-manifest/v1` | Discovery, headline counts, feed hashes (`?v=<sha256>`), `benchmarks_version`. Always `< 2 KB`. |
| Overview | `overview.{zh,en}.json` | `/api/site/overview?lang=zh\|en` | `dynbench-site-overview/v1` | Homepage KPIs, funnel, tracks, goals, diagrams, onboarded area chips, recent activity. |
| Benchmarks index | `benchmarks-index.{zh,en}.json` | `/api/benchmarks/index?lang=zh\|en` | `dynbench-benchmarks-index/v1` | Lightweight list of all onboarded + tracked benchmarks (`< 1 KB` per benchmark) for instant search, multi-facet filters, and pagination to 1,000+ benchmarks. |
| Benchmark detail | `benchmarks/<id>.json` | `/api/benchmarks/<id>` | `dynbench-benchmark-detail/v1` | Full per-benchmark detail (all catalog entries, certified records, `tested_models`, `reasons`, `upstream`, `plan`, localized `note: {zh, en}`, and live `workers`). Loaded lazily **only** when a user expands a row or opens a detail drawer. |
| Pass matrix | `matrix.json` | `/api/matrix` | `dynbench-matrix/v1` | Sparse `benchmark × model` pass counts (`coverage` from `results/coverage/summary.json`; `runs` populated from live journals in `dynbench console`). Loaded lazily on demand. |
| Leaderboard | `leaderboard.{zh,en}.json` | `/api/leaderboard?lang=zh\|en` | `dynbench-leaderboard/v1` | Published track snapshots, frozen panel, target size, candidate leads, and stage-E release checklist (`~1.3 KB`). |
| Plan | `plan.json` | `/api/plan` | `dynbench-plan/v1` | Parsed stages A–G from `docs/roadmap/product_plan.md` and checklist from `docs/roadmap/implementation_status.md`. |

## Unified Live vs. Static Loader (`site/src/webui/dataClient.ts`)

1. Every interactive `.astro` page (`Home.astro`, `Status.astro`, `Leaderboard.astro`, `Console.astro`) passes only a tiny bootstrap prop (`{ lang, baseUrl, repo }`, ~120 bytes) to its hydrated React root.
2. On mount, `detectDataSource(baseUrl)` probes `/api/manifest` (2.5 s timeout):
   - **Live mode** (`dynbench console`): `schema === "dynbench-site-manifest/v1"` and `mode === "live"`. The page fetches live `/api/*` endpoints with `If-None-Match` (`ETag`) conditional requests (returning `304 Not Modified` with empty body when unchanged) and polls every 5 seconds (`15s` when the tab is hidden).
   - **Static mode** (GitHub Pages / `astro preview`): fetches `${dataBase}manifest.json` with `cache: 'no-cache'`, then fetches only the page's required feed(s) with `?v=<sha256>` cache-busting so fresh data deployments invalidate browser caches immediately without rebuilding Astro HTML.
3. **External data base override**: static deployments can load live-updated feeds from a separate data branch or raw CDN by setting either:
   - `window.__DYNBENCH_DATA_BASE__ = "https://example.com/dynbench-data/"`, or
   - `<meta name="dynbench-data-base" content="https://example.com/dynbench-data/">`

## Enabling GitHub Pages & Decoupled Data Refreshes

### Enable GitHub Pages
`.github/workflows/pages.yml` builds `site/dist` and uploads the Pages artifact on pushes to `main` (and `workflow_dispatch`). Deployment is opt-in:
1. Open repository **Settings → Pages** and set **Source** to **GitHub Actions**.
2. Open **Settings → Secrets and variables → Actions → Variables** and set `PAGES_ENABLED=true`.
3. Optionally set secret `DYNBENCH_PRIVATE_NAMES` (comma-separated) for leak sanitization and checks.

### Refresh Data Feeds Without Rebuilding Astro
Because Astro pages do not inline benchmark data, data feeds can be regenerated independently:

```bash
python3 scripts/site/site_sync.py --data-only
python3 scripts/site/site_sync.py --leak-check site/public/data
```

`--data-only` regenerates only `site/public/data/` (`manifest.json`, `overview.{zh,en}.json`, `benchmarks-index.{zh,en}.json`, `benchmarks/*.json`, `matrix.json`, `leaderboard.{zh,en}.json`, `plan.json`) in under a second without touching `site/src/content/docs/` or `site/src/data/`. Publishing those JSON files (e.g., to a dedicated `gh-pages` `data/` directory or an external data branch pointed to by `dynbench-data-base`) updates every page on the next visit via `manifest.json`'s `sha256` hashes.
