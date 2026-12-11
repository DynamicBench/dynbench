// Compact single-line capability/layer badge strip for `/benchmarks/<id>/`.
// Shows ONLY the layers activated by this benchmark (zero verbose 6-layer tutorials),
// with a subtle link to `/arch/interfaces/` for readers who want the architecture guide.
import { ui, type Lang } from '../../i18n/ui';
import { link } from '../data';
import type { RecipeSlot } from '../dataClient';

export function RecipeSection({ slots, lang, loading }: { slots: RecipeSlot[] | null; lang: Lang; loading: boolean }) {
	const b = ui[lang].bench;
	if (loading || !slots || slots.length === 0) return null;

	const activeSlots = slots.filter((s) => s.active);
	if (activeSlots.length === 0) return null;

	return (
		<div className="bd-cap-strip" id="recipe" role="region" aria-label={b.activeLayersLabel}>
			<div className="bd-cap-pills">
				<span className="bd-cap-label">{b.activeLayersLabel}</span>
				{activeSlots.map((s) => {
					const adaptersTip = s.adapters.map((a) => `${a.name} (${a.contract})`).join(' · ');
					const primaryAdapter = s.adapters[0]?.name;
					return (
						<span
							key={s.id}
							className="bd-cap-pill"
							style={{ ['--layer' as string]: `var(--db-layer-${s.id}, var(--db-primary))` }}
							title={adaptersTip || s.hook_point}
						>
							<i className="bd-cap-dot" aria-hidden="true" />
							<span className="bd-cap-name">{s.title}</span>
							{primaryAdapter && <span className="bd-cap-adapter">{primaryAdapter}</span>}
						</span>
					);
				})}
			</div>
			<a className="bd-cap-link" href={link('arch/interfaces/', lang)}>
				{b.archGuideLink}
			</a>
		</div>
	);
}
