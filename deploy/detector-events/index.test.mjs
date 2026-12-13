import {test} from 'node:test';
import assert from 'node:assert/strict';
import {DatabaseSync} from 'node:sqlite';
import {readFileSync} from 'node:fs';
import {tick} from './index.mjs';
function setup(){
 const db=new DatabaseSync(':memory:');
 db.exec(readFileSync(new URL('./schema.sql',import.meta.url),'utf8'));
 return {MODE:'live',DISPATCH_TOKEN:'fake',DB:{prepare:sql=>({bind:(...a)=>({run:()=>({meta:db.prepare(sql).run(...a)})})})}};
}
const event={scheduledTime:0,cron:'*/2 * * * *'};
test('source isolation and atomic duplicate suppression',async()=>{
 const e=setup(), calls=[];
 const send=async(_,r)=>{calls.push(JSON.parse(r.body).client_payload.source);return {status:204}};
 const run=x=>tick(x,e,()=>1000,send);
 assert.deepEqual(await Promise.all([run(event),run(event)]),['accepted','duplicate']);
 await run({...event,cron:'*/15 * * * *'});
 assert.deepEqual(calls,['jin10','gdelt']);
});
test('expiry, future and shadow make no requests',async()=>{
 const e=setup(); const run=t=>tick(event,e,()=>t,assert.fail);
 assert.equal(await run(-1),'expired');
 assert.equal(await run(120000),'expired');
 e.MODE='shadow'; assert.equal(await run(0),'shadow');
});
test('ambiguous or rejected dispatch is never retried or counted as sent',async()=>{
 for(const status of [403,500,0]){
  const e=setup();
  const run=()=>tick(event,e,()=>1,async()=>{if(!status)throw Error();return {status}});
  await assert.rejects(run(),status===403?/rejected/:/unknown/);
  assert.equal(await run(),'duplicate');
 }
});
test('jitter stays bound to the scheduled minute, never the following period',async()=>{
 const e=setup(); e.MODE='shadow';
 const run=(scheduledTime,t)=>tick({...event,scheduledTime},e,()=>t,assert.fail);
 assert.equal(await run(23456,25000),'shadow');
 assert.equal(await run(35000,36000),'duplicate');
 assert.equal(await run(61000,62000),'expired');
 assert.equal(await run(123456,120000),'expired');
 assert.equal(await run(123456,240000),'expired');
});
