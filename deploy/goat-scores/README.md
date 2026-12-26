# Individual goat scores

LG1 owns the persistent SQLite receipt ledger, calculates the five totals, and pushes updates to open viewers. HOME remains the authoritative payment receiver. The score service cannot create invoices, sign, send funds, trigger feeding or adjust wallet balances.

Every settled positive HERD_RECEIPT or CASHU_RECEIPT in the herd pool attributed to Cosmo, Dexter, Newton, Nova or Rowan counts once, starting with retained history. Two payments of the same size count twice. One sat counts. Operator credits, direct herd contributions, contact fees and feeding debits do not change the scores. All payments continue to the shared herd wallet.

## Private transport

HOME opens the active SQLite ledger in read-only mode with query_only enabled. It checks for commits every 250 ms and atomically replaces a private snapshot when the ordered projection changes. Each 41-byte line contains only a consecutive sequence number, goat and whole-sat amount. Record zero is a fixed header. No timestamps, payment hashes, payer identities or raw database IDs are exported. A five-second file heartbeat indicates a healthy reader.

LG1 requests the tail over authenticated TLS on WireGuard, normally 800 ms after the previous request finishes. Each request includes the last confirmed record as an overlap. LG1 checks the byte range, overlap and contiguous sequence, then appends up to 1,024 receipts per transaction. Retries resume at the last committed sequence. This depends on the source receipt history remaining append-only. Before source retention, restoration or rewriting, stop the LG1 reader and reconcile history against a protected backup. Investigate feed conflicts before resuming. Never truncate the LG1 database to clear an error.

The public endpoints expose only totals and freshness. The viewer uses server-sent events at /goat-scores.events and falls back to /goat-scores.json if needed. A healthy update usually takes about a second plus network time after settlement. The browser marks a stale projection after 12 seconds and keeps the last known scores through outages. The score is independent of payment confirmation UI.

## Deployment and operation

1. Run `python3 -m unittest discover -s deploy/goat-scores -v` with loopback available. Tests use temporary databases and no real payments.
2. Install export.py and lightning-goats-receipts.service on HOME at the unit paths. Enable the service. Keep the ledger read-only, the process network-isolated and the original receiver unchanged.
3. Add home-location.conf.example to the protected HOME ingress, replacing LG1_WG_IP with the single allowed peer. Add only `/var/cache/lightning-goats-receipts/receipts.txt r,` to the ingress AppArmor policy. Check nginx configuration, reload and verify an authorized Range request returns 206. Verify the running profile is current if access is denied. Never expose this location through the public site.
4. Install scores.py and lightning-goats-scores.service on LG1. Configure /etc/lightning-goats-scores.env with ORIGIN_NAME, ORIGIN_IP, ORIGIN_PORT and ORIGIN_CA from the existing verified HOME origin. Use a root-owned environment file and systemd-managed private state. The service requires Python 3.11 or newer and curl with the same TLS group as the existing ingress. Enable it and check the loopback JSON response against the existing totals before switching.
5. Replace the former aggregate cache and location on LG1 with lg1-zone.conf.example at HTTP scope and lg1-location.conf.example in the site TLS server. Validate nginx, reload gracefully and publish the matching viewer. Verify both public routes, freshness, private route denial, overlay and status. Disable the former HOME lightning-goats-scores.timer and remove the old HOME totals route and its AppArmor read rule only after acceptance.
6. Keep /var/lib/lightning-goats-scores/scores.db private. Use SQLite-aware backups. To revert, restore the old HOME totals service, timer, profile and route first. Verify totals before restoring the previous LG1 site and nginx configuration. Stop the new score services only after switching traffic. Preserve all payment records and the LG1 database.
