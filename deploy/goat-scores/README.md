# Individual goat scores

The website on LG1 reads `/goat-scores.json` every 15 seconds. The edge caches the five totals for 10 seconds. It can serve a stale snapshot during an origin outage. The page marks stale responses and never substitutes zeros for a failed request.

HOME publishes a fixed projection of its existing ledger. The only fields are cosmo, dexter, newton, nova and rowan, each an integer number of sats. Every positive HERD_RECEIPT or CASHU_RECEIPT attributed to one of those users in the herd pool counts once, including historical receipts still in the ledger. Fees, manual adjustments, direct herd contributions and feeder debits do not score. All funds continue through the existing herd payment path. No DNS, wallet, invoice, settlement, balance, payout or feeder changes are required.

Run isolated tests from the repository root with `python3 -m unittest discover -s deploy/goat-scores -v`. Fixtures use a temporary SQLite database. The exporter opens the live database in read-only mode, including the active WAL, and atomically replaces a single snapshot. Never use SQLite immutable mode on a live ledger.

## Deployment

1. Install the root-owned exporter and units on HOME at the paths in the service. Check permissions and run a single export before enabling the timer. Verify exactly five nonnegative integer totals. Preserve the existing receive service and private database permissions.
2. Add the exact HOME location from the example to the existing protected origin. Allow the confined ingress to read only the snapshot with the AppArmor rule below. Keep its peer restrictions and TLS requirements. Validate and reload the affected profile and origin, then enable the timer.

   ```
   /var/cache/lightning-goats-scores/scores.json r,
   ```

3. Verify the origin from LG1. Include the cache definition once at HTTP scope. Use the existing overlay upstream for GOATS_ORIGIN in the TLS server location. Keep the verified origin TLS include and rate limits. Check nginx configuration and reload gracefully. Confirm the second GET is a cache hit, query strings are rejected and existing public routes remain healthy.
4. Publish the matching viewer. To roll back, revert its static root and the two score cache directives on LG1 first. Disable the new timer and remove the exact origin location and AppArmor rule on HOME. Leave all ledger records untouched.
