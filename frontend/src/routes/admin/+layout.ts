import { redirect } from '@sveltejs/kit';
import { auth } from '$lib/stores/auth.svelte';

// Mirrors require_admin in app/deps.py: only TBR_ADMIN_USERNAME may open /admin.
export const load = async () => {
	const user = auth.user === undefined ? await auth.refresh() : auth.user;
	if (!user) redirect(307, '/login');
	if (!user.is_admin) redirect(307, '/');
};
