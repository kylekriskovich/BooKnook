<script lang="ts">
	import type { components } from '$lib/api/schema';

	type Day = components['schemas']['BookDayOut'];
	type Edition = components['schemas']['EditionShareOut'];

	// Pages read so far (line), pages per day by edition (bars), and a dashed line to the
	// projected finish at the reader's pace. All from the reading ledger.
	let {
		days,
		editions,
		length,
		projectedFinish,
		today
	}: {
		days: Day[];
		editions: Edition[];
		length: number | null | undefined;
		projectedFinish: string | null | undefined;
		today: string;
	} = $props();

	const W = 300;
	const LINE_H = 78;
	const BAR_TOP = 86;
	const BAR_H = 30;
	const COLORS: Record<string, string> = {
		ebook: 'var(--accent)',
		audiobook: '#d0a24c',
		physical: '#9b8ae0',
		estimated: 'var(--text-dim)'
	};
	const NAMES: Record<string, string> = { ebook: 'Ebook', audiobook: 'Audiobook', physical: 'Physical' };

	const DAY_MS = 86_400_000;
	const toTime = (d: string) => Date.parse(d + 'T00:00:00Z');

	// Later days that only added time (e.g. reopening a finished book) would stretch the axis.
	const shown = $derived.by(() => {
		let last = -1;
		days.forEach((d, i) => d.pages > 0 && (last = i));
		return days.slice(0, last + 1);
	});
	const total = $derived(shown.reduce((sum, d) => sum + d.pages, 0));
	const start = $derived(shown.length ? toTime(shown[0].date) : 0);
	const end = $derived(
		Math.max(
			shown.length ? toTime(shown[shown.length - 1].date) : 0,
			projectedFinish ? toTime(projectedFinish) : 0
		)
	);
	const span = $derived(Math.max(end - start, DAY_MS));
	const top = $derived(Math.max(length ?? 0, total, 1));
	const maxDay = $derived(Math.max(...shown.map((d) => d.pages), 1));
	const barW = $derived(Math.max(1, (W / (span / DAY_MS + 1)) * 0.8));

	const x = (t: number) => ((t - start) / span) * (W - barW);
	const y = (pages: number) => LINE_H - (pages / top) * LINE_H;

	const line = $derived.by(() => {
		let cumulative = 0;
		const points = shown.map((d) => {
			cumulative += d.pages;
			return `${x(toTime(d.date)) + barW},${y(cumulative)}`;
		});
		return [`0,${y(0)}`, ...points].join(' ');
	});

	const projection = $derived.by(() => {
		if (!projectedFinish || !length) return null;
		const from = Math.max(toTime(today), shown.length ? toTime(shown[shown.length - 1].date) : 0);
		return { x1: x(from) + barW, y1: y(total), x2: x(toTime(projectedFinish)) + barW, y2: y(length) };
	});

	function bars(d: Day) {
		const parts = d.estimated
			? [['estimated', d.pages]]
			: (['ebook', 'audiobook', 'physical'] as const).map((s) => [s, d[s] ?? 0]);
		let bottom = BAR_TOP + BAR_H;
		return parts
			.filter(([, pages]) => (pages as number) > 0)
			.map(([source, pages]) => {
				const h = ((pages as number) / maxDay) * BAR_H;
				bottom -= h;
				return { source: source as string, y: bottom, h };
			});
	}

	function label(date: string) {
		return new Date(toTime(date)).toLocaleDateString(undefined, { month: 'short', day: 'numeric', timeZone: 'UTC' });
	}

	function duration(seconds: number) {
		const h = Math.floor(seconds / 3600);
		const m = Math.round((seconds % 3600) / 60);
		return h ? `${h}h ${m}m` : `${m}m`;
	}
</script>

{#if total > 0}
	<svg class="reading-chart" viewBox="0 0 {W} {BAR_TOP + BAR_H}" role="img"
		aria-label="Pages read per day and in total">
		{#if length}
			<line x1="0" x2={W} y1={y(length)} y2={y(length)} class="reading-chart-goal" />
		{/if}
		{#each shown as d (d.date)}
			{#each bars(d) as bar (bar.source)}
				<rect x={x(toTime(d.date))} y={bar.y} width={barW} height={bar.h} fill={COLORS[bar.source]} />
			{/each}
		{/each}
		<polyline points={line} class="reading-chart-line" />
		{#if projection}
			<line {...projection} class="reading-chart-projection" />
		{/if}
	</svg>
	<div class="reading-chart-axis">
		<span>{label(shown[0].date)}</span>
		{#if projectedFinish}
			<span>Finish ~{label(projectedFinish)}</span>
		{:else}
			<span>{label(shown[shown.length - 1].date)}</span>
		{/if}
	</div>
{/if}

{#if editions.length}
	<div class="reading-chart-legend">
		{#each editions as e (e.source)}
			<div class="reading-chart-legend-row">
				<span class="reading-chart-dot" style:background={COLORS[e.source]}></span>
				<span class="reading-chart-name">{NAMES[e.source] ?? e.source}</span>
				<span class="reading-chart-value">
					{e.pages.toLocaleString()} pages{e.seconds ? ` · ${duration(e.seconds)}` : ''}
				</span>
			</div>
		{/each}
		{#if days.some((d) => d.estimated)}
			<div class="reading-chart-legend-row">
				<span class="reading-chart-dot" style:background={COLORS.estimated}></span>
				<span class="reading-chart-name">Spread over dates read</span>
			</div>
		{/if}
	</div>
{/if}

<style>
	.reading-chart {
		display: block;
		width: 100%;
		height: auto;
		overflow: visible;
	}
	.reading-chart-line {
		fill: none;
		stroke: var(--text);
		stroke-width: 1.5;
		stroke-linejoin: round;
	}
	.reading-chart-projection {
		stroke: var(--text-muted2);
		stroke-width: 1.2;
		stroke-dasharray: 3 3;
	}
	.reading-chart-goal {
		stroke: var(--border-soft);
		stroke-width: 1;
	}
	.reading-chart-axis {
		display: flex;
		justify-content: space-between;
		margin-top: 0.3rem;
		font: 0.75rem var(--mono);
		color: var(--text-dim);
	}
	.reading-chart-legend {
		margin-top: 0.8rem;
		display: grid;
		gap: 0.35rem;
		font-size: 0.85rem;
	}
	.reading-chart-legend-row {
		display: flex;
		align-items: center;
		gap: 0.5rem;
	}
	.reading-chart-dot {
		width: 10px;
		height: 10px;
		border-radius: 3px;
		flex: none;
	}
	.reading-chart-name {
		flex: 1;
	}
	.reading-chart-value {
		color: var(--text-muted2);
	}
</style>
