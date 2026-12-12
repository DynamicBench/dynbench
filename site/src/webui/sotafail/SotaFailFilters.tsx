import { ui, type Lang } from '../../i18n/ui';
import { SearchIcon } from '../Icons';

export interface FacetOption {
	id: string;
	label: string;
	n: number;
}

export interface SotaFilterState {
	status: string[];
	bench: string[];
	area: string[];
	mode: string[];
	lic: string[];
	q: string;
	sort: 'bench' | 'recent' | 'failed';
}

export type FacetKey = 'status' | 'bench' | 'area' | 'mode' | 'lic';

function FacetGroup({
	legend,
	options,
	selected,
	onToggle,
	name,
}: {
	legend: string;
	options: FacetOption[];
	selected: string[];
	onToggle: (id: string) => void;
	name: string;
}) {
	if (options.length === 0) return null;
	return (
		<fieldset className="sf-facet">
			<legend>{legend}</legend>
			<ul>
				{options.map((o) => {
					const on = selected.includes(o.id);
					const id = `sf-${name}-${o.id}`;
					return (
						<li key={o.id}>
							<input type="checkbox" id={id} checked={on} onChange={() => onToggle(o.id)} />
							<label htmlFor={id}>
								<span className="sf-facet-label">{o.label}</span>
								<span className="sf-facet-n">{o.n}</span>
							</label>
						</li>
					);
				})}
			</ul>
		</fieldset>
	);
}

/** Facet rail: sticky on desktop, a collapsible sheet on mobile (`open` is driven by the page toggle). */
export function SotaFailFilters({
	lang,
	state,
	facets,
	onToggle,
	onQuery,
	onClear,
	dirty,
	id,
}: {
	lang: Lang;
	state: SotaFilterState;
	facets: Record<FacetKey, FacetOption[]>;
	onToggle: (key: FacetKey, id: string) => void;
	onQuery: (q: string) => void;
	onClear: () => void;
	dirty: boolean;
	id: string;
}) {
	const s = ui[lang].sf;
	return (
		<div className="sf-filters" id={id}>
			<div className="ops-search-box sf-search">
				<SearchIcon size={14} />
				<input
					type="search"
					value={state.q}
					placeholder={s.searchPlaceholder}
					aria-label={s.searchLabel}
					onChange={(e) => onQuery(e.target.value)}
				/>
			</div>
			<FacetGroup legend={s.filterStatus} name="status" options={facets.status} selected={state.status} onToggle={(v) => onToggle('status', v)} />
			<FacetGroup legend={s.filterBench} name="bench" options={facets.bench} selected={state.bench} onToggle={(v) => onToggle('bench', v)} />
			<FacetGroup legend={s.filterArea} name="area" options={facets.area} selected={state.area} onToggle={(v) => onToggle('area', v)} />
			<FacetGroup legend={s.filterMode} name="mode" options={facets.mode} selected={state.mode} onToggle={(v) => onToggle('mode', v)} />
			<FacetGroup legend={s.filterLicense} name="lic" options={facets.lic} selected={state.lic} onToggle={(v) => onToggle('lic', v)} />
			{dirty && (
				<button type="button" className="sf-clear" onClick={onClear}>
					{s.clear}
				</button>
			)}
		</div>
	);
}
