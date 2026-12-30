import type {
  ApiError,
  ClientOutdated,
  MeParams,
  MeResp,
  OverviewSnap,
  OverviewUnavailable,
  RecordsParams,
  RecordsResp,
  ReportTriageReq,
  ReportTriageResp,
  ScopeParams,
  Standby,
} from "../../../labmon/types/api.generated";

export type ApiOkResult<T> =
  | { ok: true; status: 200; data: T; etag?: string }
  | { ok: true; status: 304; etag?: string };

export type ApiErrResult<E> =
  | { ok: false; status: 0; error: string; network: true; aborted?: true }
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

const appendParam = (s: URLSearchParams, k: string, v: string | number | undefined) => {
  if (v !== undefined && v !== "") s.set(k, String(v));
};

export function buildQueryString(params?: Readonly<Record<string, string | number | undefined>>): string {
  if (!params) return "";
  const search = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) appendParam(search, k, v);
  const enc = search.toString();
  return enc ? `?${enc}` : "";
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

function isAbortError(err: unknown): boolean {
  return typeof err === "object" && err !== null && "name" in err && (err as { name?: unknown }).name === "AbortError";
}

async function requestJson<T, E = ApiError>(
  fetchFn: typeof fetch,
  url: string,
  req: {
    method: "GET" | "POST";
    cache: RequestCache;
    etag?: string;
    body?: unknown;
    signal?: AbortSignal;
  },
  onUnauthorized: (() => void) | undefined,
): Promise<ApiResult<T, E>> {
  const headers: Record<string, string> = {};
  if (req.etag) headers["If-None-Match"] = req.etag;
  if (req.method === "POST") headers["Content-Type"] = "application/json";
  const hasHeaders = Object.keys(headers).length > 0;
  let resp: Response;
  try {
    resp = await fetchFn(url, {
      method: req.method,
      cache: req.cache,
      credentials: "same-origin",
      headers: hasHeaders ? headers : undefined,
      body: req.method === "POST" ? JSON.stringify(req.body ?? {}) : undefined,
      signal: req.signal,
    });
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    const failed: ApiErrResult<E> = {
      ok: false,
      status: 0,
      error: msg || "network error",
      network: true,
    };
    if (isAbortError(err)) failed.aborted = true;
    return failed;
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

export function getRecordsRequest(
  fetchFn: typeof fetch,
  baseUrl: string,
  params: RecordsParams | undefined,
  init: ConditionalRequestInit | undefined,
  onUnauthorized?: () => void,
): Promise<ApiResult<RecordsResp, ApiError | ClientOutdated>> {
  const url = resolveUrl(baseUrl, "records.json", buildRecordsQuery(params));
  return requestJson<RecordsResp, ApiError | ClientOutdated>(
    fetchFn,
    url,
    { method: "GET", cache: "no-cache", etag: init?.etag, signal: init?.signal },
    onUnauthorized,
  );
}

export function postReportTriageRequest(
  fetchFn: typeof fetch,
  baseUrl: string,
  body: ReportTriageReq,
  init?: { signal?: AbortSignal },
  onUnauthorized?: () => void,
): Promise<ApiResult<ReportTriageResp, ApiError | Standby | ClientOutdated>> {
  const url = resolveUrl(baseUrl, "api/report/triage", "");
  return requestJson<ReportTriageResp, ApiError | Standby | ClientOutdated>(
    fetchFn,
    url,
    { method: "POST", cache: "no-store", body, signal: init?.signal },
    onUnauthorized,
  );
}

export function createRecordsApiClient(options: ApiClientOptions = {}) {
  const baseUrl = options.baseUrl ?? "";
  const fetchFn = options.fetch ?? globalThis.fetch;
  const onUnauthorized = options.onUnauthorized;
  return {
    getRecords(
      params?: RecordsParams,
      init?: ConditionalRequestInit,
    ): Promise<ApiResult<RecordsResp, ApiError | ClientOutdated>> {
      return getRecordsRequest(fetchFn, baseUrl, params, init, onUnauthorized);
    },
    postReportTriage(
      body: ReportTriageReq,
      init?: { signal?: AbortSignal },
    ): Promise<ApiResult<ReportTriageResp, ApiError | Standby | ClientOutdated>> {
      return postReportTriageRequest(fetchFn, baseUrl, body, init, onUnauthorized);
    },
  };
}

export function createApiClient(options: ApiClientOptions = {}) {
  const baseUrl = options.baseUrl ?? "";
  const fetchFn = options.fetch ?? globalThis.fetch;
  const onUnauthorized = options.onUnauthorized;

  return {
    getMe(
      params?: MeParams,
      init?: { signal?: AbortSignal },
    ): Promise<ApiResult<MeResp, ApiError | ClientOutdated | Standby>> {
      const url = resolveUrl(baseUrl, "api/me", buildQueryString(params));
      return requestJson<MeResp, ApiError | ClientOutdated | Standby>(
        fetchFn,
        url,
        { method: "GET", cache: "no-store", signal: init?.signal },
        onUnauthorized,
      );
    },
    getOverview(
      params?: ScopeParams,
      init?: ConditionalRequestInit,
    ): Promise<ApiResult<OverviewSnap, ApiError | ClientOutdated | OverviewUnavailable>> {
      const url = resolveUrl(baseUrl, "overview.json", buildQueryString(params));
      return requestJson<OverviewSnap, ApiError | ClientOutdated | OverviewUnavailable>(
        fetchFn,
        url,
        { method: "GET", cache: "no-cache", etag: init?.etag, signal: init?.signal },
        onUnauthorized,
      );
    },
    ...createRecordsApiClient({ baseUrl, fetch: fetchFn, onUnauthorized }),
  };
}

export type RecordsApiClient = ReturnType<typeof createRecordsApiClient>;
export type ApiClient = ReturnType<typeof createApiClient>;
