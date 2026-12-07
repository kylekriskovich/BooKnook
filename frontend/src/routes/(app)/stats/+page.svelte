<script lang="ts">
	import { goto } from '$app/navigation';
	import StatTileGrid from '$lib/components/StatTileGrid.svelte';

	let { data } = $props();

	// years is newest first, so the first entry is the current year.
	const isCurrentYear = $derived(data.stats.year === data.stats.years[0]);

	function selectYear(event: Event) {
		goto(`/stats?year=${(event.currentTarget as HTMLSelectElement).value}`);
	}

	type Tab = 'overview' | 'averages' | 'highlights' | 'timeline' | 'formats' | 'habits';
	let tab = $state<Tab>('overview');
	// Icon-only until selected, when the label shows inside the pill.
	const tabs: { key: Tab; label: string; icon: string }[] = [
		{ key: 'overview', label: 'Overview', icon: 'M3 3h8v8H3zM13 3h8v8h-8zM3 13h8v8H3zM13 13h8v8h-8z' },
		{ key: 'averages', label: 'Averages', icon: 'M4 13h4v7H4zM10 8h4v12h-4zM16 3h4v17h-4z' },
		{
			key: 'highlights',
			label: 'Highlights',
			icon: 'M12 3l2.12 6.09 6.44.13-5.14 3.89 1.87 6.17L12 15.6l-5.29 3.68 1.87-6.17-5.14-3.89 6.44-.13z'
		},
		{ key: 'timeline', label: 'Timeline', icon: 'M11 3h2v7.6l4.2 4.2-1.4 1.4L11 11.4zM12 1a11 11 0 1 0 0 22 11 11 0 0 0 0-22zm0 2a9 9 0 1 1 0 18 9 9 0 0 1 0-18z' },
		{ key: 'formats', label: 'Formats', icon: 'M3 4h18v4H3zM3 10h12v4H3zM3 16h7v4H3z' },
		{ key: 'habits', label: 'Habits', icon: 'M3 21h18v-2H3zM5 17h3V9H5zM10.5 17h3V4h-3zM16 17h3v-6h-3z' }
	];

	const yearTiles = $derived(
		tab === 'overview' || tab === 'averages' || tab === 'highlights' ? data.stats.tile_groups[tab] : []
	);

	const formatTotal = $derived(data.stats.formats.reduce((sum, f) => sum + f.value, 0));
	const monthMax = $derived(Math.max(1, ...data.stats.months.map((m) => m.ebook + m.audiobook + m.physical)));
	const paceMax = $derived(Math.max(1, ...data.stats.months.map((m) => m.pages_per_day)));

	function share(value: number, max: number) {
		return `${max > 0 ? (value / max) * 100 : 0}%`;
	}
</script>

<svelte:head>
	<title>Stats — Book Knook</title>
</svelte:head>

