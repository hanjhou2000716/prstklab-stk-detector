const sources = new Map([['*/2 * * * *', ['jin10', 120000]], ['*/15 * * * *', ['gdelt', 900000]]]);
export async function tick(event, env, now = Date.now, request = fetch) {
  const spec = sources.get(event.cron);
  if (!spec) throw Error('unknown_trigger');
  const [source, period] = spec;
  const slot = event.scheduledTime;
  const fresh = () => now() >= slot && now() < slot + period;
  if (!Number.isSafeInteger(slot) || slot % period || !fresh()) return 'expired';
  const live = env.MODE === 'live';
  if ((!live && env.MODE !== 'shadow') || (live && !env.DISPATCH_TOKEN)) throw Error('invalid_configuration');
  const db = env.DB;
  if (slot % 86400000 === 0 && source === 'gdelt')
    await db.prepare('DELETE FROM ticks WHERE slot < ?').bind(slot - 30*86400000).run();
  const claim = await db.prepare('INSERT INTO ticks VALUES (?, ?, ?) ON CONFLICT(source, slot) DO NOTHING')
    .bind(source, slot, live ? 'claimed' : 'shadow').run();
  if (claim.meta.changes !== 1) return 'duplicate';
  if (!live) return 'shadow';
  if (!fresh()) return 'expired';
  let state = 'unknown';
  try {
    const r = await request('https://api.github.com/repos/hanjhou2000716/prstklab-stk-detector/dispatches', {
      method:'POST', redirect:'error', signal: AbortSignal.timeout(8000),
      headers:{Authorization:'Bearer '+env.DISPATCH_TOKEN, 'User-Agent':'detector-events', 'Content-Type':'application/json'},
      body:JSON.stringify({event_type:'detector-source-tick',client_payload:{source,slot}})
    });
    if (r.status === 204) state = 'accepted';
    else if (r.status >= 400 && r.status < 500) state = 'rejected';
  } catch { /* ambiguous result: never repeat this tick */ }
  await db.prepare('UPDATE ticks SET state=? WHERE source=? AND slot=?').bind(state, source, slot).run();
  if (state !== 'accepted') throw Error('tick_'+state);
  return state;
}
export default {async scheduled(event, env) { await tick(event, env); }};
