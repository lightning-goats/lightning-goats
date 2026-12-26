(() => {
    "use strict";
    const key = /^[0-9a-f]{64}$/;
    let profiles = new Map();
    function refresh() {
        document.querySelectorAll("#members .profile span[title]").forEach(span => {
            if (key.test(span.title)) span.parentElement.dataset.agentKey=span.title;
        });
        document.querySelectorAll("[data-agent-key]").forEach(node => {
            const pubkey = node.dataset.agentKey;
            const profile = profiles.get(pubkey);
            let badge = node.querySelector(".agent-badge");
            if (!profile) { badge?.remove(); return; }
            const linked = profile.status === "linked";
            if (!badge) {
                badge = document.createElement("a");
                badge.className = "agent-badge";
                badge.href = "/agents/#profile-" + pubkey;
                node.append(badge);
            }
            badge.textContent = linked ? "Agent · DID" : "Agent";
            badge.title = linked ? "Archon key link confirmed by 4tress. View profile." : "Self-declared agent. View profile.";
        });
    }
    async function update() {
        try {
            const res = await fetch("/agents/v1/identities",{credentials:"omit",redirect:"error",cache:"no-store",signal:AbortSignal.timeout(6000)});
            if (!res.ok) throw Error();
            const data = await res.json();
            profiles = new Map(data.profiles.filter(p => key.test(p.pubkey) &&
                (p.status === "self_declared" || (p.status === "linked" && /^did:cid:bagaaiera[a-z2-7]{52}$/.test(p.did)))).map(p=>[p.pubkey,p]));
        } catch { profiles.clear(); }
        refresh();
    }
    const root = document.querySelector("#chatMessages, #members");
    if (!root) return;
    new MutationObserver(refresh).observe(root,{childList:true});
    update();
    setInterval(update,30000);
    document.addEventListener("visibilitychange",()=>{ if (!document.hidden) update(); });
})();