<div class="list-header">
	<span class="list-title">Stats</span>
	{#if data.stats.years.length > 1}
		<select class="year-select" aria-label="Year" value={data.stats.year} onchange={selectYear}>
			{#each data.stats.years as year (year)}
				<option value={year}>{year}</option>
			{/each}
		</select>
	{:else}
		<span class="year-label">{data.stats.year}</span>
	{/if}
</div>

{#if data.stats.goal}
	<div class="settings-section">
		<div class="settings-section-title">{data.stats.year} reading goal</div>
		<div class="settings-list">
			<a class="settings-row" href="/goals?year={data.stats.year}">
				<span class="settings-row-label">Finished</span>
				<span class="settings-row-value">{data.stats.finished_count} / {data.stats.goal.target_count} books</span>
				<span class="settings-row-chevron"></span>
			</a>
		</div>
	</div>
{:else}
	<div class="settings-section">
		<div class="settings-list">
			<a class="settings-row" href="/goals?year={data.stats.year}">
				<span class="settings-row-label">
					{isCurrentYear ? 'No reading goal yet' : `No goal for ${data.stats.year}`}
				</span>
				<span class="settings-row-value">{data.stats.finished_count} {data.stats.finished_count === 1 ? 'book' : 'books'}</span>
				<span class="settings-row-chevron"></span>
			</a>
		</div>
	</div>
{/if}

<div class="view-tabs stats-view-tabs" role="tablist">
	{#each tabs as t (t.key)}
		<button
			type="button"
			role="tab"
			class="view-tab"
			class:active={tab === t.key}
			aria-selected={tab === t.key}
			aria-label={t.label}
			onclick={() => (tab = t.key)}
		>
			<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d={t.icon} /></svg>
			{#if tab === t.key}<span class="view-tab-label">{t.label}</span>{/if}
		</button>
	{/each}
</div>

{#if tab === 'timeline'}
	{#each data.stats.periods as period (period.key)}
		<div class="settings-section">
			<div class="settings-section-title">{period.title}</div>
			<StatTileGrid tiles={period.tiles} class="stats-tile-grid-3col" />
		</div>
	{/each}
{:else if tab === 'overview' || tab === 'averages' || tab === 'highlights'}
	{#if yearTiles.length}
		<div class="settings-section">
			<StatTileGrid tiles={yearTiles} class="stats-tile-grid-3col" showIcons />
		</div>
	{:else}
		<p class="empty-state">No data yet.</p>
	{/if}
{:else if tab === 'formats'}
	{#if formatTotal > 0}
		<div class="settings-section">
			<div class="settings-section-title">Format mix · {data.stats.year}</div>
			<div class="insight-stack" aria-hidden="true">
				{#each data.stats.formats as f (f.key)}
					<span class="insight-{f.key}" style:width={share(f.value, formatTotal)}></span>
				{/each}
			</div>
			<ul class="insight-legend">
				{#each data.stats.formats as f (f.key)}
					<li>
						<span class="insight-dot insight-{f.key}"></span>
						<span>{f.label} · {Math.round((f.value / formatTotal) * 100)}%</span>
						<span class="insight-value">{f.display}</span>
					</li>
				{/each}
			</ul>
		</div>
		<p class="insight-note">From sessions only: books without sessions are left out.</p>
		<div class="settings-section">
			<div class="settings-section-title">By month</div>
			<div class="insight-months">
				{#each data.stats.months as m (m.month)}
					<div class="insight-month" title="{m.label}: {Math.round(m.pages)} pages">
						<div class="insight-column">
							<span class="insight-physical" style:height={share(m.physical, monthMax)}></span>
							<span class="insight-audiobook" style:height={share(m.audiobook, monthMax)}></span>
							<span class="insight-ebook" style:height={share(m.ebook, monthMax)}></span>
						</div>
						<span class="insight-month-label">{m.label.slice(0, 1)}</span>
					</div>
				{/each}
			</div>
		</div>
	{:else}
		<p class="empty-state">No sessions for {data.stats.year} yet.</p>
	{/if}
{:else}
	<div class="settings-section">
		<div class="settings-section-title">Pace by month · pages per day</div>
		<div class="insight-months">
			{#each data.stats.months as m (m.month)}
				<div class="insight-month" title="{m.label}: {m.pages_per_day.toFixed(1)} pages/day">
					<div class="insight-column">
						<span class="insight-ebook" style:height={share(m.pages_per_day, paceMax)}></span>
					</div>
					<span class="insight-month-label">{m.label.slice(0, 1)}</span>
				</div>
			{/each}
		</div>
	</div>
	{#each [{ title: 'Pages by weekday', bars: data.stats.weekdays }, { title: 'Time by part of day', bars: data.stats.times_of_day }] as group (group.title)}
		{@const max = Math.max(1, ...group.bars.map((b) => b.value))}
		<div class="settings-section">
			<div class="settings-section-title">{group.title} · {data.stats.year}</div>
			<ul class="insight-bars">
				{#each group.bars as bar (bar.key)}
					<li>
						<span class="insight-bar-label">{bar.label}</span>
						<span class="insight-bar-track"><span style:width={share(bar.value, max)}></span></span>
						<span class="insight-value">{bar.display}</span>
					</li>
				{/each}
			</ul>
		</div>
	{/each}
{/if}
