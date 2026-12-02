import { link } from './data';
import type { DataMode, OverviewFeed } from './dataClient';
import { ArrowRightIcon } from './Icons';
import { SignatureRail } from './SignatureRail';

export function Hero({ summary }: { summary: OverviewFeed; mode: DataMode }) {
	const lang = summary.lang;

	return (
		<section className="db-hero-stage" aria-labelledby="hero-title">
			<div className="hero-top">
				<h1 id="hero-title" className="hero-display">
					{lang === 'zh' ? (
						<>
							持续追踪 <span className="hero-accent">SOTA-Fail</span>，统一<span style={{ whiteSpace: 'nowrap' }}>前沿评测</span>
						</>
					) : (
						<>
							Track <span className="hero-accent">SOTA-Fail</span>, unify frontier evals
						</>
					)}
				</h1>
				<p className="hero-sub">
					{lang === 'zh'
						? 'DynBench 致力于长期维护一套稳定、可复现的前沿评测流水线：将多样化任务类型统一归纳进六层可插拔注入架构，按需拉取数据与底座镜像，持续筛出并追踪 SOTA-Fail 与 Evolving 动态能力边界。'
						: 'DynBench maintains one stable, reproducible frontier evaluation pipeline: unifying diverse task archetypes into a six-layer pluggable injection flow, pulling datasets and base layers on demand, and tracking SOTA-Fail and Evolving breakthroughs.'}
				</p>
				<div className="hero-actions">
					<a className="db-btn db-btn-primary" href={link('leaderboard/', lang)}>
						<span>{lang === 'zh' ? '查看动态榜单' : 'Explore Leaderboard'}</span>
						<ArrowRightIcon size={15} />
					</a>
					<a className="db-btn db-btn-plain" href={link('benchmarks/', lang)}>
						{lang === 'zh' ? '浏览基准接入矩阵' : 'Browse Status Matrix'}
					</a>
					<a className="hero-doc-link" href={link('start/vision/', lang)}>
						<span>{lang === 'zh' ? '架构与流程图' : 'Architecture & Flowcharts'}</span>
						<ArrowRightIcon size={14} />
					</a>
				</div>
			</div>

			{/* Full-Width Animated 6-Layer Signature Rail with Archetype Switching & Peeking Chibi */}
			<div className="hero-signature">
				<SignatureRail summary={summary} interactive />
			</div>
		</section>
	);
}
