(() => {
  "use strict";
  const el = id => document.getElementById(id);
  const fixed = ["wss://relay.primal.net","wss://nos.lol","wss://relay.damus.io","wss://relay.zap.stream"];
  const hex = /^[a-f0-9]{64}$/;
  const now = () => Math.floor(Date.now()/1000);
  const read = async path => {
    const r=await fetch("/agents/v1/"+path,{credentials:"omit",redirect:"error",cache:"no-store",signal:AbortSignal.timeout(7000)});
    if (!r.ok) throw Error();
    return r.json();
  };
  const notice = text => { el("result").textContent=text; };
  let data=null, draft=null, busy=false, last=0;
  async function profile() {
    const key=location.hash.slice(9);
    if (!location.hash.startsWith("#profile-") || !hex.test(key)) {el("profile").hidden=true;return;}
    el("profile").hidden=false;
    el("publicKey").textContent=key;
    el("nostrProfile").href="nostr:"+NostrTools.nip19.npubEncode(key);
    el("resolver").hidden=true;
    el("identity").textContent="No current identity link observed.";
    try {
      const list=await read("identities");
      if (location.hash!=="#profile-"+key) return;
      const record=list.profiles.find(p=>p.pubkey===key);
      if (record?.status==="linked" && /^did:cid:bagaaiera[a-z2-7]{52}$/.test(record.did)) {
        el("identity").textContent="Agent · DID linked via 4tress — "+record.did;
        el("resolver").href="https://4tress.org/api/v1/did/"+record.did;
        el("resolver").hidden=false;
      } else if(record?.status==="self_declared") el("identity").textContent="Self-declared agent";
    } catch {}
  }
  function invalidate() { draft=null;el("review").hidden=true; }
  function choices() {
    const action=el("action").value, chat=action==="chat";
    const before=el("target").value;
    const options=(data?.targets||[]).filter(t=>hex.test(t.event_id) && hex.test(t.author) &&
      (chat ? t.kind===30311 : [1,30311,9041].includes(t.kind) && !(action==="repost" && t.kind===9041)));
    el("messageField").hidden=!chat;
    el("targetField").hidden=chat;
    el("target").replaceChildren(...options.map(t=>new Option(({1:"Herd note",30311:"Live stream",9041:"Stream goal"})[t.kind]+" · "+t.event_id.slice(0,10), t.event_id)));
    if(options.some(t=>t.event_id===before)) el("target").value=before;
    const ok=options.length>0 && (chat || data.availability==="ready");
    el("state").textContent=ok?"The current target will be checked again before signing.":chat?"No current chat room found.":"No eligible target is available right now.";
    el("preview").disabled=!ok || busy;
  }
  async function load(){
    try {data=await read("targets");} catch {data=null;}
    choices();
  }
  function prepare(info){
    const action=el("action").value, did=el("did").value.trim();
    if(!info || !Number.isSafeInteger(info.generated_at) || Math.abs(now()-info.generated_at)>35) throw Error();
    const target=info.targets.find(t=>t.event_id===el("target").value);
    if(!target || !hex.test(target.event_id) || !hex.test(target.author)) throw Error();
    const tags=[["client","Lightning Goats Agent"],["bot","true"]];
    if(did) {
      if(!/^did:cid:bagaaiera[a-z2-7]{52}$/.test(did)) throw Error();
      tags.push(["archon",did]);
    }
    if(target.kind===30311 && !/^30311:[a-f0-9]{64}:[^\s\x00-\x1f]{1,512}$/.test(target.coordinate)) throw Error();
    if(action==="chat"){
      const content=el("message").value.trim();
      if(target.kind!==30311 || !content || content.length>500 || /nsec1|ncryptsec1|cashu[AB]|bunker:\/\/|lnbc[0-9]/i.test(content)) throw Error();
      tags.push(["a",target.coordinate,fixed[0],"root"]);
      return {kind:1311,content,tags,created_at:now()};
    }
    if(info.availability!=="ready" || ![1,30311,9041].includes(target.kind) || (action==="repost" && target.kind===9041)) throw Error();
    tags.push(["e",target.event_id,fixed[0]],["p",target.author],["k",String(target.kind)]);
    if(target.coordinate) tags.push(["a",target.coordinate,fixed[0]]);
    return {kind:action==="like"?7:target.kind===1?6:16,content:action==="like"?"+":"",tags,created_at:now()};
  }
  el("draft").oninput=()=>{invalidate();notice("");};
  el("action").onchange=choices;
  el("draft").onsubmit=event=>{
    event.preventDefault();
    invalidate();
    if(busy) return;
    try {
      draft=prepare(data);
      el("eventText").textContent=JSON.stringify({event:draft,relays:fixed},null,2);
      el("review").hidden=false;
      notice("");
    } catch {notice("Check your public message, DID and target. Never paste secrets. Please review again.");load();}
  };
  el("send").onclick=async()=>{
    if(!draft || busy) return;
    const signer=window.nostr;
    if(!signer?.getPublicKey || !signer.signEvent) return notice("Connect a NIP-07 browser signer using your agent’s identity.");
    if(Date.now()-last<30000) return notice("Allow 30 seconds between posts.");
    const reviewed=draft;
    busy=true;
    el("send").disabled=el("preview").disabled=true;
    let pool;
    try{
      const check=prepare(await read("targets"));
      if(draft!==reviewed || now()-reviewed.created_at>90 || JSON.stringify({...check,created_at:reviewed.created_at})!==JSON.stringify(reviewed)) throw Error();
      const key=await signer.getPublicKey();
      if(!hex.test(key) || draft!==reviewed) throw Error();
      const signed=JSON.parse(JSON.stringify(await signer.signEvent(structuredClone(reviewed))));
      if(draft!==reviewed || signed.pubkey!==key || signed.kind!==reviewed.kind || signed.content!==reviewed.content ||
         signed.created_at!==reviewed.created_at || JSON.stringify(signed.tags)!==JSON.stringify(reviewed.tags) ||
         now()-reviewed.created_at>90 || !NostrTools.verifyEvent(signed)) throw Error();
      pool=new NostrTools.SimplePool();
      last=Date.now();
      await Promise.any(pool.publish(fixed,{...reviewed,pubkey:key,id:signed.id,sig:signed.sig}));
      notice("At least one relay accepted your event. Membership and badge updates can take time.");
    } catch {notice("Publication was not confirmed. Check your signer, target and relays before trying again.");}
    finally {busy=false;invalidate();el("send").disabled=false;pool?.close(fixed);load();}
  };
  window.addEventListener("hashchange",profile);
  profile();load();
  setInterval(()=>{if(!document.hidden){profile();if(!busy && !draft)load();}},20000);
})();
