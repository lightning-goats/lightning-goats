# Security Policy

## Supported versions

Lightning Goats is currently a single-operator deployment. Security fixes are applied to:

- the current `main` branch; and
- the most recent tagged production release.

Older development builds are not supported.

## Reporting a vulnerability

Please do **not** open a public issue for a suspected vulnerability.

Use GitHub Private Vulnerability Reporting for this repository when available. Include:

- affected commit/tag;
- affected component (`lightning-goatsd`, `lightning-goatsctl`, deployment assets, overlay protocol, Cashu/OpenHAB/Nostr integration);
- reproduction steps or a proof of concept;
- security impact;
- any suggested mitigation.

## Security boundaries

- HOME runs the receiver, core ledger, project Cashu mint, custody and payout
  workers, signers, and feeder gateway. The VPS proxies approved public routes.
- Lightning Address callbacks and Cashu intake make bounded payment requests.
  A mint-verified settlement and its ledger credit commit in one transaction.
  The receiver does not hold the reserve provider credential or an unrestricted
  wallet or OpenHAB credential. Historical payment records remain auditable.
- The reserve backend is isolated behind the mint. Custody and payout operations
  use separate runtime identities and authenticated private interfaces.
- Project Nostr signing is delegated to purpose-limited NIP-46 clients and
  brokers. Retries preserve signed events and their relay acknowledgments.
- The feeder gateway holds the dedicated OpenHAB credential. It restricts
  dispatch to correlated requests with durable identities and leaves final
  actuation and safety controls with the HOME owner.
- Public proxies expose explicit payment, discovery, site and presentation
  routes. Private mint and feeder routes use separate HOME ingress controls.
  Canary configurations use fixture state and a harmless test rule.

Report any path that crosses these boundaries, with the affected release and
the authority gained.
