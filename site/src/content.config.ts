import { defineCollection } from 'astro:content';
import { docsLoader, i18nLoader } from '@astrojs/starlight/loaders';
import { docsSchema, i18nSchema } from '@astrojs/starlight/schema';

export const collections = {
	docs: defineCollection({ loader: docsLoader(), schema: docsSchema() }),
	// Starlight UI strings per locale (src/content/i18n/<lang>.json), e.g. the notice on untranslated pages.
	i18n: defineCollection({ loader: i18nLoader(), schema: i18nSchema() }),
};
