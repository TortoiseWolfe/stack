# postal

[Postal](https://docs.postalserver.io), a self-run outgoing mail server. CiviCRM or any
other app hands it mail over SMTP or its HTTP API.

## Contained by default

The worker, which does the delivering, sits only on the stack's own network, and that
network is `internal`, so a fresh deploy cannot send mail to anyone. For a trial set
`SINK_REPLICAS=1` and `SMTP_RELAYS=smtp://sink:1025`: every message lands in Mailpit.
Read it from the `web` container at `http://sink:8025/api/v1/messages`.

## First login

In a console on the `web` container, run `postal make-user` and answer the four
questions. Postal has no sign-up page.

Then at `https://<POSTAL_DOMAIN>`, past the address list and sign-in below: create an organization, a mail server in it, the
sending domain, and an SMTP or API credential. A domain added by an admin user is
treated as verified.

Apps on the stack network use `smtp:25`, or `http://web:5000/api/v1/send/message` with
the `X-Server-API-Key` and a `Host: <POSTAL_DOMAIN>` header. An app in another stack
needs a shared network first.

## The address list

It only works if Traefik sees each visitor's own address. Behind the Swarm routing mesh it
sees the ingress network instead, so a list of public addresses refuses everyone. There,
use Authentik: set `ADMIN_EXTRA_MIDDLEWARES=,<INSTANCE_NAME>-authentik` and
`AUTH_ADDRESS`, then `ADMIN_CIDRS=0.0.0.0/0,::/0`. It needs a domain-level forward-auth
provider for the parent domain. `ADMIN_CIDRS=127.0.0.1/32` closes the web UI.

## Going live

- Publish the SPF, DKIM and return path records Postal shows for the domain.
- Set `NO_EGRESS=false`, `SMTP_RELAYS=` and `SINK_REPLICAS=0`. A deploy does not change
  an existing network, so remove the stack and create it again. Volumes stay.
- The host needs outbound port 25. Nothing here publishes an inbound port, so bounces
  do not come back until port 25 and an MX record point at `smtp`.

## Upgrade

Change `POSTAL_VERSION`. `web` runs the migrations before serving. Dump the database
first.

## Backup

Dump every database in `db` (Postal makes one per mail server) and keep
`postal_config`, which holds the DKIM signing key.

```
mariadb-dump -uroot -p"$MARIADB_ROOT_PASSWORD" --all-databases
```

## Undo

Remove the stack, then the `postal_db` and `postal_config` volumes.
