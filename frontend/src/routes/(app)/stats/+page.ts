import { api, unwrap } from '$lib/api/client';
import { localDateString } from '$lib/utils/dates';

export const load = async ({ fetch, url }) => {
	const today = localDateString(new Date());
	const year = Number(url.searchParams.get('year')) || undefined;
	const stats = unwrap(await api.GET('/api/stats', { params: { query: { today, year } }, fetch }));
	return { stats };
};
