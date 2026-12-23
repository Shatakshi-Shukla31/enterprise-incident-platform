# Password recovery

Select **Forgot password?** on either the User or Admin sign-in screen. Enter the
account email, open the emailed link, enter and confirm a new password, then sign
in normally. Resetting a password signs out all previous sessions immediately.

Links expire after 30 minutes by default, work once, and are stored only as hashes.
Requesting another link invalidates the previous link. Requests are rate limited
per IP, with a persistent per-account cooldown. Requests for unknown, inactive, or
the shared demo account receive the same response without sending a reset link.

## Local development

No paid service or real email credentials are needed. With no email provider
configured and `ENVIRONMENT=development`, emails are written to private `.eml`
files in `dev/.local/mail/`. Open the newest reset email in VS Code or a mail app
and follow its link. These files contain private reset links, are ignored by Git,
and have no public HTTP endpoint.

Set `APP_BASE_URL=http://127.0.0.1:8010` for the built local app, or
`APP_BASE_URL=http://localhost:5173` when using Vite. The reset page removes the
token from the address bar after opening it. Refreshing that page requires
reopening the original email link.

## Hosted email delivery

Set the following environment variables on your backend host. Never put these
keys in frontend `VITE_*` variables or commit real credentials.

For Resend:

```dotenv
APP_BASE_URL=https://your-public-website.example
EMAIL_PROVIDER=resend
RESEND_API_KEY=your-private-key
EMAIL_FROM=Incident Platform <support@your-verified-domain.example>
```

Verify a sending domain in the provider before sending to arbitrary users. Resend's
test sender is limited and is not a substitute for a verified production sender.
See the [Resend email API](https://resend.com/docs/api-reference/emails/send-email).

Alternatively, use SMTP with a host that permits outbound SMTP:

```dotenv
APP_BASE_URL=https://your-public-website.example
EMAIL_PROVIDER=smtp
SMTP_HOST=smtp.your-provider.example
SMTP_PORT=587
SMTP_SECURITY=starttls
SMTP_USERNAME=your-username
SMTP_PASSWORD=your-private-password
EMAIL_FROM=Incident Platform <support@your-verified-domain.example>
```

For implicit TLS on port 465 use `SMTP_SECURITY=ssl`. TLS certificate verification
is enabled for both SMTP modes. Render Free blocks the usual SMTP ports, so use
an HTTPS email API there; see [Render Free limitations](https://render.com/docs/free).

Production never writes reset emails to a local file. Until a real email service
and an HTTPS `APP_BASE_URL` are configured, recovery returns a generic 503 message
for every email address. Other application features continue working.

The API returns its accepted response before looking up the account or delivering
email. Delivery failures are recorded without the email address, link, or token.
SMTP/HTTP delivery is best effort; this feature does not include a durable mail
queue, so a failed request may need to be retried after the cooldown.

## Troubleshoot a missing email

The public "Check your email" message does not confirm delivery. It is deliberately
identical for registered and unknown accounts. Start with Resend's **Logs** page,
where rejected API requests can appear without a sent-email entry.

Render application logs include a fixed diagnostic label and HTTP status for
provider errors, without copying email addresses, API keys, reset links, or raw
provider responses:

- `api_key_invalid`: replace the Render API key value with an active Resend key.
- `test_recipient_not_allowed`: use the exact email associated with the Resend
  account for the onboarding sender, or verify your own sending domain.
- `sender_domain_not_verified`: check `EMAIL_FROM` against your verified domain;
  use `onboarding@resend.dev` only for the supported self-test.
- `api_key_inactive` / `api_key_permissions`: check key status and sending scope.
- `email_quota_exceeded` / `provider_rate_limited`: check provider sending limits.
- `provider_unavailable`: check the email provider's service status and retry later.

After changing environment variables, deploy those settings before retrying. Wait
at least 60 seconds between requests for the same account. The generic public
response and single-use token protection remain the same when delivery fails.

## API

- `POST /api/v1/auth/forgot-password`: `{ "email": "person@example.org" }`.
  Returns 202 and a generic message; never returns a token.
- `POST /api/v1/auth/reset-password`: `{ "token": "secret-from-email", "new_password": "at-least-12-characters" }`.
  Returns a success message, clears the refresh cookie, and requires normal sign-in.

Apply migration `0003` with `python -m alembic upgrade head` before starting the
updated backend. The single-process launcher applies migrations automatically.

The flow follows the [OWASP forgot-password guidance](https://cheatsheetseries.owasp.org/cheatsheets/Forgot_Password_Cheat_Sheet.html).
