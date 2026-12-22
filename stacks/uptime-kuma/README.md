[Uptime Kuma](https://github.com/louislam/uptime-kuma), up/down checks with
alerts. One service behind Traefik, state in SQLite on `kuma_data`.

## First deploy

The first visitor to `https://${DOMAIN}` creates the admin account, so the
admin router only answers `ADMIN_CIDRS` (an `ipallowlist` middleware).

1. Deploy with `ADMIN_CIDRS=127.0.0.1/32`: nobody reaches the admin side.
2. Create the admin account from inside the container (Kuma's setup call on
   localhost:3001), not through the web.
3. Set `ADMIN_CIDRS=0.0.0.0/0,::/0` and redeploy. From here Kuma's own sign-in, after Authentik's (see Behind Authentik),
   (with two-factor turned on) guards the dashboard and settings, so the admin
   side does not depend on anyone's home address.

Guard against an unclaimed instance: the service is pinned to one node and
keeps its state on the local volume `kuma_data`, so a restart or reschedule on
that node comes back with the same admin account. If that volume is ever empty
or recreated, the instance is unclaimed, so set `ADMIN_CIDRS=127.0.0.1/32`
first and repeat step 2 before opening it again. `ADMIN_CIDRS` has no default,
so a redeploy that forgets it fails instead of opening the admin side.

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

## Behind Authentik

The admin router also runs a `forwardauth` middleware (`${INSTANCE_NAME}-authentik`)
that asks Authentik before anything reaches the dashboard, so an unknown
visitor is sent to Authentik's sign-in and only the group bound to the
application gets through. `AUTH_SERVICE` is Authentik's Traefik service name
(its `INSTANCE_NAME`). `AUTH_ADDRESS` has no default: it is the address Traefik uses to
reach Authentik's server on the shared network (for example
`http://authentik-server:9000`), and a redeploy that forgets it fails. Authentik's server must be on `traefik_net` for Traefik to reach it.

Set it up in this order:

1. Authentik is running with a forward-auth proxy provider for the Kuma
   hostname (single application, external host `https://${DOMAIN}`), an
   application limited to one group, and that provider attached to the
   embedded outpost with its `authentik_host` set to Authentik's public
   address. Restart Authentik's server service once after the outpost setting
   changes, or redirects point at `http://localhost`.
2. Deploy this stack with `AUTH_ADDRESS` and `AUTH_SERVICE` set and `ADMIN_CIDRS=127.0.0.1/32`,
   create the Kuma admin account from inside the container (First deploy
   step 2), then redeploy with `ADMIN_CIDRS=0.0.0.0/0,::/0`.

The status page router has no middleware, so the public page stays public.
To close the admin side again without losing the status page, redeploy with
`ADMIN_CIDRS=127.0.0.1/32`.

## Upgrades

Back up `kuma_data` before changing `UPTIME_KUMA_VERSION` across a major. 2.x
rewrites the database on first start.
