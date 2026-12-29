# API tokens and OIDC sign-in (phase 3)

Status: both written (central, web, manual); OIDC proven with Dex (`./dev py-test-oidc`). Everything here is a proposal, open to the owner's
review, except what the specification already fixes (tokens start read-only; identity is kept apart
from credentials).

## API tokens

1. A token reads, never writes: only `GET` and `HEAD`, with what an **observer** sees. No stack
   definition, no audit log, no notification channel, no download of a copy.
2. Sent as `Authorization: Bearer fwt_...`. A request with this header never falls back to the
   session cookie. Only the SHA-256 of the token is stored; the token is shown once.
3. Administrators create and revoke them, with a step-up code. A name and an expiry: 30, 90 or 365
   days (default 90), or none.
4. A token stops with its creator: disabled user, no token. A creator who becomes an observer
   changes nothing, the token was already read-only.
5. `last_used_at` is written at most once a minute. Creation and revocation are in the audit log,
   refused writes as `auth.forbidden` with reason `api_token`.
6. A revoked token stays in the list as revoked; expired ones too.

## OIDC sign-in

1. Only users that already exist in Ferryway sign in; an unknown external account is refused and
   nothing is created. (Asked to the owner on 29 Dec, no answer yet.)
2. The external account replaces the **password** only. The Ferryway code stays: two-factor sign-in
   is mandatory for everyone (owner, 10 Dec), and sensitive actions keep asking for a code.
3. Linking: a user signed in with the password links the external account in Settings, with a
   code. Never by matching usernames or emails, which the provider's users may be able to change.
   The user or an administrator removes the link.
4. The role stays in Ferryway; claims of the provider never change it. The password keeps working,
   so that a provider that is down locks nobody out.
5. One provider, set by an administrator with a code: name of the button, issuer, client ID, client
   secret (encrypted like the other secrets), on/off. The issuer must be `https`.
6. Authorization code flow with PKCE (S256), `state` and `nonce`, kept in an encrypted cookie for
   10 minutes. The ID token comes straight from the token endpoint over verified TLS, which OpenID
   Connect Core 3.1.3.7 (point 6) accepts in place of its signature; `iss`, `aud`, `azp`, `exp`, `iat`
   and `nonce` are checked. Scope: `openid` only. No token of the provider is kept.
7. The provider sends the browser to `/login/oidc`, a page of the web interface, which posts the code
   to the central: the answer is the same as after a correct password.
