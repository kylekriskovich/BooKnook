<script lang="ts">
	// One progress figure across every edition (the ledger's high-water line).
	let {
		progressPercent,
		estimatedPage,
		pageCount,
		physicalPage,
		physicalPageCount
	}: {
		progressPercent: number | null | undefined;
		estimatedPage: number | null | undefined;
		pageCount: number | null | undefined;
		physicalPage: number | null | undefined;
		physicalPageCount: number | null | undefined;
	} = $props();
</script>

{#if progressPercent !== null && progressPercent !== undefined}
	<div class="settings-section">
		<div class="settings-section-title">Current progress</div>
		<div class="progress-bar-track">
			<span class="progress-bar-fill" style="width: {progressPercent}%"></span>
		</div>
		<div class="progress-bar-label">
			<span>{progressPercent.toFixed(1)}%</span>
			{#if estimatedPage}
				<span>~page {estimatedPage} of {pageCount}</span>
			{/if}
		</div>
		{#if physicalPage}
			<div class="find-your-spot">
				Your copy: <strong>page {physicalPage}</strong> of {physicalPageCount}
			</div>
		{/if}
	</div>
{/if}

<style>
	.find-your-spot {
		margin-top: 0.6rem;
		padding: 0.6rem 0.8rem;
		border-radius: 10px;
		background: var(--accent-bg);
		color: var(--text-muted);
		font-size: 0.9rem;
	}
	.find-your-spot strong {
		color: var(--text);
	}
</style>
