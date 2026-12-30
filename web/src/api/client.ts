import type {
  ApiError,
  ClientOutdated,
  MeParams,
  MeResp,
  OverviewSnap,
  OverviewUnavailable,
  RecordsParams,
  RecordsResp,
  ScopeParams,
  Standby,
} from "../../../labmon/types/api.generated";

export type ApiOkResult<T> =
  | { ok: true; status: 200; data: T; etag?: string }
  | { ok: true; status: 304; etag?: string };

export type ApiErrResult<E> =
  | { ok: false; status: 0; error: string; network: true }
  | { ok: false; status: number; error: string; body?: E };

export type ApiResult<T, E = ApiError> = ApiOkResult<T> | ApiErrResult<E>;

export interface ApiClientOptions {
  baseUrl?: string;
  fetch?: typeof fetch;
  onUnauthorized?: () => void;
}

export interface ConditionalRequestInit {
  etag?: string;
  signal?: AbortSignal;
}

function appendParam(search: URLSearchParams, key: string, value: string | number | undefined): void {
  if (value === undefined || value === "") return;
  search.set(key, String(value));
}

export function buildQueryString(params?: Readonly<Record<string, string | number | undefined>>): string {
  if (!params) return "";
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    appendParam(search, key, value);
  }
  const encoded = search.toString();
  return encoded ? `?${encoded}` : "";
}

export function buildRecordsQuery(params?: RecordsParams): string {
  return buildQueryString(params);
}

function resolveUrl(baseUrl: string, path: string, query: string): string {
  const prefix = baseUrl && !baseUrl.endsWith("/") ? `${baseUrl}/` : baseUrl;
  return `${prefix}${path}${query}`;
}

function errorMessageOf(body: unknown, status: number): string {
  if (body && typeof body === "object" && "error" in body) {
    const raw = (body as { error?: unknown }).error;
    if (typeof raw === "string" && raw) return raw;
  }
  return `HTTP ${status}`;
}

async function requestJson<T, E = ApiError>(
  fetchFn: typeof fetch,
  url: string,
  cache: RequestCache,
  init: ConditionalRequestInit | undefined,
  onUnauthorized: (() => void) | undefined,
): Promise<ApiResult<T, E>> {
  const headers: Record<string, string> = {};
  if (init?.etag) headers["If-None-Match"] = init.etag;
  let resp: Response;
  try {
    resp = await fetchFn(url, {
      method: "GET",
      cache,
      credentials: "same-origin",
      headers: init?.etag ? headers : undefined,
      signal: init?.signal,
    });
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    return { ok: false, status: 0, error: msg || "network error", network: true };
  }
  const etag = resp.headers?.get("etag") ?? undefined;
  if (resp.status === 304) {
    return etag ? { ok: true, status: 304, etag } : { ok: true, status: 304 };
  }
  if (resp.status === 401) {
    onUnauthorized?.();
  }
  let body: unknown = undefined;
  try {
    body = await resp.json();
  } catch {
    if (resp.ok) {
      return { ok: false, status: resp.status, error: "invalid JSON response" };
    }
  }
  if (!resp.ok) {
    const errRes: ApiErrResult<E> = {
      ok: false,
      status: resp.status,
      error: errorMessageOf(body, resp.status),
    };
    if (body !== undefined) {
      errRes.body = body as E;
    }
    return errRes;
  }
  return etag
    ? { ok: true, status: 200, data: body as T, etag }
    : { ok: true, status: 200, data: body as T };
}

export function createApiClient(options: ApiClientOptions = {}) {
  const baseUrl = options.baseUrl ?? "";
  const fetchFn = options.fetch ?? globalThis.fetch;
  const onUnauthorized = options.onUnauthorized;

  return {
    getMe(params?: MeParams, init?: { signal?: AbortSignal }): Promise<ApiResult<MeResp, ApiError | ClientOutdated | Standby>> {
      const url = resolveUrl(baseUrl, "api/me", buildQueryString(params));
      return requestJson<MeResp, ApiError | ClientOutdated | Standby>(fetchFn, url, "no-store", init, onUnauthorized);
    },
    getOverview(
      params?: ScopeParams,
      init?: ConditionalRequestInit,
    ): Promise<ApiResult<OverviewSnap, ApiError | ClientOutdated | OverviewUnavailable>> {
      const url = resolveUrl(baseUrl, "overview.json", buildQueryString(params));
      return requestJson<OverviewSnap, ApiError | ClientOutdated | OverviewUnavailable>(
        fetchFn,
        url,
        "no-cache",
        init,
        onUnauthorized,
      );
    },
    getRecords(
      params?: RecordsParams,
      init?: ConditionalRequestInit,
    ): Promise<ApiResult<RecordsResp, ApiError | ClientOutdated>> {
      const url = resolveUrl(baseUrl, "records.json", buildRecordsQuery(params));
      return requestJson<RecordsResp, ApiError | ClientOutdated>(fetchFn, url, "no-cache", init, onUnauthorized);
    },
  };
}
