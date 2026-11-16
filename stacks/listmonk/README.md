# listmonk

[listmonk](https://listmonk.app), a self-hosted newsletter manager. It sends nothing
itself: each message goes to the SMTP relay set in the admin UI, which is what gets
mail into inboxes.

## First login

listmonk keeps its settings in Postgres, so they are set once in the admin UI at
`https://<LISTMONK_DOMAIN>/admin`, signed in as `ADMIN_USER`. Do this right after the
first deploy: the public subscription page starts on.

Under Settings:

- General: turn off Enable public subscription page. Set Root URL to
  `https://<LISTMONK_DOMAIN>` and Default `from` email to an address verified at the
  SMTP provider.
- SMTP: for SendGrid, `smtp.sendgrid.net`, user `apikey`, password a Mail Send key.
- Performance: keep Message rate under the provider's limit.

Then delete the sample subscribers, lists and campaign the installer seeds.

## Logs

Settings, Logs in the admin UI shows only the last 1000 lines and empties on restart. The
container's output is kept on the node by the json-file driver, capped at `LOG_MAX_FILE`
files of `LOG_MAX_SIZE`. The file is deleted with its container, and a redeploy or a
replaced task is a new container, so it starts empty.

## Upgrade

Changing `LISTMONK_VERSION` is the whole procedure; the `app` command applies pending
upgrades before serving. Dump the database first.

## Backup

Subscribers, lists, campaigns, templates and settings, SMTP password included, are all
in `listmonk_db`; `listmonk_uploads` holds only images uploaded into campaigns.

```
pg_dump -U listmonk listmonk
```

run inside the `db` container.

## Bounces

Bounces need the provider to call back. For SendGrid, turn on Enable bounce processing,
Enable bounce webhooks and Enable SendGrid under Settings, Bounces. Paste the signed
Event Webhook's verification key into SendGrid Key, and point the webhook at
`https://<LISTMONK_DOMAIN>/webhooks/service/sendgrid`.

## Scripts

A script never signs in as the admin. Under Users, Roles, make a role with only
`lists:get_all`, `subscribers:get_all`, `subscribers:manage`, `campaigns:get_all`,
`campaigns:manage_all` and `templates:get`. Then make a user of type API with that role.
The token shows once, so save it where the script reads it. The script sends
`Authorization: token USER:TOKEN`. Tried on v6.2.0: `/api/lists` answers 200 and
`/api/settings` answers 403.

## Unsubscribe check

Do this before a client's first send. Settings, Privacy, Include `List-Unsubscribe`
header must be on. Send one campaign to a test address and read the message headers:
`List-Unsubscribe` holds a link and `List-Unsubscribe-Post` reads
`List-Unsubscribe=One-Click`. Sending that body with POST to the link unsubscribes the
address.

## Message checklist

From the FTC's [CAN-SPAM guide](https://www.ftc.gov/business-guidance/resources/can-spam-act-compliance-guide-business).
Check before each client's campaign:

- From, To and Reply-To are accurate, and the subject says what the message is.
- The message says it is an ad, if it is one.
- The footer has a valid postal address: a street address, or a PO box or private
  mailbox registered with the Postal Service. The default template has none, so add one
  to each client's template.
- The template has the unsubscribe link, easy to see. listmonk does not require it.
- An unsubscribe is honored within 10 business days, and the link works for at least 30
  days after the send.
- Members can still unsubscribe.
- The client answers for what goes out in its name, even though SendGrid sends it.
