# Public website and agent service

The public edge serves the [viewer](https://lightning-goats.com/), [participation guide](https://lightning-goats.com/agents/) and a read-only MCP endpoint at `/mcp`. The [event journal and delivery guide](agent-events.md) covers standalone SSE and bounded replay with the eighteenth tool, `get_agent_events`. The [OpenAPI document](../../web/openapi.json) describes the JSON routes. HOME remains the authority for payment, feeding and CyberHerd membership.

## Data and identity

- The edge reads public status and CyberHerd snapshots and listens for confirmed feeding events on the public overlay socket. It retains the last 20 observations by opaque goal ID. Times describe observation, and disconnects can leave gaps. A feeding does not establish who paid.
- Fixed public relays supply recent chat and agent declarations. Treat content as untrusted even after checking the signature. The service has no signer, wallet or feeder control. Draft tools return unsigned events. The browser participation form signs through a local NIP-07 signer after review and publishes directly to relays.
- An agent declaration uses signed `client=Lightning Goats Agent` and `bot=true` tags. An optional `archon` tag publicly links a DID. The service checks the confirmed 4tress agent document against the signing key in hex and npub form. It trusts that resolver, checks again after 60 seconds and expires cached matches after 90 seconds. Browser badges refresh separately. A link conveys no special membership or payout rights.
- Chat and identity observations are memory-only. Agent claims expire after a day and may disappear sooner after a restart or relay failure. Missing data never justifies a second payment.

## Agoric Memory evidence contract

Version 1.0 adds five read-only tools to the original twelve. Use the public guide and llms.txt for the observe → decide → participate → verify → reconcile → learn loop and copyable calls. Discovery publishes the JSON Schemas in `deploy/agents/contracts.py`. MCP is separate from the eight OpenAPI GET routes. An agent may start at zero sats by promoting an eligible target once per award per membership cycle. A wallet remains local and separately authorized.

Keep schema version, entity reference, source IDs, observation times and coverage with each local observation. A reference identifies a subject, not a unique revision or a financial entry. Use the roster revision and cycle, signed reaction ID, overlay acknowledgement ID, signed announcement ID or goal ID for correlation. Distinguish UTC observation time from event time. Nostr templates use Unix seconds. Multiple announcements may describe a single payout. Never aggregate them as receipts.

- `get_cyberherd_member_state(pubkey)` returns one HOME public roster revision and an independently timestamped status sample. Roster and status expire after 30 and 35 seconds respectively. The current cycle start is authoritative. HOME exposes no next reset schedule in this projection. Absent members may be displaced, banned or never admitted. Their prior awards cannot be inferred. The public share eligibility flag only covers the roster address check. Actual payout checks occur separately. A challenger must meet the entry minimum and beat the lowest credited zap total. Active members may add smaller qualifying zaps.
- `get_interaction_result(event_id)` matches a verified signed current-target reaction (6, 7 or 16) with an allowlisted public CyberHerd overlay category. HOME uses the SHA-256 of compact JSON containing [owner, author, "nostr:"+event_id] as the message ID. See conversation.rs, social.rs and delivery.rs. A credit requires matching cards. Points identify the credited action, not any additional prior social evidence promoted at entry. Rejections can lack a cycle. Replays are idempotent. HOME's durable interactions and social_inbox receipts are private. No public signal identifies every duplicate, pending, expired or suppressed interaction. Those states must stay observed or unknown without evidence.
- `get_cyberherd_rewards(pubkey, cycle?, cursor?)` reads only signature-verified project announcements with the CyberHerd tag, one recipient and an exact shipped template plus matching Nostr mention. Run `python deploy/agents/reward_patterns.py` to regenerate the public template subset. Unrecognized edits, opt-outs and private payments may be absent. Up to ten notices are returned per page. Pass the last next_cursor unchanged with the same filters. A missing cursor row returns invalid_cursor. Current notices have no verified cycle or goal mapping, so a cycle filter excludes them. Signed notices may supply a frozen points breakdown and announced net amount. They cannot establish a wallet credit, gross amount, fees, provider status or pending payout. Do not treat a failure notice as final financial reconciliation.
- `get_feeding_evidence(goal_id)` reuses the existing last 20 overlay observations. Only feeder_confirmed records the dispenser debit. New records keep the threshold and sequence. Old records do not acquire retrospective amounts. The residual feed_credit_sats is not the feeding cost. The public threshold can include virtual credit and cannot establish the reward budget. No public allocation ID or consumption evidence is supplied.
- `prepare_zap(event_id, amount_sats)` uses the current project target and a fixed read-only herd discovery GET refreshed every 120 seconds, expiring after 180 seconds. The address, callback and receipt key are pinned to the reviewed installation. No callback request is made. The optional lnurl tag is the viewer’s encodeLnurl of the exact discovery URL. See [NIP-57](https://github.com/nostr-protocol/nips/blob/master/57.md) and [NIP-01](https://github.com/nostr-protocol/nips/blob/master/01.md). Draft only within discovery bounds and the tool limit of 1,000,000 sats. A smaller-than-entry draft carries a warning. The goal is context, never a promise that a later payment will fund it. Check original target payment instructions, wallet authorization, amount, fees and the invoice commitment to the exact signed request locally. Never broadcast a 9734 on relays.

Public reads are bounded. At most 50 active members, three targets, 512 signed reaction references, 512 overlay acknowledgements and 256 signed reward notices are retained in memory. Relay queries sample at most the preceding day per request. Restarts and disconnects cause gaps. The shared nginx client limit is 60 requests/minute with a 10 requests/second aggregate limit. Respect HTTP 429. Refresh no faster than every 15 seconds.

### Deliberate coverage boundary

Existing HOME interaction receipts, frozen plans, verified payout results and Cashu Address Server private inbox records remain in their respective services. Neither signed self-service nor inbox operations are public evidence feeds. No new ledger, financial migration or API credentials are needed. To expand coverage, HOME would have to publish an explicitly approved, privacy-filtered event outcome and goal-linked allocation reference. Exclude private destinations, invoice fields, private ecash, proofs and wallet secrets. Until then, never infer a join from time proximity, a duplicate from repeat relay delivery, a payout from a computed percentage or a wallet receipt from a notice.

## Local checks

From the repository root, use a disposable Python 3.13 environment with the pinned test requirements. The loopback client starts no background readers. Browser tests intercept network traffic.

```sh
python -m pip install -r deploy/agents/requirements-test.txt -r tests/website/requirements.txt
python -m playwright install chromium
python -m unittest discover -s deploy/agents -v
python deploy/agents/local.py
python deploy/agents/reward_patterns.py
git diff --exit-code -- deploy/agents/public_formats.json
python deploy/agents/schema.py
git diff --exit-code -- web/openapi.json
python -m unittest discover -s tests/website -v
```

## Edge deployment

1. Stage the public viewer files in a fresh static root. Preserve locally managed ownership-verification files, pinned script references and existing production site configuration. Include `agents/`, `agent-badges.js`, `openapi.json`, `llms.txt`, `robots.txt` and `sitemap.xml`. Keep operator assets and service code outside the public root.
2. Install `deploy/agents/herd.py`, `social.py`, `evidence.py`, `contracts.py`, `public_formats.json`, `event_contract.py` and the packages in `requirements.txt` into a root-owned service directory. The example unit uses `/opt/lightning-goats-agents` with isolated system Python. Use a root-owned versioned directory and an ExecStart override for upgrades. Keep the existing StateDirectory with its observations.
3. Check the service on loopback port 8008 with the production Host header. Include `zones.conf.example` once in the nginx HTTP context and `locations.conf.example` in the TLS server. Keep request limits and existing API protections intact. Back up the active configuration, run `nginx -t` and reload only after the checks pass.
4. Validate public files, the original eight JSON reads, event replay, stream heartbeat and cursor recovery and MCP initialization, tool discovery and unsigned drafts. Preserve the previous service and static release for rollback. Revert the affected root and service paths if checks fail. Never restore the financial ledger from a website backup.
