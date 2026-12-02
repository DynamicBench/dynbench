import { ui, type Lang } from '../i18n/ui';
import { link } from './data';
import type { OverviewFeed } from './dataClient';
import { ArrowRightIcon } from './Icons';

function SotaFailVisual({ lang }: { lang: Lang }) {
	return (
		<svg viewBox="0 0 480 104" className="track-svg" aria-hidden="true">
			<g fill="none" strokeLinecap="round">
				<path d="M 16 18 C 125 18, 195 36, 290 48" stroke="var(--db-n4)" strokeWidth={1.6} />
				<path d="M 16 34 C 125 34, 195 42, 290 50" stroke="var(--db-n4)" strokeWidth={1.6} />
				<path d="M 16 50 L 290 50" stroke="var(--db-primary)" strokeWidth={2.2} />
				<path d="M 16 66 C 125 66, 195 58, 290 52" stroke="var(--db-n4)" strokeWidth={1.6} />
				<path d="M 16 82 C 125 82, 195 64, 290 54" stroke="var(--db-n4)" strokeWidth={1.6} />
			</g>
			<line x1={148} y1={14} x2={148} y2={84} stroke="var(--db-line)" strokeWidth={1.3} strokeDasharray="3 3" />
			<line x1={226} y1={22} x2={226} y2={76} stroke="var(--db-line)" strokeWidth={1.3} strokeDasharray="3 3" />
			<text x={148} y={98} textAnchor="middle" fontSize="10" fontWeight="600" fill="var(--db-muted)">
				{lang === 'zh' ? '冻结面板初筛' : 'Panel filter'}
			</text>
			<text x={226} y={98} textAnchor="middle" fontSize="10" fontWeight="600" fill="var(--db-muted)">
				{lang === 'zh' ? '0% 全错残余' : '0% residual'}
			</text>
			<g transform="translate(308, 28)">
				<rect x={0} y={0} width={18} height={18} rx={4} fill="var(--db-primary)" />
				<rect x={24} y={0} width={18} height={18} rx={4} fill="var(--db-primary)" opacity={0.82} />
				<rect x={48} y={0} width={18} height={18} rx={4} fill="var(--db-status-amber)" />
				<rect x={72} y={0} width={18} height={18} rx={4} fill="var(--db-status-green)" />
				<rect x={0} y={24} width={18} height={18} rx={4} fill="var(--db-n4)" />
				<rect x={24} y={24} width={18} height={18} rx={4} fill="var(--db-primary)" opacity={0.75} />
				<rect x={48} y={24} width={18} height={18} rx={4} fill="var(--db-n4)" />
				<rect x={72} y={24} width={18} height={18} rx={4} fill="var(--db-status-green)" opacity={0.88} />
			</g>
			<text x={354} y={98} textAnchor="middle" fontSize="10" fontWeight="650" fill="var(--db-primary)">
				{lang === 'zh' ? '周刊硬题快照' : 'Weekly snapshot'}
			</text>
		</svg>
	);
}

function EvolvingVisual({ lang }: { lang: Lang }) {
	return (
		<svg viewBox="0 0 480 104" className="track-svg" aria-hidden="true">
			{/* Soft shaded pre-breakthrough zone + monthly timeline ticks */}
			<rect x={20} y={54} width={212} height={24} rx={5} fill="var(--db-n3)" opacity={0.35} />
			{[66, 150, 224, 336, 416].map((tx) => (
				<line key={tx} x1={tx} y1={14} x2={tx} y2={82} stroke="var(--db-rule)" strokeWidth={1} strokeDasharray="2 4" />
			))}
			<line x1={20} y1={70} x2={460} y2={70} stroke="var(--db-rule)" strokeWidth={1.2} />
			<line x1={20} y1={28} x2={460} y2={28} stroke="var(--db-rule)" strokeWidth={1} strokeDasharray="3 4" />
			<path
				d="M 32 70 L 142 70 L 222 70 C 262 70, 276 28, 316 28 L 434 28"
				fill="none"
				stroke="var(--db-teal)"
				strokeWidth={2.5}
				strokeLinecap="round"
			/>
			<circle cx={66} cy={70} r={5} fill="var(--db-n4)" />
			<circle cx={150} cy={70} r={5} fill="var(--db-n4)" />
			<circle cx={224} cy={70} r={5.5} fill="var(--db-status-amber)" />
			{/* Twin verified breakthrough nodes with soft halo */}
			<circle cx={336} cy={28} r={10} fill="var(--db-status-green)" opacity={0.14} />
			<circle cx={336} cy={28} r={5.5} fill="var(--db-status-green)" />
			<circle cx={416} cy={28} r={10} fill="var(--db-status-green)" opacity={0.14} />
			<circle cx={416} cy={28} r={5.5} fill="var(--db-status-green)" />
			<text x={118} y={97} textAnchor="middle" fontSize="10" fontWeight="600" fill="var(--db-muted)">
				{lang === 'zh' ? '上期同协议失败基线' : 'Failed baseline'}
			</text>
			<text x={376} y={97} textAnchor="middle" fontSize="10" fontWeight="650" fill="var(--db-status-green)">
				{lang === 'zh' ? '两次独立复测通过' : '2x independent pass'}
			</text>
		</svg>
	);
}

export function Tracks({ summary }: { summary: OverviewFeed }) {
	const lang = summary.lang;
	const t = ui[lang];
	const sota = summary.releases.find((r) => r.id === 'sota-fail');
	const evolving = summary.releases.find((r) => r.id === 'evolving');

	return (
		<section className="ed-section" aria-labelledby="tracks-title">
			<div className="ed-head-row">
				<div>
					<span className="db-eyebrow">{lang === 'zh' ? '动态榜单' : 'Dynamic Tracks'}</span>
					<h2 id="tracks-title" className="ed-h2">
						{lang === 'zh' ? '两条公开榜单，持续追踪前沿边界' : 'Two public tracks charting the frontier'}
					</h2>
					<p className="ed-lead">{t.home.tracksSub}</p>
				</div>
				<a className="ed-more-link" href={link('leaderboard/', lang)}>
					<span>{t.home.tracksOpenLb}</span>
					<ArrowRightIcon size={14} />
				</a>
			</div>

			<div className="tracks-split">
				<a className="track-editorial" href={link('leaderboard/?collection=sota-fail', lang)}>
					<SotaFailVisual lang={lang} />
					<div className="track-meta">{t.home.tracksSotaMeta}</div>
					<h3 className="track-name">SOTA-Fail</h3>
					<p className="track-body">
						{lang === 'zh'
							? sota?.rule
								? sota.rule.endsWith('。')
									? sota.rule
									: `${sota.rule}。`
								: ''
							: sota?.rule || ''}
					</p>
					<span className="track-cta">
						<span>{lang === 'zh' ? '进入 SOTA-Fail 榜单' : 'Explore SOTA-Fail'}</span>
						<ArrowRightIcon size={14} />
					</span>
				</a>

				<a className="track-editorial" href={link('leaderboard/?collection=evolving', lang)}>
					<EvolvingVisual lang={lang} />
					<div className="track-meta">{t.home.tracksEvMeta}</div>
					<h3 className="track-name">Evolving</h3>
					<p className="track-body">
						{lang === 'zh'
							? '同一道题在同一协议下，由上期充分失败转为本期独立复测通过，按月冻结比较序列。'
							: evolving?.rule || ''}
					</p>
					<span className="track-cta">
						<span>{lang === 'zh' ? '进入 Evolving 榜单' : 'Explore Evolving'}</span>
						<ArrowRightIcon size={14} />
					</span>
				</a>
			</div>
		</section>
	);
}
