import { defineRouteMiddleware, type StarlightRouteData } from '@astrojs/starlight/route-data';

// The sidebar's first group links to the site's own pages (home, leaderboard, status), which are not
// Starlight pages, so Starlight does not localize them. On English docs pages, point them at /en/.
const BASE = import.meta.env.BASE_URL.replace(/\/?$/, '/');
const SITE_PAGES = ['', 'leaderboard/', 'benchmarks/', 'console/'];

type Entry = StarlightRouteData['sidebar'][number];

function localize(entries: Entry[], prefix: string) {
	for (const entry of entries) {
		if (entry.type === 'group') localize(entry.entries, prefix);
		else {
			const path = entry.href.startsWith(BASE) ? entry.href.slice(BASE.length) : entry.href.replace(/^\//, '');
			if (SITE_PAGES.includes(path)) entry.href = `${BASE}${prefix}${path}`;
		}
	}
}

export const onRequest = defineRouteMiddleware((context) => {
	const route = context.locals.starlightRoute;
	if (route.locale === 'en') localize(route.sidebar, 'en/');
});
