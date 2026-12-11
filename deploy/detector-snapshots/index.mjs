const prefix = "/prstklab-stk-detector";
const pages = "https://hanjhou2000716.github.io";
const ttl = 86400;
const headers = {
  "Cache-Control": "private, no-store, max-age=0",
  "CDN-Cache-Control": "no-store",
  "Content-Type": "text/html; charset=utf-8",
  "X-Content-Type-Options": "nosniff",
  "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
};

function reply(status, body = null) {
  return new Response(body, { status, headers });
}

function unavailableSnapshot(status, method) {
  const message = status === 410 ? "此通知快照已逾期" : "此通知無法驗證";
  const body = '<!doctype html><html lang="zh-Hant"><meta charset="utf-8">'
    + '<title>' + message + '</title><main><h1>' + message + '</h1>'
    + '<a href="' + prefix + '/">查看即時 Detector</a></main></html>';
  return reply(status, method === "HEAD" ? null : body);
}

export class Snapshot {
  constructor(ctx) {
    this.ctx = ctx;
  }

  async alarm() {
    const record = await this.ctx.storage.get("record");
    if (!record) return;
    if (record.expires <= Math.floor(Date.now() / 1000)) {
      await this.ctx.storage.put("record", { expires: record.expires });
    } else {
      await this.ctx.storage.setAlarm(record.expires * 1000);
    }
  }

  async fetch(request) {
    const path = new URL(request.url).pathname;
    const now = Math.floor(Date.now() / 1000);
    if (request.method === "GET" || request.method === "HEAD") {
      const record = await this.ctx.storage.get("record");
      if (!record) return unavailableSnapshot(404, request.method);
      if (!record.html || record.expires <= now) return unavailableSnapshot(410, request.method);
      return reply(200, request.method === "HEAD" ? null : record.html);
    }
    const size = Number(request.headers.get("Content-Length"));
    if (size > 2_000_000) return reply(413);
    const body = await request.text();
    if (new TextEncoder().encode(body).length > 2_000_000) return reply(413);
    let input;
    try { input = JSON.parse(body); } catch { return reply(400); }
    if (!input || typeof input !== "object") return reply(400);
    return this.ctx.storage.transaction(async (storage) => {
      const record = await storage.get("record");
      if (path.endsWith("/stage")) {
        if (typeof input.html !== "string" || !input.html || !Number.isInteger(input.deadline)
            || input.deadline <= now || input.deadline > now + 3600) return reply(400);
        if (record) return reply(record.html === input.html && record.expires > now ? 204 : 409);
        await storage.put("record", { html: input.html, expires: input.deadline });
        await storage.setAlarm(input.deadline * 1000);
        return reply(204);
      }
      if (!Number.isInteger(input.sent_at) || input.sent_at <= 0 || input.sent_at > now) return reply(400);
      if (!record?.html || input.sent_at >= record.expires) return reply(409);
      if (record.sentAt) return reply(record.sentAt === input.sent_at ? 204 : 409);
      const expires = input.sent_at + ttl;
      if (expires <= now) return reply(409);
      await storage.put("record", { html: record.html, expires, sentAt: input.sent_at });
      await storage.setAlarm(expires * 1000);
      return reply(204);
    });
  }
}

async function sameToken(provided, expected) {
  if (!provided || !expected) return false;
  const encode = new TextEncoder();
  const hashes = await Promise.all([provided, "Bearer " + expected]
    .map((s) => crypto.subtle.digest("SHA-256", encode.encode(s))));
  const left = new Uint8Array(hashes[0]), right = new Uint8Array(hashes[1]);
  let different = 0;
  for (let i = 0; i < left.length; i++) different |= left[i] ^ right[i];
  return different === 0;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const read = request.method === "GET" || request.method === "HEAD";
    const publication = url.pathname.match(/^\/internal\/snapshots\/([a-f0-9]{64})\/(stage|confirm)$/);
    if (publication) {
      if (request.method !== "PUT") return reply(405);
      if (!(await sameToken(request.headers.get("Authorization"), env.SNAPSHOT_TOKEN))) return reply(403);
      return env.SNAPSHOTS.getByName(publication[1]).fetch(request);
    }
    const snapshot = url.pathname.slice(prefix.length).match(/^\/notification\/([a-f0-9]{64})$/);
    if (url.pathname.startsWith(prefix + "/notification/")) {
      if (!read) return reply(405);
      if (!snapshot) return reply(404);
      return env.SNAPSHOTS.getByName(snapshot[1]).fetch(request);
    }
    if (!read || !url.pathname.startsWith(prefix + "/")) return reply(404);
    const upstream = new URL(pages);
    upstream.pathname = url.pathname;
    upstream.search = url.search;
    return fetch(upstream, { method: request.method, redirect: "manual" });
  },
};
