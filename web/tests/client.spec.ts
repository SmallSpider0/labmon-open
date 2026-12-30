import { describe, expect, it, vi } from "vitest";
import { buildQueryString, buildRecordsQuery, createApiClient } from "../src/api/client";

describe("web/src/api/client", () => {
  it("跳过空字符串与 undefined 组装查询串", () => {
    expect(buildQueryString({ a: "1", b: "", c: undefined, d: 20 })).toBe("?a=1&d=20");
    expect(buildRecordsQuery({ view: "report", pending: "1", limit: 200 })).toBe(
      "?view=report&pending=1&limit=200",
    );
  });

  it("处理 200 JSON、ETag 304、401 回调与网络异常", async () => {
    const onUnauthorized = vi.fn();
    const fetchMock = vi.fn<typeof fetch>();
    const client = createApiClient({ baseUrl: "/pfx", fetch: fetchMock, onUnauthorized });

    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ view: "key", rows: [], more: false, cats: null, views: null }), {
        status: 200,
        headers: { etag: '"abc123"' },
      }),
    );
    const okRes = await client.getRecords({ view: "key" });
    expect(okRes).toEqual({
      ok: true,
      status: 200,
      etag: '"abc123"',
      data: { view: "key", rows: [], more: false, cats: null, views: null },
    });
    expect(fetchMock).toHaveBeenLastCalledWith(
      "/pfx/records.json?view=key",
      expect.objectContaining({ method: "GET", cache: "no-cache", credentials: "same-origin" }),
    );

    fetchMock.mockResolvedValueOnce(new Response(null, { status: 304, headers: { etag: '"abc123"' } }));
    const notMod = await client.getRecords({ view: "key" }, { etag: '"abc123"' });
    expect(notMod).toEqual({ ok: true, status: 304, etag: '"abc123"' });

    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ error: "unauthorized" }), { status: 401 }),
    );
    const unauth = await client.getMe();
    expect(unauth.ok).toBe(false);
    expect(unauth.status).toBe(401);
    expect(onUnauthorized).toHaveBeenCalledTimes(1);

    fetchMock.mockRejectedValueOnce(new TypeError("offline"));
    const netErr = await client.getOverview();
    expect(netErr).toEqual({ ok: false, status: 0, error: "offline", network: true });

    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          rc: 0,
          out: "ok",
          report_id: "R-1",
          report_ids: ["R-1"],
          triage: { status: "accepted", by: "boss", t: 100, issue: 42, note: "noted" },
          reports_summary: { pending: 0, total: 1 },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      ),
    );
    const triRes = await client.postReportTriage({ report_id: "R-1", status: "accepted", issue: 42, note: "noted" });
    expect(triRes.ok).toBe(true);
    expect(fetchMock).toHaveBeenLastCalledWith(
      "/pfx/api/report/triage",
      expect.objectContaining({
        method: "POST",
        cache: "no-store",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ report_id: "R-1", status: "accepted", issue: 42, note: "noted" }),
      }),
    );
  });
});
