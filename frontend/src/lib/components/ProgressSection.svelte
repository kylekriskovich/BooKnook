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
			{#if physicalPage}
				<span>Your copy: page {physicalPage} of {physicalPageCount}</span>
			{:else if estimatedPage}
				<span>~page {estimatedPage} of {pageCount}</span>
			{/if}
		</div>
	</div>
{/if}
