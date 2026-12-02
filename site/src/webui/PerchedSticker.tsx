import { portrait } from '../characters';

export type StickerId = 'claude' | 'deepseek' | 'gemini' | 'glm' | 'gpt' | 'grok' | 'kimi' | 'qwen';

/**
 * Poster-inspired perched anime corner accent.
 * Renders the upper bust of a transparent-background AI-gijinka illustration perched
 * flush on the top-right edge of a card header ribbon (or peeking cleanly along the footer),
 * strictly decorative (`aria-hidden="true"`, `pointer-events: none`) so it never blocks text.
 */
export function PerchedSticker({
	id,
	variant = 'ribbon',
	className = '',
}: {
	id: StickerId;
	variant?: 'ribbon' | 'footer';
	className?: string;
}) {
	return (
		<span className={`perched-sticker perched-${variant}${className ? ` ${className}` : ''}`} aria-hidden="true">
			<img src={portrait(id)} alt="" width={160} height={284} loading="lazy" decoding="async" />
		</span>
	);
}
