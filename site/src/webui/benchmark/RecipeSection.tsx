import { ui, type Lang } from '../../i18n/ui';
import { link } from '../data';
import type { RecipeSlot } from '../dataClient';
import { MiniSignatureRail } from '../SignatureRail';

/** Six-layer injection recipe: the large mini rail plus one row per canonical layer (D1 naming). */
export function RecipeSection({ slots, lang, loading }: { slots: RecipeSlot[] | null; lang: Lang; loading: boolean }) {
	const b = ui[lang].bench;
	return (
		<section className="bd-section" id="recipe" aria-labelledby="bd-recipe-title">
			<div className="bd-section-head">
				<div>
					<h2 id="bd-recipe-title" className="viz-title">
						{b.recipeTitle}
					</h2>
					<p className="viz-sub">{b.recipeSub}</p>
				</div>
			</div>
			{loading ? (
				<p className="tonal-muted">{b.loading}</p>
			) : slots && slots.length > 0 ? (
				<>
					<MiniSignatureRail slots={slots} lang={lang} size="lg" />
					<ul className="bd-slots">
						{slots.map((s) => (
							<li key={s.id} className={`bd-slot${s.active ? '' : ' inactive'}`} style={{ ['--layer' as string]: `var(--db-layer-${s.id}, var(--db-primary))` }}>
								<span className="bd-slot-step">{s.step}</span>
								<div className="bd-slot-body">
									<div className="bd-slot-top">
										<a className="bd-slot-title" href={link(s.doc_slug, lang)}>
											{s.title}
										</a>
										<code className="bd-slot-hook">{s.hook_point}</code>
									</div>
									{s.active && s.adapters.length > 0 ? (
										s.adapters.map((a) => (
											<div key={a.id} className="bd-adapter">
												<strong>{a.name}</strong>
												<code>{a.contract}</code>
												{a.summary && <p>{a.summary}</p>}
											</div>
										))
									) : (
										<p className="bd-slot-unused">{b.layerUnused}</p>
									)}
								</div>
							</li>
						))}
					</ul>
				</>
			) : (
				<p className="tonal-muted">{b.recipeEmpty}</p>
			)}
		</section>
	);
}
