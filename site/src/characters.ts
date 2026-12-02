// Community AI-gijinka portraits used as contextual editorial accents and interactive
// frontier-panel dossiers across DynBench. All are ZipZipPipe's 《AI娘化》 originals
// (Pixiv 148186519), taken from shuaizenge/ai-girls at commit dcd69f5f4f2dff1a9c0031e82deb49e0fe949c76,
// downscaled with transparent background and saved as WebP.
// Licensing per image is listed on the credits page (project/credits.mdx);
// keep this list and that page in sync.

export type Character = {
	id: string;
	name: string;
	/** Page of the Pixiv artwork, 1-based. */
	page: number;
	/** First 12 hex digits of the original file's SHA-256. */
	sha256: string;
	/** Restrained signature hue used for subtle dots & framing accents. */
	accent: string;
	look: string;
	lookEn: string;
};

// Alphabetical, so the order says nothing about any model's ranking.
export const characters: Character[] = [
	{ id: 'claude', name: 'Claude', page: 3, sha256: '6fb3d6568ccd', accent: '#d98a5b', look: '橙色长发、手持书本，奶白长裙', lookEn: 'Long amber hair, holding a book, cream gown' },
	{ id: 'deepseek', name: 'DeepSeek', page: 1, sha256: '73264faff351', accent: '#4d76cf', look: '藏青女仆装，鲸鱼尾', lookEn: 'Navy maid dress with a whale tail' },
	{ id: 'gemini', name: 'Gemini', page: 5, sha256: '1353cf80c62b', accent: '#8b6cd9', look: '紫色猫耳', lookEn: 'Violet cat ears' },
	{ id: 'glm', name: 'GLM', page: 7, sha256: 'b15ddcb0cc93', accent: '#627289', look: '黑白狐狸', lookEn: 'Monochrome fox motif' },
	{ id: 'gpt', name: 'GPT', page: 4, sha256: 'c47948cd25ef', accent: '#5697a8', look: '白色龙角', lookEn: 'White dragon horns' },
	{ id: 'grok', name: 'Grok', page: 8, sha256: 'a5a4b4c95f90', accent: '#c58f49', look: '金发哥特，X 形斧', lookEn: 'Blonde gothic attire with an X-shaped axe' },
	{ id: 'kimi', name: 'Kimi', page: 6, sha256: '14eb96127c1c', accent: '#5c7ec2', look: '银发、藏青', lookEn: 'Silver hair in navy attire' },
	{ id: 'qwen', name: 'Qwen', page: 13, sha256: '3dfe6fafc053', accent: '#5688cc', look: '蓝色，手持折扇', lookEn: 'Azure gown, holding a folding fan' },
];

export const portrait = (id: string, base = import.meta.env.BASE_URL) =>
	`${base.replace(/\/$/, '')}/characters/${id}.webp`;
