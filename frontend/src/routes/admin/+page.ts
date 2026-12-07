import { api, unwrap } from '$lib/api/client';
import { localDateString } from '$lib/utils/dates';

export const load = async ({ fetch }) => {
	const admin = unwrap(
		await api.GET('/api/admin', { fetch, params: { query: { today: localDateString(new Date()) } } })
	);
	return { admin };
};
