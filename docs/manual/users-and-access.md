# Users and access

Local accounts, optional OIDC sign-in, two roles, mandatory two-factor sign-in, confirmation codes for sensitive
actions, typed names for destructive ones, and an audit log of everything.

## Roles

| Role | Can do |
| --- | --- |
| **Administrator** | Everything, including users, nodes, destinations, rounds, restores and the audit log |
| **Observer** | Sees status, nodes, stacks, copies, rounds, activity, restores and alerts. Cannot change anything or start operations. Never sees stack definitions and has no access to the audit log or to the notification channels |

Use the observer role for people who only need to watch. Keep at least two administrators, so
that one can reset the other's two-factor sign-in.

## Signing in

1. Enter your username and password.
2. Enter the 6-digit code from your authenticator app, or choose **Use a recovery code
   instead**.

- At your first sign-in (a new account, or after an administrator reset your two-factor sign-in)
  Ferryway asks you to set up two-factor sign-in, then shows your recovery codes.
- After 5 failed attempts in a row (wrong password, wrong sign-in code or wrong confirmation
  code) the account is locked for 5 minutes, and the alert **Repeated failed sign-ins** opens.
  Too many failed sign-ins in a short time from one address, or on the whole central, are also
  refused for a while.
- A session ends after 30 minutes without activity, and in any case 12 hours after sign-in.
  Pages that refresh themselves do not keep a session alive. **Sign out** ends it at once.

