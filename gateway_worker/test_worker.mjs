import test from 'node:test';
import assert from 'node:assert/strict';
import {request,deliver,consume,seal,openEnvelope} from './worker.mjs';
const a='A'.repeat(43),b='B'.repeat(43);
let added=[];
const env={TELEGRAM_SECRET:a,FORWARD_SECRET:b,QUEUE_KEY:Buffer.alloc(32,9).toString('base64url'),UPDATES:{send:async x=>added.push(x)}};
const update={update_id:100,message:{chat:{id:123,type:'private'},from:{id:123},text:'/start'}};
const post=(u=update,secret=a)=>new Request('https://test.workers.dev/telegram',{method:'POST',headers:{'X-Telegram-Bot-Api-Secret-Token':secret},body:JSON.stringify(u)});
test('rejects unauthorized before queue',async()=>{added=[];assert.equal((await request(post(update,'wrong'),env)).status,403);assert.equal(added.length,0)});
test('client accepted only after successful enqueue',async()=>{added=[];assert.equal((await request(post(),env)).status,200);assert.equal(added.length,1);assert.deepEqual(await openEnvelope(added[0],env),update);assert.ok(!JSON.stringify(added[0]).includes('/start'));assert.equal((await request(post(),{...env,UPDATES:{send:async()=>{throw Error()}}})).status,503)});
test('preserves public client, callback and portfolio channel updates',async()=>{
 for(const type of ['message','callback_query','channel_post','edited_channel_post']){
  added=[];const u={update_id:100,[type]:{from:{id:42},chat:{id:-100123456,type:'channel'},text:'private'}};
  assert.equal((await request(post(u),env)).status,200);
  assert.deepEqual(await openEnvelope(added[0],env),u);
 }
 added=[];assert.equal((await request(post({update_id:100,inline_query:{}}),env)).status,200);assert.equal(added.length,0);
});
test('only active update wakes backend and uses separate credential',async()=>{const calls=[];await deliver(update,env,async(url,init)=>{calls.push([url,init]);return url.endsWith('/telegram/gateway-health')?Response.json({telegram:'connected'}):Response.json({ok:true})});assert.equal(calls.length,2);assert.equal(calls[0][1].method,'GET');assert.equal(calls[0][1].headers.Authorization,'Bearer '+b);assert.equal(calls[1][1].headers.Authorization,'Bearer '+b);assert.equal(JSON.parse(calls[1][1].body).update_id,100)});
test('does not forward when backend still starting',async()=>{let calls=0;await assert.rejects(deliver(update,env,async()=>{calls++;return Response.json({telegram:'starting'})}));assert.equal(calls,1)});
test('rejects unknown message, no backend access',async()=>{let calls=0;await assert.rejects(deliver({update_id:200},env,async()=>{calls++}));assert.equal(calls,0)});
test('consumer retries failed delivery without losing queued command',async()=>{let ack=0,retry=0;await consume({messages:[{body:{update_id:23},attempts:1,ack(){ack++},retry(){retry++}}]},env);assert.equal(ack,0);assert.equal(retry,1)});
test('configured health uses no backend or queue',async()=>{added=[];const req=new Request('https://test.workers.dev/health');assert.equal((await request(req,env)).status,200);assert.equal(added.length,0)});

test('queue ciphertext uses fresh IV and does not reveal contents',async()=>{
 const x=await seal(update,env),y=await seal(update,env);
 assert.notEqual(x.iv,y.iv);assert.notEqual(x.ciphertext,y.ciphertext);
 assert.deepEqual(Object.keys(x).sort(),['ciphertext','iv','v']);
 assert.deepEqual(await openEnvelope(x,env),update);
});
test('tampered ciphertext and wrong encryption key are rejected',async()=>{
 const x=await seal(update,env);x.ciphertext=(x.ciphertext[0]==='A'?'B':'A')+x.ciphertext.slice(1);
 await assert.rejects(openEnvelope(x,env));
 const valid=await seal(update,env);
 await assert.rejects(openEnvelope(valid,{...env,QUEUE_KEY:Buffer.alloc(32,5).toString('base64url')}));
});
test('plaintext queue entries are never consumed',async()=>{
 await assert.rejects(openEnvelope(update,env));
});
