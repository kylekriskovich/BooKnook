<script lang="ts">
	import { invalidateAll } from '$app/navigation';
	import { api, describeError, unwrap } from '$lib/api/client';
	import type { components } from '$lib/api/schema';
	import { adminMatchTarget } from '$lib/stores/adminMatch.svelte';
	import { adminPairTarget } from '$lib/stores/adminPair.svelte';

	type AdminEntry = components['schemas']['AdminEntryOut'];

	let {
		row,
		mode,
		matchable = true
	}: { row: AdminEntry; mode: 'needed' | 'owned' | 'audiobook'; matchable?: boolean } = $props();

	let unmatching = $state(false);
	let unmatchError = $state<string | null>(null);
	let unpairing = $state(false);
	let unpairError = $state<string | null>(null);

	function openMatchSheet() {
		if (row.id == null) return;
		adminMatchTarget.set(row.id, row.title);
	}

	async function unmatch() {
		if (row.id == null) return;
		unmatching = true;
		unmatchError = null;
		try {
			unwrap(
				await api.POST('/api/admin/books/{book_id}/match', {
					params: { path: { book_id: row.id } },
					body: { grimmory_id: null }
				})
			);
			await invalidateAll();
		} catch (err) {
			unmatchError = describeError(err);
		} finally {
			unmatching = false;
		}
	}

	function openPairSheet() {
		if (row.grimmory_id == null) return;
		adminPairTarget.set(row.grimmory_id, row.title);
	}

	async function unpair() {
		if (row.grimmory_id == null) return;
		unpairing = true;
		unpairError = null;
		try {
			unwrap(
				await api.POST('/api/admin/audiobooks/{audiobook_grimmory_id}/pair', {
					params: { path: { audiobook_grimmory_id: row.grimmory_id } },
					body: { ebook_grimmory_id: null }
				})
			);
			await invalidateAll();
		} catch (err) {
			unpairError = describeError(err);
		} finally {
			unpairing = false;
		}
	}
</script>

<li class="entry-card">
	{#if row.cover_url}
		<img src={row.cover_url} alt="" class="cover" />
	{/if}
	<div class="entry-info">
		<strong>{row.title}</strong>
		{#if row.author}<span class="author">{row.author}</span>{/if}
		{#if row.wanted_by.length && mode === 'needed'}
			<span class="wanted-by">
				Wanted by: {row.wanted_by.join(', ')}{#if row.needed_by}
					· needed by {new Date(`${row.needed_by}T00:00:00`).toLocaleDateString('en-US', {
						month: 'short',
						year: 'numeric'
					})}{/if}
			</span>
		{/if}
		{#if mode === 'audiobook' && row.paired_ebook_title}
			<span class="wanted-by">Paired with: {row.paired_ebook_title}</span>
		{/if}
		{#if unmatchError}<span class="error">{unmatchError}</span>{/if}
		{#if unpairError}<span class="error">{unpairError}</span>{/if}
	</div>
	{#if mode === 'needed' && matchable && row.id != null}
		<button
			type="button"
			class="btn btn-ghost"
			popovertarget="admin-match-sheet"
			onclick={openMatchSheet}
		>
			Match
		</button>
	{:else if mode === 'owned' && row.manually_matched}
		<button type="button" class="btn btn-ghost" disabled={unmatching} onclick={unmatch}>
			Unmatch
		</button>
	{:else if mode === 'audiobook'}
		{#if row.paired_ebook_title}
			<button type="button" class="btn btn-ghost" disabled={unpairing} onclick={unpair}>
				Unpair
			</button>
		{:else if row.grimmory_id != null}
			<button
				type="button"
				class="btn btn-ghost"
				popovertarget="admin-pair-sheet"
				onclick={openPairSheet}
			>
				Pair to ebook
			</button>
		{/if}
	{/if}
</li>