Signing in needs HTTPS: see the [installation guide](../install.md#reverse-proxy-for-the-web-interface).

## Sign-in with OIDC

Users can sign in with their account of an OpenID Connect service, such as Authentik or Keycloak,
instead of the Ferryway password. Ferryway's two-factor code is still asked.

1. In the service, create a confidential client with the authorization code flow. Register the
   return address shown in **Settings → OIDC sign-in**: the address of your Ferryway followed by
   `/login/oidc`.
2. An administrator enters issuer, client ID and client secret there. The issuer must use `https`; for a
   certificate of a private authority, paste that authority. Ferryway saves only if the service
   answers.
3. New users sign in with the service's button. The first time, Ferryway creates their user and has
   them set up two-factor sign-in.
4. Users who already have a Ferryway password sign in with it once, then choose **Settings → Sign-in
   with …** and **Link account**.

- **Anyone the service lets into this client gets in.** Restrict the client there to the people you
  want, above all with a public service, or switch off **Create new users at their first sign-in**:
  then only linked users get in.
- New users are observers. An administrator changes the role on the Users page; the service never does.
- The username comes from the service (`preferred_username`, else the email address, else the name).
  If Ferryway already has a user with that name, the sign-in is refused: nobody gets an existing user
  by taking its name.
- Users created this way have no password, and get in only while the service works. Keep at least one
  administrator with a password. The password of the other users keeps working.
- To keep someone out, disable the user in Ferryway. Removing them from the service closes neither
  their Ferryway password nor a session that is already open.
- An administrator can unlink the account of a user who has a password.

## Two-factor sign-in and recovery codes

Two-factor sign-in is mandatory for every account. Ferryway uses time-based 6-digit codes (TOTP,
30 seconds); any authenticator app or password manager that supports them works. Scan the QR
code, or type the key shown if you cannot scan.

When you set up two-factor sign-in you get **10 recovery codes**, shown once. Store them
somewhere safe, away from the device with your authenticator.

- Each code lets you **sign in** once, instead of the app code.
- Recovery codes are **not accepted as confirmation codes** for sensitive actions: those always
  need the authenticator app.
- You cannot generate new codes yourself. If you lost your authenticator or used up your codes,
  sign in with a remaining code (if any) and ask another administrator to **Reset two-factor**
  on your account; you then set it up again at the next sign-in.

## Confirmation codes (step-up)

Sensitive actions ask for a fresh code from your authenticator app, even though you are signed
in. This limits what a stolen session can do.

- A code is accepted once: if you have just used it, wait for the next one.
- Wrong codes count towards the 5-attempt lockout.
- If the action is refused for another reason (for example a name already taken), the same code
  can be used again for the retry.

Actions that ask for a code:

- users: create a user, change a role, disable or enable a user, reset a user's two-factor
  sign-in; change your own password; link or unlink an external account; the OIDC sign-in
  settings;
- nodes: create a command to add a node, install an agent through Portainer, revoke or delete a
  node; change the node settings (automatic agent updates; the rest API only);
- Portainer: add, change or delete an instance;
- destinations: add, change, disable or enable, delete; move a stack and its copies to another
  destination; make a second destination the main one;
- definitions: **Show in clear**, **Download**;
- restore: start an **In place** or **Full stack on another node** restore, **Start the stack
  as it is**, close a restore's node operation as failed;
- copies: open a copy to browse it, delete a copy, delete an unknown copy; close an operation whose outcome is unknown;
- API tokens: create, revoke;
- recovery: confirm that the old central is off, after a rebuild from the catalog copy.

Editing a notification channel does not ask for a code (see [Alerts](alerts.md#secrets-of-a-channel)).

## API tokens

For scripts and monitoring tools: **Settings → API tokens**, administrators only, with a
confirmation code. The token is shown once; send it in the `Authorization` header:

```bash
curl -H "Authorization: Bearer $FERRYWAY_TOKEN" https://ferryway.example.test/api/v1/nodes
```

- A token only reads, and only what an observer sees.
- It expires after 30, 90 or 365 days, or never. It also stops when you revoke it or when the
  administrator who created it is disabled.
- Keep it out of scripts and of the shell history: anyone who has it can read your installation.

## Typed names

Actions that delete or overwrite something also ask you to type the name of what they act on:
revoke or delete a node; remove a missing stack from the list; delete a destination, a Portainer
instance, a notification channel or a round; move a stack and its copies to another
destination; make a second destination the main one; start an **In place** or **Full stack on another node** restore; **Start the stack
as it is**; forget what a restore left on the original node; close an operation as failed;
delete a copy or an unknown copy; save retention rules that remove copies the current rules keep;
prune a repository to verify.

## Managing users (administrators)

On **Users**, every change asks for a fresh code.

- **New user**: username, temporary password (at least 12 characters), role and language. Send
  the password through a private channel. The user sets up two-factor sign-in at first sign-in.
- **Change role**: administrator or observer.
- **Disable** / **Enable**: a disabled user cannot sign in and their sessions end at once.
- **Reset two-factor**: removes the user's authenticator and recovery codes and ends their
  sessions; they set up two-factor sign-in again at the next sign-in.
- At least one enabled administrator must remain: the last one cannot be demoted or disabled.
- Your own account cannot be changed on this page; use **Settings**.

The column **Two-factor** shows **Active** or **At first sign-in**.

## Your settings

**Settings** holds your own preferences, and the installation settings administrators manage:

- **Language**: stored with your account, on every device.
- **Theme**: same as system, light or dark; stored in this browser only.
- **Password**: needs your current password and a fresh code. Changing it signs out your other
  sessions. Passwords have 12 to 1024 characters; a sentence of several words is easy to
  remember and hard to guess.
- **Portainer**: the registered Portainer instances ([installation guide](../install.md#add-a-node-through-portainer)).
- **Catalog copy** (administrators): see [Catalog copy and recovery](recovery.md).
- **Maintenance**: the maintenance window, the default retention and the maintenance passes
  (see [Retention and integrity checks](retention-and-checks.md)).

## Audit log

**Audit log** (administrators only) records every user action and every automatic action: when,
who (or **System**), what, on which target, from which address, with which result (**Success**,
**Failure** or **Denied**), plus details that never contain secrets. Entries cannot be changed or
deleted by hand.

- **Filters**: user, action (for example `user.create`), result, and a date range.
- **Export**: CSV or JSON of the filtered entries. Exports are recorded in the log too.
- **Retention**: entries older than 365 days are removed automatically, and each removal is
  recorded.

Actions are named by area, for example `auth.login`, `user.create`, `node.revoke`,
`definition.reveal`, `audit.export`. The audit log is part of the catalog copy, so it survives a
rebuild of the central.

The client address comes from your reverse proxy: set `FERRYWAY_TRUSTED_PROXIES` correctly (see
the [installation guide](../install.md#environment-variables-of-the-app-service)).
