/** On-demand Telegram ingress. No cron, no bot API token.
 * The queue acknowledges Telegram after durable enqueue. A consumer wakes
 * Render only to process an actual Telegram update, then forwards it securely.
 */
const PATH = '/telegram';
const BACKEND = 'https://design-bot-ebie.onrender.com';
const MAX_BYTES = 64000;
const json = (body,status=200) => Response.json(body,{status,headers:{'Cache-Control':'no-store'}});
function secret(value){return typeof value==='string' && /^[A-Za-z0-9_-]{43,128}$/.test(value)}
function equal(a,b){
  if(typeof a!=='string'||typeof b!=='string'||a.length!==b.length)return false;
  let diff=0; for(let i=0;i<a.length;i++)diff|=a.charCodeAt(i)^b.charCodeAt(i);
  return diff===0;
}
const AAD = new TextEncoder().encode('design-telegram-queue-v1');
function b64(bytes){
  let binary='';
  for(let i=0;i<bytes.length;i+=8192)binary+=String.fromCharCode(...bytes.subarray(i,i+8192));
  return btoa(binary).replace(/\+/g,'-').replace(/\//g,'_').replace(/=+$/g,'');
}
function unb64(value){
  if(typeof value!=='string'||!/^[A-Za-z0-9_-]+$/.test(value))throw new Error('invalid encoded value');
  return Uint8Array.from(atob(value.replace(/-/g,'+').replace(/_/g,'/').padEnd(Math.ceil(value.length/4)*4,'=')),x=>x.charCodeAt(0));
}
async function queueKey(env){
  const bytes=unb64(env.QUEUE_KEY);
  if(bytes.length!==32)throw new Error('invalid queue key');
  return crypto.subtle.importKey('raw',bytes,'AES-GCM',false,['encrypt','decrypt']);
}
async function seal(update,env){
  const iv=crypto.getRandomValues(new Uint8Array(12));
  const key=await queueKey(env);
  const bytes=new TextEncoder().encode(JSON.stringify(update));
  const cipher=await crypto.subtle.encrypt({name:'AES-GCM',iv,additionalData:AAD},key,bytes);
  return {v:1,iv:b64(iv),ciphertext:b64(new Uint8Array(cipher))};
}
async function openEnvelope(envelope,env){
  if(!envelope||envelope.v!==1||typeof envelope.ciphertext!=='string'||envelope.ciphertext.length>90000)
    throw new Error('invalid encrypted envelope');
  const iv=unb64(envelope.iv);
  if(iv.length!==12)throw new Error('invalid nonce');
  const key=await queueKey(env);
  const decrypted=await crypto.subtle.decrypt({name:'AES-GCM',iv,additionalData:AAD},key,unb64(envelope.ciphertext));
  return JSON.parse(new TextDecoder('utf-8',{fatal:true}).decode(decrypted));
}
function configured(env){
  return secret(env.TELEGRAM_SECRET)&&secret(env.FORWARD_SECRET)&&
    /^[A-Za-z0-9_-]{43}$/.test(env.QUEUE_KEY||'')&&env.UPDATES;
}
function accepted(u){
  if(!u||!Number.isSafeInteger(u.update_id)||u.update_id<0)return false;
  // Unlike the private Jobs bot, Design Assistant serves clients and its
  // existing portfolio/archive channel handlers. Authentication is Telegram's
  // independent webhook secret; the backend retains all authorization checks.
  return ['message','callback_query','channel_post','edited_channel_post']
    .some(k=>u[k] && typeof u[k]==='object' && !Array.isArray(u[k]));
}
async function request(req,env){
  const u=new URL(req.url);
  if(u.pathname==='/health'&&req.method==='GET')return json({ok:Boolean(configured(env))},configured(env)?200:503);
  if(u.pathname!==PATH||req.method!=='POST')return json({},404);
  if(!configured(env))return json({},503);
  if(!equal(req.headers.get('X-Telegram-Bot-Api-Secret-Token'),env.TELEGRAM_SECRET))return json({},403);
  const size=Number(req.headers.get('content-length')||0);
  if(size>MAX_BYTES)return json({},413);
  let bytes,update;
  try{
    // Reject oversized streams without accumulating unlimited input.
    const reader=req.body.getReader();const parts=[];let total=0;
    for(;;){const {done,value}=await reader.read();if(done)break;total+=value.byteLength;
      if(total>MAX_BYTES){await reader.cancel();return json({},413)} parts.push(value)}
    const raw=new Uint8Array(total);let offset=0;
    for(const part of parts){raw.set(part,offset);offset+=part.length}
    bytes=new TextDecoder('utf-8',{fatal:true}).decode(raw);
    update=JSON.parse(bytes);
  }catch{return json({},400)}
  if(!accepted(update,env))return json({ok:true});
  try{await env.UPDATES.send(await seal(update,env));return json({ok:true})}
  catch{return json({},503)}
}
async function deliver(update,env,network=fetch){
  if(!configured(env)||!accepted(update,env))throw new Error('invalid queue configuration or update');
  // The actual request is the trigger; no periodic ping or health check.
  // Wait for readiness; a sleeping Render edge can return 502 or HTML.
  const health=await network(BACKEND+'/telegram/gateway-health',{method:'GET',redirect:'error',headers:{'Authorization':'Bearer '+env.FORWARD_SECRET},signal:AbortSignal.timeout(70000)});
  if(!health.ok)throw new Error('backend unavailable');
  const status=await health.json();
  if(status.telegram!=='connected')throw new Error('backend not ready');
  const r=await network(BACKEND+'/telegram/gateway',{method:'POST',redirect:'error',
    headers:{'Authorization':'Bearer '+env.FORWARD_SECRET,'Content-Type':'application/json'},
    body:JSON.stringify(update),signal:AbortSignal.timeout(125000)});
  if(!r.ok)throw new Error('delivery unsuccessful');
  const confirmation=await r.json();
  if(confirmation.ok!==true)throw new Error('invalid confirmation');
}
async function consume(batch,env){
  for(const msg of batch.messages){
    try{await deliver(await openEnvelope(msg.body,env),env);msg.ack()}
    catch{msg.retry({delaySeconds:Math.min(90,20*Math.max(1,msg.attempts||1))})}
  }
}
export {request,deliver,consume,accepted,seal,openEnvelope};
export default {fetch:request,queue:consume};
