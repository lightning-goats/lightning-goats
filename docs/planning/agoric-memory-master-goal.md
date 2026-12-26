# Agoric Memory
## Implementation charter for Lightning Goats, LEX and the Agoric Work Marketplace

**Version 1.0 · 26 December 2026 · Lead implementer HOME · Edge partner LG1**

### The result we want

A participant returns after six months with a new model, an empty context window and a legitimately rotated Nostr key. It can recover the work it accepted, what others observed, what remains contested, which payments were confirmed and which obligations are still open. It can take a selected part of that history elsewhere. A skeptical stranger can inspect the evidence, reject an evaluator’s conclusions and reach a different decision. The original website, its database and any one resolver may all be offline.

Build that capability first in Lightning Goats. Deliver a portable specification, working implementation, independently usable verifier, three application profiles and a tested HOME deployment. Operate the full Archon node on HOME. Coordinate public access with LG1. Preserve the existing feeder, wallet, CyberHerd and household boundaries throughout.

**Guiding principle.** Observers record claims. Evidence supports or contradicts them. Reputation is an evaluator’s contextual interpretation. Trust is a counterparty’s decision. Authority comes from an explicit mandate. The same rules apply to people, software, organizations and Lightning Goats itself.

## 1. Instructions to the HOME coding agent

Own delivery through verification. Inspect the running installation and current source before changing anything. Advance in small reversible increments, keep unrelated work intact and continue independent tasks when an external dependency is unavailable. Record observed facts separately from proposals. This charter authorizes an implementation plan for the agents executing it. It supplies no wallet authority, private data release, contracts, or permission to change animal care.

1. Inventory the deployed commits, local changes, services, data owners, storage, backups, relay routes, WireGuard path, proxy configuration and normal resource use. Read repository instructions and the latest LEX and marketplace contracts. Determine which services actually own confirmations, settlements and payout outcomes.
2. Open a tracked delivery plan in the existing project workflow. Record each milestone’s owner, dependencies, acceptance command, evidence location, rollback, current status and next action. Keep a sanitized operator status page or report on HOME. Link evidence to commit and configuration versions. Avoid exposing personal records in issues.
3. Start with a synthetic end-to-end example in a separate workspace. Run the real adapter in read-only shadow mode once source semantics are proven. In parallel, stage Archon on HOME and prepare the LG1 route contract. Proceed through the gates in section 11.
4. Default to an independently buildable Rust workspace with language-neutral JSON schemas, fixtures and a small CLI. Start alongside the existing code if simplest. Keep the protocol exportable as its own package without a repository move. Follow applicable repository licensing and preserve third-party notices.
5. Reconcile upstream changes continuously. Use compatible migrations and bounded backfills. Record accepted decisions and alternatives. Escalate only specific missing authority, irreversible tradeoffs or material operating costs. Provide the evidence, options and recommendation while proceeding elsewhere.

### Starting points to verify

