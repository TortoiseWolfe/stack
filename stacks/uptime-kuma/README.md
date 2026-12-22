[Uptime Kuma](https://github.com/louislam/uptime-kuma), up/down checks with
alerts. One service behind Traefik, state in SQLite on `kuma_data`.

## First deploy

The first visitor to `https://${DOMAIN}` creates the admin account, so the
admin router only answers `ADMIN_CIDRS` (an `ipallowlist` middleware).

1. Deploy with `ADMIN_CIDRS=127.0.0.1/32`: nobody reaches the admin side.
2. Create the admin account from inside the container (Kuma's setup call on
   localhost:3001), not through the web.
3. Set `ADMIN_CIDRS` to the real list of allowed addresses and redeploy. Only
   those addresses reach the admin page, and Kuma's own sign-in (with two-factor
   turned on) is still on top. Do not use `0.0.0.0/0` unless Authentik is on.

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
from an address outside it and confirm the answer is 403. If every request gets
403 even from an allowed address, Traefik sees the balancer's address: ask
which header the balancer adds and set `ADMIN_IP_DEPTH=1` (default `0`).

## Undo

- Close the admin side at once, keep the status page: redeploy with
  `ADMIN_CIDRS=127.0.0.1/32`. Nothing is lost.
- Take Kuma off completely: remove the stack in Portainer. The volume
  `kuma_data` stays on its node until someone removes it, so a redeploy of
  the same stack comes back with its monitors and admin account. The DNS
  record and certificate can stay.

## Behind Authentik (optional)

Authentik is off by default. Turn it on with `ADMIN_EXTRA_MIDDLEWARES=,<INSTANCE_NAME>-authentik` and `AUTH_ADDRESS`; the
admin router then also runs a `forwardauth` middleware (`${INSTANCE_NAME}-authentik`)
that asks Authentik before anything reaches the dashboard, so an unknown
visitor is sent to Authentik's sign-in and only the `authentik Admins` group
gets through. `AUTH_ADDRESS` is the address Traefik uses to
reach Authentik's server on the shared network (for example
`http://authentik-server:9000`). Authentik's server must be on `traefik_net` for Traefik to reach it.

Set it up in this order:

1. Authentik is running with a forward-auth proxy provider for the Kuma
   hostname (domain-level, cookie domain the parent domain), an application
   limited to the `authentik Admins` group, and that provider attached to the
   embedded outpost with its `authentik_host` set to Authentik's public
   address. Restart Authentik's server service once after the outpost setting
   changes, or redirects point at `http://localhost`.
2. Deploy this stack with `AUTH_ADDRESS` and `ADMIN_EXTRA_MIDDLEWARES` set and `ADMIN_CIDRS=127.0.0.1/32`,
   create the Kuma admin account from inside the container (First deploy
   step 2), then redeploy with the real `ADMIN_CIDRS` list (`0.0.0.0/0,::/0` only if you rely on Authentik alone).

The status page router has no middleware, so the public page stays public.
To close the admin side again without losing the status page, redeploy with
`ADMIN_CIDRS=127.0.0.1/32`.

## Upgrades

Back up `kuma_data` before changing `UPTIME_KUMA_VERSION` across a major. 2.x
rewrites the database on first start.
