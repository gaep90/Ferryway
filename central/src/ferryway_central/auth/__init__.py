"""Authentication: sessions, login with mandatory TOTP, lockout, step-up, CSRF check.

Modules: :mod:`.sessions` (cookie sessions), :mod:`.lockout`, :mod:`.mfa` (TOTP credential,
recovery codes, MFA challenges), :mod:`.flow` (login and MFA steps), :mod:`.deps` (FastAPI
dependencies ``current_user``, ``require_admin``, ``require_step_up``), :mod:`.csrf`.
"""
