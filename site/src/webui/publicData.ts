// Build-time only (imported from Starlight docs .astro components such as Goal.astro):
// reads generated site/src/data/public.json and public.en.json for static docs pages.
import zh from '../data/public.json';
import en from '../data/public.en.json';
import type { Lang } from '../i18n/ui';

export type PublicData = typeof zh;
export const publicData = (lang: Lang): PublicData => (lang === 'en' ? (en as PublicData) : zh);
