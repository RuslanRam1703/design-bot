const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname, "../webapp/js/app.js"), "utf8").replace(/\ninit\(\);\s*$/, "");
const response = data => ({ok:true, status:200, json:async()=>data});
const deferred = () => { let resolve; const promise = new Promise(r=>resolve=r); return {promise,resolve}; };
const tick = () => new Promise(resolve=>setTimeout(resolve,10));
function harness({fetch, pathname="/portfolio", timeout=AbortSignal, boot}={}) {
  const values = new Map(), writes = [], handlers = {};
  const root = {innerHTML:"",dataset:{}};
  const context = {
    window:{location:{pathname,search:"",hash:""},scrollTo(){},addEventListener(n,f){handlers[n]=f}, DesignAssistantBoot:boot,
      Telegram:{WebApp:{initData:"signed-test",ready(){},expand(){},themeParams:{},colorScheme:"dark",onEvent(){},BackButton:{hide(){},show(){},offClick(){},onClick(){}}}}},
    document:{hidden:false, addEventListener(n,f){handlers[n]=f},getElementById(id){return id==="app"?root:null},querySelectorAll(){return []},
      documentElement:{style:{setProperty(){}},dataset:{}}},
    localStorage:{getItem:k=>values.get(k)||null,setItem(k,v){values.set(k,v);writes.push(k)},removeItem:k=>values.delete(k)},
    fetch, console, setTimeout,clearTimeout,AbortSignal:timeout,AbortController,URLSearchParams
  };
  vm.createContext(context);
  vm.runInContext(source,context);
  return {run:code=>vm.runInContext(code,context),root,values,writes,handlers};
}

test("initial config and only the requested content are in flight together; no rendering before config",async()=>{
  const cfg=deferred(), portfolio=deferred(), requests=[];
  const h=harness({fetch:(url,opts)=>{
    requests.push(url);
    assert.equal(opts.headers["X-Telegram-Init-Data"],"signed-test");
    return url.endsWith("ui_config.json")?cfg.promise:portfolio.promise;
  }});
  const starting=h.run("init()");
  assert.deepEqual(requests,["/data/ui_config.json","/data/portfolio.json"]);
  portfolio.resolve(response({types:[],cases:[{id:"private",title:"Private project"}]}));
  await tick();
  assert.doesNotMatch(h.root.innerHTML,/Private project/);
  cfg.resolve(response({menu:{portfolio:false,about:false,brief:false,myleads:false}}));
  await starting; await tick();
  assert.match(h.root.innerHTML,/временно недоступны/);
  assert.doesNotMatch(h.root.innerHTML,/Private project/);
});
test("one initial portfolio fetch is reused, and subsequent navigation does not refetch it",async()=>{
  let urls=[];
  const h=harness({fetch:async url=>{
    urls.push(url);
    return response(url.endsWith("portfolio.json")?{types:[],cases:[]}: {});
  }});
  await h.run("init()");await tick();
  assert.match(h.root.innerHTML,/Пока нет кейсов/);
  h.run('navigate("about")');await tick();
  h.run('navigate("portfolio")');await tick();
  assert.deepEqual(urls,["/data/ui_config.json","/data/portfolio.json","/data/about.json"]);
});
test("leave My Leads while loading: no DOM replacement and no stale response after reentry",async()=>{
  const a=deferred(),b=deferred();let count=0;
  const h=harness({fetch:url=>{
    if(url.endsWith("my-leads")) return ++count===1?a.promise:b.promise;
    return Promise.resolve(response({}));
  }});
  h.run('state.screen="myleads"; render(); render();');
  await tick();assert.equal(count,1);
  h.run('state.screen="about"; state.about={name:"Profile"}; render();');
  const before=h.root.innerHTML;
  h.run('state.myLeads.status="idle"; state.screen="myleads"; render();');await tick();
  assert.equal(count,2);
  h.run('state.screen="about";render();');
  a.resolve(response([{id:1}]));await tick();
  assert.equal(h.root.innerHTML,before);
  assert.equal(h.run("state.myLeads.status"),"loading");
  b.resolve(response([{id:2}]));await tick();
  assert.equal(h.root.innerHTML,before);
  assert.equal(h.run("state.myLeads.items[0].id"),2);
});
test("a draft with pending typing is persisted immediately on close, unchanged data is not rewritten",()=>{
  const h=harness({});
  h.run('state.brief.task="Test draft"; persistBriefDraftDebounced();');
  h.handlers.pagehide();
  assert.equal(JSON.parse(h.values.get("designAssistant.briefDraft")).task,"Test draft");
  h.run("persistBriefDraft(); persistBriefDraft();");
  assert.equal(h.writes.length,1);
  h.run('state.brief.task="Another draft"; persistBriefDraftDebounced(); clearBriefDraft();');
  h.handlers.pagehide();
  assert.equal(h.values.has("designAssistant.briefDraft"),false);
});
test("old WebView timeout fallback aborts without touching Telegram identity",async()=>{
  const h=harness({timeout:{}});
  const signal=h.run("requestTimeout(5)");
  assert.equal(signal.aborted,false);
  await tick();assert.equal(signal.aborted,true);
});
test("only packaged public illustrations are loaded from static frontend",()=>{
  const h=harness({boot:{apiUrl:path=>"https://backend.example"+path}});
  assert.equal(h.run('imageSrc("img/about/avatar_placeholder.svg")'),"/img/about/avatar_placeholder.svg");
  assert.equal(h.run('imageSrc("img/portfolio/demo_case_10.svg")'),"/img/portfolio/demo_case_10.svg");
  assert.equal(h.run('imageSrc("img/portfolio/current.jpg")'),"https://backend.example/img/portfolio/current.jpg");
  assert.equal(h.run('imageSrc("https://media.example/client.webp")'),"https://media.example/client.webp");
});

