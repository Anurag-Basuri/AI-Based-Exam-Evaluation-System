import axios from 'axios';

export const AGENT_SERVICE_URL = process.env.AGENT_SERVICE_URL || 'http://localhost:8001';

const RETRYABLE_STATUS_CODES = new Set([429, 502, 503, 504]);
const RETRYABLE_ERROR_CODES = new Set(['ECONNREFUSED', 'ECONNRESET', 'ETIMEDOUT', 'ECONNABORTED']);

/**
 * Determine whether an Axios error hitting the Python agent service is transient
 * (Render cold start, gateway timeout, or edge rate-limit 429).
 */
export function isRetryableAgentError(err) {
	if (!err) return false;
	const status = err.response?.status;
	if (status && RETRYABLE_STATUS_CODES.has(status)) {
		return true;
	}
	if (err.code && RETRYABLE_ERROR_CODES.has(err.code)) {
		return true;
	}
	return !err.response && Boolean(err.request);
}

/**
 * Compute retry delay in milliseconds, honoring numeric or HTTP-date Retry-After headers
 * when present, falling back to bounded exponential backoff with small jitter.
 */
export function getRetryDelayMs(err, attempt, baseDelayMs = 4000, maxDelayMs = 15000) {
	const retryAfterHeader = err?.response?.headers?.['retry-after'];
	if (retryAfterHeader) {
		const asSeconds = Number(retryAfterHeader);
		if (Number.isFinite(asSeconds) && asSeconds > 0) {
			return Math.min(maxDelayMs, Math.max(1000, Math.round(asSeconds * 1000)));
		}
		const asDateMs = Date.parse(retryAfterHeader);
		if (!Number.isNaN(asDateMs)) {
			const delta = asDateMs - Date.now();
			if (delta > 0) {
				return Math.min(maxDelayMs, Math.max(1000, delta));
			}
		}
	}

	const status = err?.response?.status;
	const jitter = Math.floor(Math.random() * 500);
	if (status === 429) {
		return Math.min(maxDelayMs, baseDelayMs * 2 ** attempt) + jitter;
	}
	return Math.min(maxDelayMs, baseDelayMs) + jitter;
}

/**
 * Execute an Axios request against the Python agent service with bounded retries
 * for cold starts (502/503/504/network timeouts) and edge rate limits (429).
 */
export async function requestAgentWithRetry(requestConfig, options = {}) {
	const {
		maxAttempts = 5,
		baseDelayMs = 4000,
		maxDelayMs = 15000,
		label = 'AgentRequest',
	} = options;

	let lastError;
	for (let attempt = 0; attempt < maxAttempts; attempt++) {
		try {
			return await axios(requestConfig);
		} catch (err) {
			lastError = err;
			const remaining = maxAttempts - attempt - 1;
			if (remaining <= 0 || !isRetryableAgentError(err)) {
				throw err;
			}
			const delayMs = getRetryDelayMs(err, attempt, baseDelayMs, maxDelayMs);
			const statusLabel = err.response?.status ? `HTTP ${err.response.status}` : err.code || err.message;
			console.warn(
				`[AgentClient] ${label} failed (${statusLabel}); retrying in ${delayMs}ms (${remaining} attempt(s) left)`,
			);
			await new Promise(resolve => setTimeout(resolve, delayMs));
		}
	}

	throw lastError;
}

/**
 * Translate upstream agent HTTP/network errors into user-friendly status codes & messages.
 */
export function formatAgentHttpError(err, fallbackMessage) {
	const status = err?.response?.status;
	if (status === 429) {
		return {
			status: 429,
			message: 'AI agent service is temporarily rate-limited. Please wait a few seconds and try again.',
		};
	}
	if (
		status === 502 ||
		status === 503 ||
		status === 504 ||
		err?.code === 'ECONNREFUSED' ||
		err?.code === 'ETIMEDOUT' ||
		err?.code === 'ECONNABORTED'
	) {
		return {
			status: 503,
			message: 'AI agent service is waking up from sleep. Please try again in a few seconds.',
		};
	}
	return { status: 500, message: fallbackMessage };
}
