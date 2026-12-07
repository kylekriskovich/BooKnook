<script lang="ts">
	import { goto } from '$app/navigation';
	import StatTileGrid from '$lib/components/StatTileGrid.svelte';

	let { data } = $props();

	const g = $derived(data.goals);
	const target = $derived(g.goal?.target_count ?? null);
	const percent = $derived(target ? Math.min(100, Math.round((g.finished_count / target) * 100)) : 0);

	function selectYear(event: Event) {
		goto(`/goals?year=${(event.currentTarget as HTMLSelectElement).value}`);
	}

	function plural(count: number, word: string) {
		return `${count} ${count === 1 ? word : word + 's'}`;
	}
</script>

<svelte:head>
	<title>Goals — Book Knook</title>
</svelte:head>

<div class="list-header">
	<span class="list-title">Goals</span>
	{#if g.years.length > 1}
		<select class="year-select" aria-label="Year" value={g.year} onchange={selectYear}>
			{#each g.years as year (year)}
				<option value={year}>{year}</option>
			{/each}
		</select>
	{:else}
		<span class="year-label">{g.year}</span>
	{/if}
</div>

<div class="settings-section">
	<div class="settings-section-title">{g.year} reading goal</div>
	{#if target}
		<div class="goal-summary">
			<div class="goal-count"><strong>{g.finished_count}</strong> of {plural(target, 'book')}</div>
			<div class="goal-bar" role="progressbar" aria-valuenow={percent} aria-valuemin={0} aria-valuemax={100}>
				<div class="goal-bar-fill" style:width="{percent}%"></div>
			</div>
		</div>
	{:else if g.is_current}
		<div class="settings-list">
			<a class="settings-row" href="/settings">
				<span class="settings-row-label">Set a reading goal for {g.year}</span>
				<span class="settings-row-chevron"></span>
			</a>
		</div>
	{:else}
		<p class="empty-state">No goal was set for {g.year}. Finished {plural(g.finished_count, 'book')}.</p>
	{/if}
</div>

{#if g.review.length}
	<div class="settings-section">
		<div class="settings-section-title">{g.year} in review</div>
		<StatTileGrid tiles={g.review} class="stats-tile-grid-3col" showIcons />
	</div>
{/if}

<div class="settings-section">
	<div class="settings-section-title">By month</div>
	<div class="settings-list">
		{#each g.months as month (month.month)}
			{@const behind = month.target_cumulative !== null && month.target_cumulative !== undefined
				&& !month.future && month.cumulative_books < month.target_cumulative}
			<div class="goal-month" class:goal-month-future={month.future}>
				<div class="goal-month-row">
					<span class="goal-month-label">{month.label}</span>
					<span class="goal-month-books">{plural(month.books.length, 'book')}</span>
					<span class="goal-month-pages">
						{month.pages ? `${month.estimated ? '~' : ''}${month.pages.toLocaleString()} pages` : ''}
					</span>
					{#if month.target_cumulative !== null && month.target_cumulative !== undefined}
						<span class="goal-month-total" class:goal-month-behind={behind}
							title="Books finished so far / the goal's share by the end of {month.label}">
							{month.cumulative_books} / {month.target_cumulative}
						</span>
					{/if}
				</div>
				{#if month.books.length}
					<div class="goal-month-covers">
						{#each month.books as book (book.entry_id)}
							<a href="/book/{book.entry_id}" title={book.title}>
								{#if book.cover_url}
									<img src={book.cover_url} alt={book.title} loading="lazy" />
								{:else}
									<span class="goal-cover-blank">{book.title}</span>
								{/if}
							</a>
						{/each}
					</div>
				{/if}
			</div>
		{/each}
	</div>
</div>

<style>
	.goal-summary {
		padding: 1rem;
		border: 1px solid var(--border);
		border-radius: 12px;
		background: var(--panel);
	}
	.goal-count {
		font-size: 0.95rem;
		color: var(--text-muted);
		margin-bottom: 0.6rem;
	}
	.goal-count strong {
		font: 700 1.6rem var(--mono);
		color: var(--text);
	}
	.goal-bar {
		height: 8px;
		border-radius: 4px;
		background: var(--border-soft);
		overflow: hidden;
	}
	.goal-bar-fill {
		height: 100%;
		background: var(--accent);
	}
	.goal-month {
		padding: 0.75rem 1rem;
		border-bottom: 1px solid var(--border);
	}
	.goal-month:last-child {
		border-bottom: none;
	}
	.goal-month-future {
		opacity: 0.45;
	}
	.goal-month-row {
		display: flex;
		align-items: baseline;
		gap: 0.75rem;
		font-size: 0.9rem;
	}
	.goal-month-label {
		width: 2.5rem;
		font: 700 0.85rem var(--mono);
	}
	.goal-month-books {
		width: 4.5rem;
	}
	.goal-month-pages {
		flex: 1;
		color: var(--text-muted2);
	}
	.goal-month-total {
		font: 600 0.85rem var(--mono);
		color: var(--accent);
	}
	.goal-month-behind {
		color: var(--text-dim);
	}
	.goal-month-covers {
		display: flex;
		flex-wrap: wrap;
		gap: 6px;
		margin-top: 0.6rem;
		padding-left: 3.25rem;
	}
	.goal-month-covers img,
	.goal-cover-blank {
		display: block;
		width: 34px;
		height: 51px;
		border-radius: 3px;
		object-fit: cover;
	}
	.goal-cover-blank {
		overflow: hidden;
		padding: 2px;
		font-size: 7px;
		color: var(--text-muted);
		background: var(--border-soft);
	}
</style>
