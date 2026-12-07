<script lang="ts">
	import { api, unwrap } from '$lib/api/client';

	let { data } = $props();
	// This page has no route param, so a fresh instance (and a fresh read of `data`) is created
	// every time it's navigated to — capturing only initial values below is fine, and `settings`
	// is deliberately re-assigned wholesale after each save rather than patched field-by-field.
	// svelte-ignore state_referenced_locally
	let settings = $state(data.settings);

	// svelte-ignore state_referenced_locally
	let accountUsername = $state(settings.service_account?.username ?? '');
	let accountPassword = $state('');
	// svelte-ignore state_referenced_locally
	let syncIntervalMinutes = $state(settings.sync_interval_minutes);
	let savingAccount = $state(false);

	async function saveAccount(event: SubmitEvent) {
		event.preventDefault();
		savingAccount = true;
		try {
			settings = unwrap(
				await api.POST('/api/admin/settings', {
					body: {
						username: accountUsername,
						password: accountPassword,
						sync_interval_minutes: syncIntervalMinutes
					}
				})
			);
			accountPassword = '';
		} finally {
			savingAccount = false;
		}
	}

	let hardcoverKey = $state('');
	let savingHardcover = $state(false);

	async function saveHardcover(event: SubmitEvent) {
		event.preventDefault();
		savingHardcover = true;
		try {
			settings = unwrap(await api.POST('/api/admin/settings/hardcover', { body: { hardcover_api_key: hardcoverKey } }));
			hardcoverKey = '';
		} finally {
			savingHardcover = false;
		}
	}
</script>

<svelte:head>
	<title>Library settings — Book Knook</title>
</svelte:head>

<div class="list-header">
	<span class="list-title">Library settings</span>
</div>

<div class="settings-section">
	<div class="settings-section-title">Grimmory service account</div>
	<p class="empty-state">
		One Grimmory admin account BooKnook uses on its own: it checks which wanted books are in the
		library, downloads covers and applies the spice scale. The server is GRIMMORY_BASE_URL. Leave
		blank to turn these off.
	</p>

	<form class="settings-form" onsubmit={saveAccount}>
		<label>
			Username
			<input type="text" bind:value={accountUsername} />
		</label>
		<label>
			Password
			<input
				type="password"
				placeholder={settings.service_account?.password_set ? 'Leave blank to keep current password' : ''}
				bind:value={accountPassword}
			/>
		</label>
		<label>
			Catalog sync interval (minutes)
			<input type="number" min="1" bind:value={syncIntervalMinutes} />
		</label>
		<button type="submit" class="btn btn-accent" disabled={savingAccount}>Save</button>
	</form>
</div>

<div class="settings-section">
	<div class="settings-section-title">Book search</div>
	<p class="empty-state"></p>

	<form class="settings-form" onsubmit={saveHardcover}>
		<label>
			Hardcover API key
			<input
				type="password"
				placeholder={settings.hardcover_api_key_set ? 'Leave blank to keep current key' : ''}
				bind:value={hardcoverKey}
			/>
		</label>
		<button type="submit" class="btn btn-accent" disabled={savingHardcover}>Save</button>
	</form>
</div>