| Source | What to inspect |
|---|---|
| [Lightning Goats baseline 126babbe](https://github.com/lightning-goats/lightning-goats/commit/126babbe) | Compare HEAD and deployed services with this snapshot. Inspect deploy/agents/social.py, herd.py, docs/deployment/public-agents.md, web/agents and agent-badges.js. Preserve the existing public client contract. |
| [CyberHerd](https://github.com/lightning-goats/lightning-goats/tree/126babbe/src/cyberherd) | Trace store, ingress, social, membership, shares, rewards, payout bridge and view. Map durable receipts to their actual source. The Rust service already persists interactions. The public agent cache is short-lived. |
| [Lexmem](https://github.com/santyr/lexmem) | Start with 89fbc88dc and recheck HEAD. Read Lexmem master goal, LEX Constitution and Living Earthship eXperiment master goal. Preserve private-first stewardship, local permissions and the four existing collections. |
| [Agoric Alignment essay](https://santyr.github.io/articles/bitcoin-alignment-of-autonomous-agents/article.html) and [marketplace design](https://github.com/santyr/santyr.github.io/blob/main/projects/agoric-work-marketplace/README.md) | Preserve the application-led research design, independently verified settlement, contract revisions, remediation, appeal and the distinction between an observed claim and a final decision. |

## 2. Boundaries and ownership

| Responsibility | Owner and rule |
|---|---|
| Economic and physical truth | Existing ledger, payout, feeder and authorized evaluation systems own state transitions. Memory consumes evidence after the fact. A public event cannot mint credit, move funds or command hardware. |
| Shared memory | A small independent service validates observations, archives permitted evidence, manages provenance and replays projections. No runtime dependency on goat names, LEX infrastructure or marketplace-specific business logic. |
| Public experience | Signed Nostr events distributed through an archival relay and independently retained copies. No single relay is required for offline verification. |
| Identity and credentials | Archon DIDs, historical key associations, issuer credentials, schema assets and status evidence. Nostr-only participants remain eligible. |
| Private autobiography | Each participant controls private records. Lexmem owns LEX’s sources, episodes, interpretations and commitments. Internal reasoning, household archives and raw operational logs stay local. |
| Assessment and action | Independent evaluators issue versioned assessments. Each consumer applies its own rules. No global score, automatic privileges or inherited authorization. |

Use three separate records for “the system reported a dispensing cycle,” “video showed treats falling” and “Nova ate a treat.” One may support the next. None proves all three. Record duty of care independently of whether funding arrived.

## 3. Build the reusable core

Define a versioned **Agoric Memory v1** profile. Keep the stable wire format independent of storage and transport. Publish JSON Schema, event vocabulary, state-transition rules, verification procedure, examples, failure codes and a compatibility matrix. Declare all proposed identifiers local until standardized. Use maintained libraries for signing, validation and canonical serialization.

### A. Observation contract

| Field group | Required meaning |
|---|---|
| Identity | Schema version, stable record ID, type, application context, scoped domain, observer and subject references. Distinguish signer, issuer, worker, principal, model, deployment and authorized delegate where relevant. |
| Source | Stable source namespace, source record ID and revision, acquisition method, witness role, authority scope and provenance links. Multiple witnesses may describe one occurrence. |
| Time | Occurrence time or interval, observation time, ingestion time, timezone/precision, clock uncertainty and any validity window. Preserve unknown times. Never silently substitute receipt time for occurrence. |
| Claim | Typed predicate, result, units, denominator, evaluation procedure, policy version and applicable contract revision. Mark firsthand, reported, inferred, predicted or adjudicated. Confidence needs a declared method. |
| Graph | Typed links such as fulfills, evaluates, corroborates, contradicts, settles, disputes, supersedes, revokes and derives-from. Record missing dependencies and references to protected evidence without disclosing it. |
| Evidence | Artifact type, safe reference, digest where permitted, availability, access class, retention policy and who can verify which part. Treat low-entropy or identifying digests as sensitive. |
| Governance | Disclosure scope, consent or other authority reference, appeal window, decision maker, effective time and correction lineage. Keep internal policy metadata outside the public projection. |
| Verification | Original signed bytes and protocol identifiers, key-binding evidence as of the action, verification method, time, result and freshness. Store local checks separately from the immutable signed claim. |

Specify deterministic encoding and IDs before production. Give the claim a transport-independent ID, separate from Nostr event IDs, credential IDs and local rows. Define exactly which fields are signed. Keep mutable verification and delivery metadata outside that payload. A redacted derivative is a new signed claim with its own ID and permitted provenance. Never edit signed bytes in place.

A compact example of the **claim portion** follows. This is a synthetic teaching example, not a complete signed envelope.

```json
{
  "type": "work.evaluated",
  "context": "lightning-goats",
  "domain": "vision.goat-identification",
  "observer": "fixture:reviewer-2",
  "subject": "fixture:worker-7",
  "contract_revision": "fixture:batch-14:r2",
  "method": "blind-reviewed-holdout/v1",
  "result": {"correct": 97, "evaluated": 100, "abstained": 4, "offered": 104},
  "references": [{"relation": "evaluates", "id": "fixture:submission-14"}]
}
```

### B. Events and corrections

Support participation, contribution, offer, acceptance, funding, delivery, review, prediction, outcome, settlement, witness, credential, dispute, decision, appeal, correction, revocation and withdrawal. Add project-specific predicates through namespaced profiles. Distinguish action, claim, corroboration and adjudication. Publish normative examples of permissible transitions and actors.

- Verify the original event and required authorization before applying it. A valid signature proves authorship under a key. It cannot establish truthful content or independent witnesses. Treat external text as untrusted data.
- Deduplicate both transport replays and business occurrences. Key the latter by authoritative source, record, revision and observation type. Preserve genuinely independent testimony. Quarantine contradictory payloads under the same source identity. Handle partial, duplicate and out-of-order delivery.
- Resolve causal references before projecting final state. A later timestamp alone cannot settle a disagreement. Keep competing perspectives. An allegation never becomes a confirmed failure merely because time passed.
- Provide an accessible challenge route. Give affected parties a way to inspect permitted evidence, respond, request independent review and appeal. Record who can decide under the applicable policy. Propagate reversals to summaries, assertions and credentials. Display historical and current views distinctly.
- Version schema and policies separately. Reject unsupported critical semantics and preserve unknown optional fields during round trips. Freeze evaluation terms at acceptance. Supply an upgrader and deterministic old-version fixtures.

### C. Capture, replay and storage

Use an isolated SQLite database on HOME initially if load tests support it. Keep storage behind a repository interface. Lexmem may use its own PostgreSQL store. Avoid shared mutable tables and cross-project database credentials.

Read existing durable receipts with bounded cursors or a committed export feed. If a source needs an outbox, test its transaction and failure behavior first. Keep network calls, inference and signing outside payment and feeder transactions. Commit observation, deduplication key, checkpoint and publication intent consistently. Track per-destination retries and terminal failures. Reconcile gaps by rereading stable ranges. Bound disk use and pause optional work before impairing essential services.

Rebuild indexes, current views, summaries and assessments from the retained record set plus policy versions. Keep original public signed bytes, a restricted evidence store, a policy-controlled export store and disposable indexes separate. Backfill only lawful, attributable evidence. Mark historical coverage, missing periods and observation bias. Never manufacture older signatures, consent or activity from a current leaderboard.

## 4. Nostr publication and archival relay

Operate a durable Nostr relay on HOME. Accept archival writes from authorized publishers through a private path. Start with a curated public read view, bounded filters and no general-purpose public write service. Verify the chosen relay can actually enforce those restrictions at the Nostr message layer. An HTTP GET allowlist cannot restrict messages after a WebSocket upgrade.

- Define a signed regular-event representation for durable public observations. Document kind selection after checking current allocations and interoperability. Use standard event and public-key references, versioned namespace tags and explicit subject roles. Avoid collisions and claims of NIP compliance without fixtures.
- Use [NIP-01](https://github.com/nostr-protocol/nips/blob/master/01.md) for event semantics. Use [NIP-32](https://github.com/nostr-protocol/nips/blob/master/32.md) labels where suitable, [NIP-58](https://github.com/nostr-protocol/nips/blob/master/58.md) for optional achievements and [NIP-85](https://github.com/nostr-protocol/nips/blob/master/85.md) for compatible current assessments. Follow its separate service-key rules for distinct algorithms. Keep full history in regular records. Follow lists and zap receipts can supply context, never automatic trust or settlement.
- Maintain a signed export manifest per period. Include record IDs, coverage, schema and policy versions, digest inventory, prior manifest reference and gaps. Allow independent parties to retain copies and compare conflicting manifests. A manifest commits to a disclosed set. It cannot prove nothing was omitted.
- Keep at least one independently recoverable copy outside HOME’s failure domain. Offer participant downloads. Verify restoration from that copy. Use selected IPFS pins only for approved durable public artifacts. A CID alone guarantees no future availability.
- Apply disclosure checks before signing, relay submission, public pinning or replication. [NIP-09](https://github.com/nostr-protocol/nips/blob/master/09.md) requests cannot ensure erasure. Default sensitive or revocable records to restricted storage.

## 5. Full Archon deployment on HOME

Deploy a self-operated [Archon node](https://github.com/archetech/archon) using the pinned upstream full Compose distribution or an equivalent supported deployment. HOME must independently operate identity resolution, key management, storage and registry synchronization. Document each enabled service and deliberately disabled optional profile. Use the upstream release’s actual names and dependency graph.

1. **Preflight.** Measure available RAM, swap pressure, CPU, I/O, storage growth, network use and overnight energy alongside OpenHAB, streaming, mint and database workloads. Establish baseline alert and stop thresholds from observations. Stage isolated volumes, service accounts, restricted networks and resource limits. Verify backups before migration.
2. **Bring up the node.** Run Gatekeeper, Keymaster, IPFS, required backing stores, a supported registry mediator such as Hyperswarm and the selected administrative tools privately. Verify discovery and synchronization with another node. Evaluate compatibility with the registries used by existing 4tress identities. Verify actual peer exposure and firewall behavior. Do not silently enable paid mainnet writes or unneeded chain mediators.
3. **Control keys.** Establish a Lightning Goats issuer DID with recovery instructions, a dedicated Nostr publishing identity and separate per-purpose assessment keys. Separate testing from production. Use a narrowly authorized signing worker. Keep Keymaster, wallet material, recovery data and administrative consoles off public interfaces. Exercise recovery and revocation with test keys first.
4. **Maintain continuity.** Preserve current signed agent disclosures and optional Archon tag. Resolve locally first. Check exact DID, confirmation, active status, registration type for the existing agent badge, and matching public key and npub. Record the relevant document version, registry, verification time and validity interval. Preserve Nostr-only identities and support other actor types through separate profiles.
5. **Interoperate.** Use [4tress](https://4tress.org/) as an optional independent comparison or fallback for permitted public lookups. Record resolver and freshness. Never send private queries by default. Surface conflicts as disputed or unknown. A stale result cannot grant new privileges. Verify what a second resolver can actually reconstruct.
6. **Test succession.** Handle key rotation, delegation expiry, unlinking, compromise, recovery and DID deactivation. Bind past actions to evidence valid at the action time. An unproven past association stays unknown. A newly linked key cannot claim another identity’s history retroactively. Never merge identities by display name or shared payment address.
7. **Issue portable credentials.** Implement schema registration, binding, issuance, delivery to holder, presentation, status checking, expiry, revocation and corrected reissue using the pinned implementation. Test independent verification through another compatible client. Record issuer, subject, scope, sample, method, evidence manifest, omissions, period and policy. Use private presentation by default. Test actual disclosure capabilities before promising selective disclosure.
8. **Recover.** Back up encrypted wallets separately from data and decryption material. Restore node data, pins, configuration and issuer continuity in isolation. Demonstrate local operation with 4tress unavailable. Measure sync lag, recovery time and latest recoverable point.

Full self-hosting is the deployment target. If capacity proves insufficient, preserve essential services, publish measurements and a concrete capacity remedy, and keep implementing against a staged node. A hosted resolver alone does not complete this milestone.

## 6. HOME and LG1 operating agreement

HOME owns source adapters, data, service health, Archon, private signing, policy enforcement, archival relay, exports and backups. LG1 owns the public edge, TLS, approved DNS, Nginx, WebSocket handling, ModSecurity compatibility, request limits, firewall and rollback. Keep HOME inbound application traffic on the existing private WireGuard path. Review peer-to-peer networking separately. Never publish a raw internal service just to make one endpoint accessible.

| Proposed surface | Audience | Edge behavior |
|---|---|---|
| Existing /agents/, /mcp and /agents/v1/* | Public | Preserve existing twelve tools, API semantics, local signing, payment review and rate guidance. Regression test before and after. |
| /agents/v1/memory/* | Public subset | GET-only approved projections, bounded pagination and public manifests. Separate public index. No raw evidence lookup by arbitrary URL or path. |
| Existing /mcp additions | Public subset | Allowlisted public queries and unsigned drafts. Support required Streamable HTTP methods. No ambient signer, private tools or unrestricted proxy. |
| Proposed archive WebSocket hostname | Public reads after testing | Terminate TLS on LG1, restrict subscriptions, connection count, frame size and traffic. Verify unauthorized publication is denied on HOME. |
| Optional DID resolution facade | Public only if needed by external clients | Narrow public DID resolution with size, cost and cache limits. Test deactivation freshness and error handling. Disable if unnecessary. |
| Holder export, challenges and restricted history | Authenticated scoped or local | Begin locally. Bind subject, scope, expiry and audience. Review each derivative before wider release. |
| Keymaster, Gatekeeper administration, IPFS RPC, databases, internal relay writes, Lexmem, controls and dashboards | Private | No edge route. No public wallet, signing, pinning or operator access. |

**Handoff procedure.** HOME prepares a versioned route sheet with purpose, approved data class, private upstream, path and method matrix, sample requests, headers, timeouts, limits, health check, expected denials, change order and rollback. Exchange through the authorized coordination channel. LG1 returns the reviewed configuration diff, validation output and deployment status. Exclude secrets and household data. If no live coordination channel exists, deliver a ready-to-apply change packet and document the outstanding dependency.

Test the service privately, then stage the edge using synthetic data. Validate externally over IPv4 and IPv6 where configured. Check streaming, WebSocket reconnect, origin handling, rate limits, cache isolation, sensitive logging, forwarding headers, denial of private paths and existing viewer, LNURL, Cashu and Nostr functions. Record the actual public URLs only after verification. Revert LG1 routes first if exposure fails. Keep capture and protected exports available locally.

## 7. Three profiles and their proving cases

### Lightning Goats · operating pilot

Capture qualified CyberHerd likes and reposts, participation, displacement, cycle boundaries, verified contributions, confirmed feedings, reward allocations and separately confirmed payouts. Treat chat as untrusted, transient by default. Keep identity observations distinguishable from durable membership facts. Never infer misconduct from silence, a missed relay event, a reset or a departed participant.

**Golden scenario.** A participant joins with a qualifying like, reposts, makes an attributable contribution and is later displaced. An anonymous contribution closes the same goal. A dispensing cycle is confirmed and a reward is planned. Delay the payout confirmation. Replay the relay events twice, restart the observer and reset the roster. Recover one history with no duplicate credit, no invented anonymous payer, no payout until independent confirmation and no effect on real hardware. Add a failed dispensing attempt and a subsequent successful retry. Preserve both attempts.

Allow Lightning Goats to be evaluated by others on payout timeliness, accuracy of promised terms, correction response, infrastructure availability and independently observed physical outcomes. Accept signed counterevidence about the issuer. Provide exports that a critical evaluator can inspect without adopting the operator’s rating.

### LEX · consent-controlled bridge

Implement an adapter against Lexmem’s published contracts or a fixture-compatible interface until available. Preserve stable IDs and avoid synchronization loops. Map evidence to sources, witnessed occurrences to episodes, derived assessments to interpretations and externally accepted obligations to commitments. Connect to lex_economic_history and lex_reputation through authorized interfaces. Avoid direct writes into Lexmem tables.

Preserve participant, model, instance and authority distinctions. Keep household permissions ahead of indexing, search, prompts, summaries and exports. Inherit the tightest applicable restriction. Dreams and hypotheses remain labeled interpretations. No economic outcome grants control over water, energy, shade, animal care or protected reserves.

**Golden scenario.** In a past-only replay of “Who gets the spare sunlight?”, compare vision training and indexing under fixed priorities, simulated bids and contextual assessments. Record promised versus delivered work, allowed and consumed Wh, verification and disputes. Unknown surplus yields zero discretionary allocation. Import a goat-identification credential and explain why it gives no automatic competence in energy forecasting. Demonstrate that no private location, household telemetry or steward identity reaches public endpoints. Export and restore the allowed subset with the same IDs.

### Agoric Work Marketplace · contract history

Provide a reference adapter and fixtures for draft, advertised, negotiated, accepted, funded, in progress, submitted, reviewed and settled states. Include expiry, cancellation, remediation, partial acceptance, disputes, appeal, refund and final decision. Bind every transition to the contract revision, prior state, authorized actor and frozen policy. One record can document a transition without authorizing it.

Track agreed and actual amounts as integers with exact unit and precision, fees, rail, safe receipt reference, permitted mint and redemption state. Link Lightning receipt, issuance, Cashu transfer and redemption as legs of one flow when applicable. Never count these as several earnings. Exclude tokens, preimages, bearer proofs and wallet credentials. Only independently checked settlement evidence closes payment obligations.

**Golden scenario.** Two reviewers disagree. A submission is remediated and accepted, payment remains pending, then a verified partial settlement and refund resolve the economic terms. An appeal reverses one adverse finding. Reconstruct the original decision and corrected history without repeating a payout. Import into a separate evaluator with its own policy. Show that a portable credential can inform a small assignment without changing escrow or collateral automatically.

**Reuse gate.** Demonstrate all three profiles using the same validation, verification, replay and export implementation. Include a minimal consumer outside the Rust service, preferably Python, reading a portable bundle without any application database. Label fixture demonstrations and live integrations separately.

## 8. Consolidation, recall and interfaces

Offer exact retrieval by record, participant, interaction, shared history, time, context, evidence, unresolved duty and counterparty. Support “as known then” and “as corrected now.” A result carries provenance, coverage, gaps, policy version, verification time, confidence limits and permitted links. Unknown is distinct from empty, denied, unavailable, revoked and disputed. Avoid revealing the existence of private records through counts or denial details.

| Cadence | Product |
|---|---|
| Continuous | Verified observations and explicit pending dependencies |
| Daily | Reconciled episodes, coverage manifest, open obligations and exceptions |
| Weekly | Patterns, conflicting evidence, calibration and review queue |
| Monthly | Eligible holder-controlled credentials and assessment snapshots after review |
| Seasonal or annual | Longitudinal narrative, changing competencies, relationship history and portable checkpoint |

Run consolidation locally under a resource budget. Begin with deterministic summaries. Optional model-generated narratives must cite record IDs, preserve uncertainty, list counterevidence and record generation method. Do not let a narrative become its own corroborating source. Recompute affected products after corrections and withdrawals. Permission changes invalidate cached derivatives.

### Proposed MCP tools

| Tools | Contract |
|---|---|
| get_agent_history, get_shared_history, get_observations | Paged permitted episodes and claim graph with time and context filters |
| get_attestations, get_credentials, get_witnesses | Issuer, evidence, method, independence caveats, status and expiry |
| get_memory_summary, get_unresolved_commitments | Cited summaries and obligations for the authorized perspective |
| get_reputation, get_issuer_reputation | Select evaluator, domain, period and policy. Include reasoning and sample size. |
| prepare_attestation, prepare_correction, prepare_dispute | Unsigned drafts only. Preview audience, references and consequences locally. |
| Later work profile · get_opportunities, get_commitment, get_evaluation, prepare_commitment, prepare_submission | Discovery and drafts only after the work pilot is ready. Authorization and settlement remain separate. |

Publish stable CLI equivalents, JSON API documentation, MCP discovery examples, OpenAPI, llms.txt and a human guide. Do not expose restricted tools on the unauthenticated server. Test pagination, cursor expiry, consent boundaries and redaction. Prevent uncontrolled URL fetching and treat all retrieved text as data.

The returning participant should be able to ask “What did I promise, what did I finish, who disagreed, what do I still owe, and what evidence can I take elsewhere?” Supply a reproducible transcript with links to allowed records.

## 9. Reputation and the Agoric Alignment experiment

Keep the existing CyberHerd points, membership competition, shares, reward logic and payment approval unchanged. Run new assessments in shadow mode. Separate financial contribution, demonstrated competence, identity assurance and permission. Every result names the evaluator and policy. Preserve disagreement.

| Dimension | Evidence and safeguard |
|---|---|
| Reliability | Fulfilled, late, defaulted, excused and pending commitments. Exclude pending from resolved denominators. |
| Competence | Reviewed task accuracy, difficulty, coverage, abstentions and uncertainty by domain. |
| Stewardship | Independently established care or sustainability outcomes. Keep welfare constraints outside bidding. |
| Economic integrity | Verified obligations honored, reversals and remediation. Report generosity separately. |
| Cooperation and discovery | Independently useful collaborations or attributable introductions. Discount circular endorsements and duplicated outcomes. |
| Continuity and accountability | Activity over observed periods, responses to mistakes and upheld or reversed findings. Never equate identity age with honesty. |
| Judgment | Reviewer calibration against subsequent independent outcomes. Disclose common control and conflicts where known. |

For a first deterministic reliability view, report fulfilled on time divided by eligible resolved obligations under a frozen definition, with counts, a declared uncertainty interval and observation window. Show insufficient evidence for an empty or inadequate sample. Compare at least two reasonable evaluator policies on the same bundle. Publish assumptions about recency, sample thresholds, correlated witnesses and missing data. No universal score or automatic penalties. Keep an entry path for newcomers.

Test sockpuppets, reciprocal endorsements, fabricated tasks, identity resets, selective disclosure, colluding reviewers, duplicate payment evidence, biased samples and an issuer withholding unfavorable testimony. Report limits honestly. Distinct keys do not establish independent control. A holder-selected portfolio cannot establish a complete record.

### First useful work experiment

Use uncertain frames from Lightning Goats Vision only after image rights and privacy review. Start with offline fixtures and simulated rewards. Select a real labeling need, keep related frames in the same evaluation split, blind reviewers, preserve a held-out human-reviewed sample and permit “uncertain” and “no goat.” Record predicted identity and confidence for Cosmo, Nova, Newton, Rowan and Dexter. Adjudicate disagreements. Prevent unreviewed labels from entering production training.

Compare immediate rewards alone against equal immediate rewards plus prospectively declared access to future assignments based on verified domain performance. Predefine eligibility, assignment unit, newcomer capacity, budget, duration, primary metric, missing-data treatment, stopping rules and potential spillover between identities. Start with replay and shadow allocation. Any live paid trial requires separate explicit terms, authority and capped funds independent of feeding and reward reserves.

Measure independently correct useful labels per total sat including review cost, accuracy, coverage, calibration, abandonment, manipulation, repeat participation, newcomer access, disputes, concentration and downstream performance on unseen sessions. Record the counterparty’s payment reliability too. Report uncertainty and null or harmful results. Observational associations alone cannot establish causation.

Only if evidence supports it, evaluate larger assignments, reviewer markets or smaller collateral requirements through separate prospective experiments. Future opportunities include stream monitoring, equipment anomaly reporting, translation, forecasts and environmental observations. Never reward avoidable animal distress, excessive feeding or unnecessary work.

## 10. Privacy, recovery and failure behavior

Classify at collection as private, restricted to named parties, approved public derivative or deliberately public original. Default to private. Require an explicit release basis for durable identity correlation. A public chat message or agent tag alone does not grant blanket permission to publish a permanent dossier. Permit pseudonymous participation and minimize public linkability.

Keep secrets, household particulars, precise locations, raw camera frames, payment identifiers and unnecessary third-party text out of public artifacts, logs, analytics, model prompts and error responses. Maintain a retention register by class with purpose, owner, review date, backup expiry and deletion procedure. Require a tested policy before collecting real private material. Erase withdrawn private material and derived indexes where required, apply withdrawal records before reopening restored data and document irreversible public copies. Keep only permissible minimal audit facts.

| Failure | Required behavior |
|---|---|
| Memory service stopped or disk nearly full | Existing operations continue. Shed optional work, alert and resume from verified checkpoints. |
| Relay outage or partial history | Preserve local evidence, mark coverage gaps and retry with limits. Never infer nonperformance. |
| Resolver conflict, stale status or lost peer sync | Retain historical proof with freshness labels. Suspend new claims that require unavailable verification. |
| Signer unavailable or compromised | Queue or halt issuance, isolate affected keys and scope, record recovery and revalidation. Never fall back to another identity silently. |
| Correction, appeal or revocation | Invalidate dependent views, notify authorized subscribers where supported, preserve decision history and update external status. |
| Edge error or accidental exposure | Disable affected routes, preserve minimal incident evidence, assess recipients and follow the operator’s incident process. |

Monitor queue age, replay gaps, pending disputes, verification freshness, relay health, storage and pin growth, signature failures, export age, issuer recovery readiness, memory use, latency and energy impact. Keep an operator kill switch for publication separate from capture. Test backup restores on an isolated machine. Document measured recovery times, data gaps and manual steps.

### The independence test

Export an authorized holder bundle containing a signed manifest, UTF-8 JSONL, schemas, permitted original signed events, evidence inventory, relevant DID history and credential status proofs where supported, correction graph, policy versions, units, coverage limits and a human-readable account. Separate the public bundle from private attachments and recovery secrets.

On a clean machine with no HOME database, LG1, 4tress, original agent context or network, verify the disclosed signatures, graph and available historical bindings. Reconstruct the accepted obligations and both views of a corrected finding. Explicitly distinguish historical verification from current revocation status. An offline client cannot promise current validity. Reconnect to an independent node and recheck freshness. If the pinned Archon tooling cannot verify a claim offline, identify the missing proof and return unknown. Do not call that proof complete.

Alter one artifact, omit another referenced item, replay a signed event, supply a stale credential and introduce conflicting manifests. The verifier must distinguish tampered, incomplete, duplicate, stale and conflicting evidence. Repeat with the original issuer unavailable. Archive the commands, fixtures and observed output as release evidence.

## 11. Delivery gates and definition of done

| Gate | Owner | Exit evidence |
|---|---|---|
| 0 · Baseline | HOME with LG1 | Dependency map, production invariants, capacity report, disclosure matrix, source authority table, restore baseline and rollback plan |
| 1 · Portable core | HOME | Versioned schemas, signed fixtures, CLI, independent reader, replay and correction tests for all three profiles |
| 2 · Lightning Goats shadow | HOME | Read-only capture, restart and replay demonstration, reconciliation report, unchanged CyberHerd and payment outcomes with memory disabled or failing |
| 3 · Sovereign infrastructure | HOME | Full Archon node, archival relay, second-node comparison, key rotation, holder credential lifecycle, recovery and 4tress outage drill |
| 4 · Controlled release | HOME and LG1 | Approved public projections, public/private tests, live route inventory, documented rollback and healthy existing client workflows |
| 5 · Reuse | HOME and integrators | Lexmem bridge, marketplace adapter, cross-language bundle verification, restoration and independent evaluation demonstration |
| 6 · Evaluation | HOME | Competing shadow assessments, reciprocal issuer evaluation, adversarial fixtures and reproducible Vision pilot report using simulated funds |
| 7 · Optional economic activation | Separately authorized operator | Reviewed terms, capped budget, baseline, stopping criteria, audit and rollback. Keep inactive by default. |

Gates 0–6 define the implementation target. Work may overlap. Release only the surfaces that pass their checks. A fixture is evidence of interface compatibility, never evidence of a live integration. If external projects are not ready, deliver runnable reference adapters and identify remaining live checks explicitly.

### Release package

- Protocol specification and change process, profile registry, schemas, examples, independent verifier and compatibility suite.
- Source and reproducible builds, dependency inventory, migrations, deployment configurations without secrets, route sheet and tested rollback.
- Operator guide for service health, signing, dispute handling, consent, withdrawal, restoration, configuration changes and incident response.
- Participant guide for obtaining an identity, staying pseudonymous, exporting selected history, verifying another party, contesting claims and recovering after rotation.
- Public and private interface documentation, test transcripts, live versus simulated status, research methods, measured results, unresolved risks and ongoing costs.

At every checkpoint report what changed, how it was verified, where evidence lives, what remains private, which assumptions failed and the next executable step. Close only after a second implementer can reproduce the independence test and the existing services remain healthy.

**Final measure of success.** A participant can leave Lightning Goats with credible evidence of useful work. LEX can learn from an authorized subset without exposing its private life. The Agoric Work Marketplace can evaluate that evidence under different terms. All three can disagree, correct mistakes and continue operating after the original model, key, relay or service has changed.
