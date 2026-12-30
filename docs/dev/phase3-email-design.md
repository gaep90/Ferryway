# Alerts by email

Phase 3. The specification lists email among the channels, configured with an SMTP server.
A third kind of channel, `email`, next to Telegram and the webhook: same severities, events,
language, retries and "Send a test".

1. **Parameters**, sealed like the others: server, port, security, user name and password
   (optional), sender, 1 to 20 recipients. The password is never shown back.
2. **Security.** `starttls` (587), `tls` (465) or `none` (25). The certificate is always verified.
   With `starttls`, a server that does not offer it is an error, never a fall back to clear text.
   With `none` a user name is refused: the password would travel in clear.
3. **Stored password** goes only to the server, port, security and user it was entered for; a
   change of any asks for it again (owner decision of 11 Dec, as for the other channels).
4. **Message.** Plain text, the same body as Telegram. Subject: `[Ferryway]` and the first line.
   `Auto-Submitted: auto-generated`, so that automatic replies are not sent back. No definition,
   variable, password or log line, as in every channel. The greeting names the sender's domain,
   not the container.
5. **Outcome.** Accepted by the server for at least one recipient counts as sent: a retry would
   write twice to those who got it. A test reports any refused recipient. A lost answer to `QUIT`
   after the message was accepted is not a failure.
6. **Errors** are fixed codes (`smtp_auth`, `smtp_no_tls`, `smtp_sender`, `smtp_recipient`,
   `smtp_refused`, and the shared `tls`, `timeout`, `unreachable`, `other`). The server's own text is
   never stored or logged.
7. **Library.** Python's `smtplib` in a thread, no new dependency, with the overall deadline of the
   other channels.
8. Revision 0018 widens the check on `alert_channels.kind`, without rebuilding the table on SQLite.

Not included: OAuth sign-in to the mail provider (an app password or a relay is needed there), and
a private certificate authority other than those the central's system trusts.
