<script lang="ts">
	import { invalidateAll } from '$app/navigation';
	import { api, unwrap } from '$lib/api/client';
	import type { TBREntry } from '$lib/utils/entries';

	let { entry }: { entry: TBREntry } = $props();

	let unpairing = $state(false);

	async function unpair() {
		unpairing = true;
		try {
			unwrap(
				await api.POST('/api/admin/books/{book_id}/unpair-audiobook', {
					params: { path: { book_id: entry.book.id } }
				})
			);
			await invalidateAll();
		} finally {
			unpairing = false;
		}
	}
</script>

<div class="settings-section">
	<div class="settings-section-title">Paired audiobook</div>
	<button type="button" class="btn btn-danger" disabled={unpairing} onclick={unpair}>
		Unpair audiobook
	</button>
</div>
