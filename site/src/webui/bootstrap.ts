// Build-time only (imported from .astro pages): builds the tiny (< 200 byte) bootstrap props
// passed into hydrated React pages so NO monolithic public.json is ever inlined into HTML.
import manifest from '../../public/data/manifest.json';
import type { Lang } from '../i18n/ui';
import type { PageBootstrap } from './dataClient';

export function pageBootstrap(lang: Lang, baseUrl: string): PageBootstrap {
	return {
		lang,
		baseUrl: baseUrl.endsWith('/') ? baseUrl : `${baseUrl}/`,
		repo: manifest.repo.url,
	};
}
