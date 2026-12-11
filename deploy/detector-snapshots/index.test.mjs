import assert from "node:assert/strict";
import test from "node:test";
import { Snapshot } from "./index.mjs";

test("a confirmed snapshot expires 24 hours after sending and cleanup removes its body", async (t) => {
  let now = 1000;
  t.mock.method(Date, "now", () => now * 1000);
  let record;
  let alarm;
  const storage = {
    get: async () => record,
    put: async (_key, value) => { record = value; },
    setAlarm: async (time) => { alarm = time; },
    transaction: async (run) => run(storage),
  };
  const snapshot = new Snapshot({ storage });
  const read = (method = "GET") => snapshot.fetch(new Request("https://example.test/notification/test", { method }));
  const write = (action, payload) => snapshot.fetch(new Request("https://example.test/internal/" + action, {
    method: "PUT",
    body: JSON.stringify(payload),
  }));

  const missing = await read();
  assert.equal(missing.status, 404);
  assert.match(await missing.text(), /\u6b64\u901a\u77e5\u7121\u6cd5\u9a57\u8b49/);
  const original = "<h1>Original snapshot</h1>";
  assert.equal((await write("stage", { html: original, deadline: 1100 })).status, 204);
  const sentAt = 1010;
  now = sentAt;
  assert.equal((await write("confirm", { sent_at: sentAt })).status, 204);
  const expires = sentAt + 86_400;
  assert.equal(alarm, expires * 1000);

  now = expires - 1;
  assert.equal(await (await read()).text(), original);
  assert.equal((await write("confirm", { sent_at: sentAt })).status, 204);
  assert.equal(alarm, expires * 1000);

  now = expires;
  const expired = await read();
  assert.equal(expired.status, 410);
  assert.match(expired.headers.get("Cache-Control"), /no-store/);
  assert.equal(expired.headers.get("CDN-Cache-Control"), "no-store");
  const message = await expired.text();
  assert.match(message, /\u6b64\u901a\u77e5\u5feb\u7167\u5df2\u903e\u671f/);
  assert.doesNotMatch(message, /Original snapshot/);
  assert.equal(await (await read("HEAD")).text(), "");
  await snapshot.alarm();
  assert.deepEqual(record, { expires });
  assert.equal((await read()).status, 410);
});

