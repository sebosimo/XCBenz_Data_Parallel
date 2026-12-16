# Infomaniak storage retention

Infomaniak enforces an account quota independently of the underlying
filesystem reported by `df`. Forecast publication therefore performs two
preflights before it creates an upload candidate:

- a real, fsynced allocation probe, bounded by
  `DEPLOY_CAPACITY_PROBE_MAX_BYTES`;
- when `DEPLOY_ACCOUNT_QUOTA_BYTES` is nonzero, an account-usage check that
  reserves `DEPLOY_ACCOUNT_QUOTA_RESERVE_BYTES` beyond the incoming tree.

Set the quota from the Infomaniak control panel. Do not derive it from `df`.
The usage root defaults to the SSH account home and can be changed with
`DEPLOY_ACCOUNT_QUOTA_USAGE_ROOT` only when the account layout is known.

All forecast and hydration SSH connections require an independently verified
known-hosts file. First-use trust and `ssh-keyscan` are not publication
controls.

## Shared usage estimate

Forecast and vertical wind publishers share a private account-home report
`.xcbenz-quota-v1.json`. The hosting maintenance command checks for a retired
forecast under its own rotation lock and refreshes the account total after
five hours. Run it periodically with the same pinned SSH settings as the W
publisher. Only the generation older than the rollback tree is disposable.

Each upload reserves its estimated bytes before transfer. Forecast estimates
include the complete preserved feeds even if linking succeeds. Reservations
are serialized, retries are idempotent and a refresh carries recent charges
for two hours to cover in-flight uploads. A missing, malformed or six-hour-old
report or a projection reaching 80% of quota requires a successful live scan.
The separate filesystem reserve still applies. Usage by other applications
can change between measurements. The 20% margin limits that exposure.
A failed transfer can overstate usage until refresh. The runner records the
estimate, reserved bytes and whether a scan ran.

## Rollback tree decision

`_previous_web_exports` remains a complete tree for now. The forecast commit
uses directory renames and can restore that tree immediately if the second
rename fails. Removing live-owned subtrees from it would invalidate that
failure path and would also make an operator rollback incomplete.

Reference-aware catalog and radar cleanup may safely operate inside both the
current and previous trees while holding the shared publication lease, because
each tree's own indexes are revalidated before deletion. This removes retained
garbage without changing rollback semantics.

A smaller forecast-only rollback needs a different transaction: construct a
rollback candidate from the previous forecast-owned paths plus the current
live-owned paths, validate the merged candidate, reacquire and verify the v1
lease, then rename it into place. That redesign should be rolled out and
failure-injected separately; it is not safe to approximate by deleting live
subtrees from the existing rollback tree.
