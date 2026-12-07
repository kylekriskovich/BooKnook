import { api, unwrap } from '$lib/api/client';
import { localDateString } from '$lib/utils/dates';

export const load = async ({ fetch, url }) => {
	const today = localDateString(new Date());
	const year = Number(url.searchParams.get('year')) || undefined;
	const goals = unwrap(await api.GET('/api/goals', { params: { query: { today, year } }, fetch }));
	return { goals };
};
