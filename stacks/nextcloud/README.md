# Nextcloud

Files, Office, Whiteboard and Talk. Declarative rather than
[All-in-One](https://github.com/nextcloud/all-in-one), whose mastercontainer mounts
the Docker socket, so on a shared host anyone who can admin AIO reaches every other
tenant's containers.

Installs unattended from `ADMIN_USER` and `ADMIN_PASSWORD`, with no wizard step. The
`init` service then provisions the instance, so a deploy onto empty volumes produces
the app set, Office, Whiteboard, mail and the named admins with no hand steps.

## Routing

Three routers share `DOMAIN`, separated by priority because the app's rule matches the
whole host. Office and Whiteboard are path-routed rather than given subdomains, so
neither needs a DNS record. Talk is the exception and needs its own.

| Router | Rule | Priority | Port |
|---|---|---|---|
| `${INSTANCE_NAME}-office` | `Host(DOMAIN) && PathPrefix(/browser,/hosting,/cool)` | 100 | 9980 |
| `${INSTANCE_NAME}-board` | `Host(DOMAIN) && PathPrefix(/whiteboard)` | 100 | 3002 |
| `${INSTANCE_NAME}-app` | `Host(DOMAIN)` | 10 | 80 |
| `${INSTANCE_NAME}-talk` | `Host(TALK_HOST)` | | 8081 |

## Talk relays through the turn stack

This stack runs signaling and the HPB. Relaying belongs to [turn](../turn), which has
to be deployed and reachable first. `init` writes Nextcloud's STUN, TURN and signaling
config, so there is no `occ` step to run by hand.

`TURN_HOST`, `TURN_PORT` and `TURN_SECRET` are that stack's values and have to match it
exactly. A wrong secret still passes STUN, then fails every allocation with a 401 and
logs nothing.

The talk container ships its own eturnal, which goes unused because nothing points at
it and no port is published for it.

## Decide before the first deploy

Primary storage is the `nextcloud_html` volume. `S3_*` is honoured at first install
only, so adopting object storage later is a data migration rather than a config change.

## Adopting a running instance

Before anything stops, copy the old instance: a `pg_dump` file of the database, the
html volume, and the storage bucket. Name where each copy lives and confirm it opens.
The move leaves the old volumes untouched, so the bucket is the copy that matters: the
old and new stacks share it, and nothing else holds a second one.

Deploy as one more Portainer stack with its own env. Routers use `INSTANCE_NAME`, so
instances do not collide, but two stacks cannot answer the same `Host`: stop the old
stack before the new one goes live.

Volumes take the Portainer stack name, so old volumes cannot be reused. Copy the old
html volume into `nextcloud_html` before the first start.

Postgres here is 18 only. A 16 data directory on this mount makes an anonymous volume,
so `pg_dump` the old database into the new one. `DB_PASSWORD` has to equal `dbpassword`
in the copied `config.php`.

`S3_*` has to equal the existing store. `init` exits on a bucket mismatch.

Redis takes its password from the env through `redis.config.php`, but the copied
`config.php` keeps its own `redis` block with the old password. `REDIS_PASSWORD` has to
equal that value, or init fails with `WRONGPASS` six times and the first start fails the
same way. Read the block in the old `config.php` before the first start; if it holds no
password, this does not apply.

Pin `NEXTCLOUD_VERSION` to the exact version the old instance runs. A newer version
upgrades on the first start, and if that start fails, later restarts do not retry it: the
site answers 503 and `status.php` says `needsDbUpgrade: true`. The way out is
`occ upgrade` by hand (66 s on a 1.2 GB html volume).

The database dump has to be taken after the old app and cron stop and before the old
database does. Stopping the whole stack stops the database too, and then the only dump
left is the one from the start, which loses whatever was written since.

`init` overwrites `mail_*` from `SMTP_*`, installs the app set, and disables the
built-in `admin` once `ADMIN_USER` exists. Put a real admin in `ADMIN_ACCOUNTS` first.

`TURN_HOST`, `TURN_PORT` and `TURN_SECRET` match the turn stack (`TURN_SECRET` letters
and digits only, `init` refuses anything else), `init` sets the relay with
`occ talk:stun:add` and `occ talk:turn:add` because Talk 25.0.10 ignores
`config:app:set` for them, `TALK_HOST` is the
signaling host, and the turn stack's `PEER_WHITELIST` has to cover the new Talk.

Same Nextcloud major only.

## Recording and transcription

`docker-compose.full.yml` is a second compose file, deployed on top of `docker-compose.yml`
(in Portainer, under additional paths). It adds Talk recording, transcription, the job worker,
health checks and restart limits. A site that deploys only `docker-compose.yml` gets none of it.

It needs `internal_network`, the `chattanooga-localai` stack and the settings listed at the end
of `.env.example`.

