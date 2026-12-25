# Authentik

IAM candidate. Evaluation criteria: [docs/needs/iam.md](../../docs/needs/iam.md).

## Forced password change

authentik has no per-user must-change flag. `blueprints/force-password-reset.yaml`
implements the vendor's substitute. Set the user attribute `reset_password` and the
person is prompted at next login; the flag clears once they have changed it.

```
PATCH /api/v3/core/users/<pk>/   {"attributes": {"reset_password": true}}
```

## Set-password links

The blueprint adds a recovery flow with two entry points:

| Route | Started by | Needs mail |
|---|---|---|
| `POST /api/v3/core/users/<pk>/recovery/` | an admin, returns the link | no |
| the login page's recovery link | the person | yes |

## Two-factor sign-in

`blueprints/mfa-gate.yaml` sets the stock authentication flow's validation stage to
`configure`, so a user with no authenticator is sent to TOTP setup after the password
instead of straight in. It applies the stock blueprints it depends on first, so it
holds from the first boot.

After a deploy, check that `akadmin` is asked to set up an authenticator.

## First admins

`ADMIN_EMAIL` and `ADMIN_PASSWORD` create `akadmin` on first boot only. Add people to
the `authentik Admins` group. Creating an account sends no mail; each person sets a
password from the login page's recovery link and then enrols an authenticator.

## Locked out, without mail

- One admin lost the phone: another admin deletes the old device and issues a
  recovery link.
- Every admin is locked out: in the `server` container run
  `ak create_recovery_key 10 akadmin` and open the one-time link it prints.

## Backup and restore

The `backup` service writes two files a day into the `authentik-backups` volume and
keeps 14 days: `authentik-DATE.sql.gz` (users, flows, groups, app settings) and
`authentik-DATE.data.tar.gz` (uploaded files). Its health check fails after 26 hours
without a new dump. That volume is on the same disk as the database, so it covers a
bad change, not a lost server. For that, turn on `offsite`.

A restore also needs the same `SECRET_KEY`, which is in no backup. Keep it, and the
`offsite` passphrase, somewhere other than this server.

To restore, scale `server` and `worker` to 0. In the `backup` container, keep what is
there now (if the database still opens) under another name, then load the day you want:

```
pg_dump -Z 6 -f /backups/before-restore.sql.gz
dropdb --if-exists --force authentik
createdb -O authentik authentik
gunzip -c /backups/authentik-DATE.sql.gz | psql -q -v ON_ERROR_STOP=1 -d authentik
```

Uploaded files are restored while both are still at 0, from a one-off container of the
`db` image with the stack's `authentik-data` volume at `/data` and `authentik-backups`
at `/backups`:

```
tar -xzf /backups/authentik-DATE.data.tar.gz -C /data
```

Then scale both back up. To get files back from the bucket first, run
`rclone copy sealed: /some/dir` with the same settings `offsite` uses.

## Removing

Removing the stack keeps the `authentik-db` and `authentik-data` volumes. Delete them
only to start over.
