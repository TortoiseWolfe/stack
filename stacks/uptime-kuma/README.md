[Uptime Kuma](https://github.com/louislam/uptime-kuma), up/down checks with
alerts. One service behind Traefik, state in SQLite on `kuma_data`.

## First deploy

The first visitor to `https://${DOMAIN}` creates the admin account, so the
router only answers `ADMIN_CIDRS` (an `ipallowlist` middleware). Deploy with the
operator's address, create the admin account, then widen `ADMIN_CIDRS` if the
UI should be reachable from elsewhere. Monitors and notification channels are
added in the UI, one monitor per public hostname.

Kuma joins `traefik_net` only so Traefik can reach it. Anything else on that
network can still reach port 3001 directly and skip the allowlist.

The allowlist matches the address Traefik sees. Behind a load balancer that is
the balancer's address unless Traefik trusts the forwarded header or the
balancer speaks proxy protocol. Before relying on the list, request the UI
from an address outside it and confirm the answer is 403.

## Upgrades

Back up `kuma_data` before changing `UPTIME_KUMA_VERSION` across a major. 2.x
rewrites the database on first start.
