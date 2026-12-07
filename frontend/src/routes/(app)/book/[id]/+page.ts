import { error } from '@sveltejs/kit';
import { api, unwrap, ApiError } from '$lib/api/client';
import { localDateString } from '$lib/utils/dates';

export const load = async ({ params, fetch }) => {
	const entryId = Number(params.id);
	if (!Number.isInteger(entryId)) error(404, 'Not found');
	try {
		const today = localDateString(new Date());
		const [detailResult, sessionLogResult] = await Promise.all([
			api.GET('/api/book/{entry_id}', {
				params: { path: { entry_id: entryId }, query: { today } },
				fetch
			}),
			api.GET('/api/tbr/{entry_id}/sessions', {
				params: { path: { entry_id: entryId } },
				fetch
			})
		]);
		return { detail: unwrap(detailResult), sessionLog: unwrap(sessionLogResult), today };
	} catch (err) {
		if (err instanceof ApiError && err.status === 404) error(404, 'Not found');
		throw err;
	}
};
