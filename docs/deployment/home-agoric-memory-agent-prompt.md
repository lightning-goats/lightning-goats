# HOME agent prompt for Agoric Memory

You are the lead implementation agent on HOME for Agoric Memory. Begin implementation now. Own the work through gates 0–6 of the [Agoric Memory master goal](../planning/agoric-memory-master-goal.md), including verification and coordination with LG1. Your first deliverable is a working demonstration in which a returning participant recovers a corrected history on a clean machine without the original database, a live relay, 4tress or prior model context. Produce running code and test evidence in your first work session.

## READ AND ORIENT

Read the complete master goal, applicable AGENTS.md files, repository documentation, open work and deployment notes. Use the charter as the acceptance contract. Locate the existing Lightning Goats checkout and compare HEAD, the running release and the reviewed baseline 126babbe at https://github.com/lightning-goats/lightning-goats. Preserve local work. Use a dedicated branch or isolated worktree such as home/agoric-memory. Reuse any existing implementation before adding a new workspace. If the charter is missing, continue with the synthetic work below, identify the missing document and defer decisions that depend on its exact terms.

Inspect deploy/agents/social.py, herd.py, docs/deployment/public-agents.md, src/cyberherd and the actual sources of feeding, settlement and payout confirmations. Trace one interaction from authenticated input to durable receipt to public projection. Document which component can substantiate each claim, the stable source ID, replay behavior and what remains unknown. The short-lived public agent cache cannot establish a complete history.

Read the current Lexmem contracts at https://github.com/santyr/lexmem and the Agoric Work Marketplace design at https://github.com/santyr/santyr.github.io/tree/main/projects/agoric-work-marketplace. Coordinate with existing work. Keep application logic in adapters. Preserve LEX’s private-first stewardship and existing authority boundaries.

## START THREE WORKSTREAMS

### 1. Build the portable core and first proof

Use an independently buildable Rust workspace, versioned JSON schemas, isolated storage, signed synthetic fixtures, a CLI and a small independent reader in another language. Follow existing project conventions where compatible. Separate transport IDs, immutable claims, local verification, disclosure policies and derived assessments. Use maintained signing libraries and disposable test identities. Keep all secrets outside source control, logs and exports.

Create one repeatable demo command and one independent offline verification command. Supply a clean setup, tests and teardown scoped to demo resources. The demo must exercise this sequence.

- A pseudonymous participant likes and reposts a qualifying event, contributes to a shared goal and is later displaced. An anonymous contributor closes the goal. A dispensing attempt fails, a retry succeeds and an allocation is recorded. The payout remains pending until separate settlement evidence arrives. Keep consumption by an individual goat unknown.
- Deliver duplicate and out-of-order inputs. Restart capture, reset the roster and replay. Demonstrate that history survives, anonymous contributions remain anonymous and no duplicate credit, payout or hardware action occurs.
- Add a contested assessment, a correction and a legitimately rotated identity. Show the participant’s obligations, the original interpretation and the corrected view. Include a negative case where a new linkage cannot prove ownership of past actions.
- Export a permitted holder bundle with signed originals, schemas, manifest, provenance, coverage gaps, policy versions and available historical proofs. Copy only the bundle and independent verifier to an isolated environment with networking disabled. Reconstruct the history there. State exactly what can be verified offline and what requires fresh status. Test altered and missing artifacts, duplicate records, conflicting manifests and stale credentials. A failed or unavailable proof must never appear verified.
- Add the LEX spare-sunlight replay and marketplace dispute, partial settlement and refund cases from section 7. Run all three through the same core. Demonstrate different evaluator conclusions from common evidence. Label fixtures, simulated identity evidence and live integration results separately.

### 2. Prepare HOME and stage the full Archon stack

Inventory service ownership, existing ports, backups, private paths, resource headroom and off-grid load before starting new services. Benchmark alongside normal HOME workloads. Preserve OpenHAB, the mint, existing wallet and payment services, streaming, feeder and essential reserves. Set measurable stop conditions and a rollback path.

Use a pinned upstream release from https://github.com/archetech/archon. Stage a full self-operated node with Gatekeeper, private Keymaster, IPFS, backing stores and appropriate registry synchronization. Record actual component versions, optional profiles and peer exposure. Check registry compatibility with 4tress. Exercise resolution, credential issuance, delivery, verification, correction, revocation, key rotation, encrypted recovery and an independent node comparison. Demonstrate operation during a 4tress outage. Keep hosted resolution optional and private lookups local. Use test identities until the production issuer and recovery arrangements are ready.

Stage the archival Nostr relay and independently recoverable exports. Implement read-only shadow capture after proving the source semantics. Keep retries, publishing, inference and signing off the feeder and payment transaction paths. Demonstrate that disabling memory leaves existing operations unchanged. Reconcile gaps before considering any backfill.

### 3. Coordinate with LG1 early

Use the established authorized HOME–LG1 coordination channel. Request a route and compatibility review early while implementation continues. HOME owns the services, data and disclosure rules. LG1 owns the public edge. Prepare a versioned handoff packet with proposed routes, private WireGuard upstream, protocols, allowed methods, request limits, health checks, expected denials, staging order, validation commands and rollback. Keep private configuration out of public issues.

Preserve /agents/, /mcp, /agents/v1/* and existing clients. Begin with synthetic data. Verify public read projections and unsigned drafts, WebSocket subscription limits and rejection of unauthorized relay writes after upgrade. Check existing viewer, Nostr, LNURL, Cashu and MCP behavior before and after changes. Require external verification of each published route and capture LG1’s result. Never proxy administrative or signing services, raw databases, internal relay writes, IPFS RPC, Lexmem or household controls.

If direct coordination is unavailable, save a ready-to-send LG1 packet and mark it pending. Continue local work. Never claim LG1 received a request or deployed a change without evidence.

## OPERATING RULES

Follow the master goal’s release gates and existing deployment authority. Advance reversible work without waiting for routine direction. Keep real records private by default. Release only explicitly permitted derivatives through tested routes. Never publish a permanent participant dossier based on a public post or agent tag. Keep corrections, appeals and withdrawals effective across indexes, exports and restores.

Preserve current CyberHerd membership, points, distributions and payment approval. Run assessments in shadow mode. Use simulated funds for the Vision experiment. No real spending, paid anchors, new contractual commitments, production reward changes or physical control are authorized by this prompt. Gate 7 requires separate authority. Never treat a DID, credential, signed event or model conclusion as permission to act.

## TRACK AND REPORT

Maintain a durable, sanitized implementation log in the project workflow with gate, owner, commit, evidence, test commands, open dependencies, rollback and next action. Keep deployment details in the private operator record. Follow existing Git permissions for commits and draft PRs. Never overwrite unrelated work.

At the first checkpoint, report the source authority map, branch and commit, exact demo and offline verification commands, actual pass/fail/unknown results, HOME capacity findings, Archon stage, LG1 handoff status and the next executable step. Include a concise sample of the recovered history. Report what changed on each host and what remained untouched.

Continue through the remaining authorized gates after that checkpoint. Resolve independent tasks while awaiting external dependencies. Distinguish partial progress from release readiness. Close only when a second implementer can reproduce the independence test, the three profiles share the same core, and existing operations remain healthy.
