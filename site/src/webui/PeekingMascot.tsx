import { asset } from './data';

export type ChibiId = 'claude' | 'gpt' | 'gemini' | 'deepseek';

/**
 * AI-gijinka Q-version chibi peeking accent ("Q版小人双手扒着 block 边缘探头").
 * Transparent retina WebP (~25 KiB) whose hands overlap the top edge of a block or footer,
 * strictly decorative (`aria-hidden="true"`, `pointer-events: none`) so it never obscures content.
 */
export function PeekingMascot({
	id,
	size = 'md',
	align = 'right',
	className = '',
}: {
	id: ChibiId;
	size?: 'sm' | 'md' | 'lg';
	align?: 'right' | 'left' | 'inline';
	className?: string;
}) {
	return (
		<span
			className={`db-peek-chibi db-peek-${size} db-peek-${align}${className ? ` ${className}` : ''}`}
			aria-hidden="true"
		>
			<img
				src={asset(`mascots/peek-${id}.webp`)}
				alt=""
				width={140}
				height={136}
				loading="lazy"
				decoding="async"
			/>
		</span>
	);
}
