# vikunja

[Vikunja](https://vikunja.io), a self-hosted task and project app (lists, kanban, calendar).
This stack is a staging trial of a possible companion to Nextcloud Deck, not a
decision; production gets nothing until the trial is read and approved.

## First user

Registration is off (`ENABLE_REGISTRATION` defaults to false), so the first account is
made from inside the `app` container, which has the `vikunja` binary:

```
vikunja user create -u <name> -e <email>
```

It asks for the password. `user set-admin` refuses without the licensed admin-panel
feature, so every account is an ordinary one. Keep registration off: accounts for
everyone else come from the Nextcloud sign-in below.

## Sign in with Nextcloud

With `SSO_ENABLED=true` and the `SSO_*` variables set, the login page shows a Nextcloud
button and an account is created on a member's first sign-in. Register the client on
Nextcloud, with the `oidc` app installed:

```
php occ oidc:create "Vikunja" https://<VIKUNJA_DOMAIN>/auth/openid/nextcloud
```

It prints the client id and secret for `SSO_CLIENT_ID` and `SSO_CLIENT_SECRET`;
`SSO_ISSUER_URL` is the Nextcloud address. A member needs an email address on their
Nextcloud account or the first sign-in fails. An existing local account links from
Settings, Linked accounts.

## Files and permissions

The app runs as uid 1000 and must be able to write its files volume (Vikunja's docs say
to chown the files folder to 1000 before the first start). Docker creates the named
volume `vikunja_files` root-owned, and on 2.8.0 the app then exits at start with
"permission denied" (reproduced in a test swarm). The one-shot `files-init` service
runs `chown -R 1000` on the volume and stays down (`restart_policy: condition: none`),
the same pattern as the bigcapital `migration` service. The app keeps running as
uid 1000. On the very first deploy the app may fail once and restart until the
init has run.

## Upgrade

Changing `VIKUNJA_VERSION` is the whole procedure; the app migrates its database on
start. Dump the database and copy the files volume first. Trash holds deleted tasks for
30 days, so a backup is the only way back after that.

## Backup

Tasks and users are all in Postgres, attachments are in `vikunja_files`.

```
pg_dump -U vikunja vikunja
```

run inside the `db` container.

## Healthcheck on `app`

The upstream image has no shell, `curl` or `wget`, so the check runs the binary's own
`vikunja healthcheck` command. After a deploy, `https://<VIKUNJA_DOMAIN>/api/v1/info`
should answer.
