/** A line of inventory text where `backticks` mark code, as in the markdown pages site_sync writes. */
export function Inline({ text }: { text: string }) {
	return <>{text.split('`').map((part, i) => (i % 2 ? <code key={i}>{part}</code> : part))}</>;
}
