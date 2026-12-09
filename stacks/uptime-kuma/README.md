[Uptime Kuma](https://github.com/louislam/uptime-kuma), up/down checks with
alerts. One service behind Traefik, state in SQLite on `kuma_data`.

## First deploy

The first visitor to `https://${DOMAIN}` creates the admin account, so the
admin router only answers `ADMIN_CIDRS` (an `ipallowlist` middleware).

1. Deploy with `ADMIN_CIDRS=127.0.0.1/32`: nobody reaches the admin side.
2. Create the admin account from inside the container (Kuma's setup call on
   localhost:3001), not through the web.
3. Set `ADMIN_CIDRS=0.0.0.0/0,::/0` and redeploy. From here Kuma's own sign-in
   (with two-factor turned on) guards the dashboard and settings, so the admin
   side does not depend on anyone's home address.

The public status page is a second router (`${INSTANCE_NAME}-status`) with no
allowlist, for `/status/`, `/api/status-page/`, `/assets/`, `/upload/` and the
icons. Members, Greg and William read it without signing in. Monitors and
notification channels are added in the UI, one monitor per public hostname.

Kuma joins `traefik_net` only so Traefik can reach it. Anything else on that
network can still reach port 3001 directly and skip the allowlist.

The allowlist matches the address Traefik sees. Behind a load balancer that is
the balancer's address unless Traefik trusts the forwarded header or the
balancer speaks proxy protocol. Before relying on the list, request the UI
from an address outside it and confirm the answer is 403.

## Upgrades

Back up `kuma_data` before changing `UPTIME_KUMA_VERSION` across a major. 2.x
rewrites the database on first start.
