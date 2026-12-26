# mail-count

Counts what each app sends through Resend. `relay` passes SMTP through and records time, app,
kind, recipient count and sent or refused. `totals` writes a daily table into the alert user's
Nextcloud files and raises a Nextcloud notification at 50 and 80 recipients in a UTC day.

## Pointing an app at it

Host `mail-count`, the app's port from `APPS`, TLS off. The app keeps its own Resend user and
password; the relay passes them on over TLS.

| App | Settings |
|---|---|
| nextcloud | `mail_smtphost`, `mail_smtpport`, `mail_smtpsecure` empty |
| authentik | `AUTHENTIK_EMAIL__HOST`, `__PORT`, `__USE_TLS=false` |
| bigcapital | `MAIL_HOST`, `MAIL_PORT`, `MAIL_SECURE=false` |

An app whose own network is shared with other tenants joins `<stack>_mail_count` instead.

If the relay is down, mail from every app pointed at it fails. Point them back at
`smtp.resend.com:587` with TLS on to send again.

## Not counted

Received mail, anything sent over Resend's HTTP API, and senders not pointed here.

Apps in `NOT_COUNTED` show on the page as "not counted yet", never as zero. Take an app out of
that list when it is pointed here.

## Sharing the totals

Share the `Email counts` folder once, from the alert user's Files page.
