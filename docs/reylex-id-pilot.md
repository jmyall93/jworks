# REYLEX ID pilot (staging only)

Current production configuration does not declare `REYLEX_ID`. Do not add
this binding to production until the isolated end-to-end pilot passes.

On staging only, bind `REYLEX_ID` to service `reylex-id`, named entrypoint
`JworksIdentity`. Start at `/api/reylex/start`; the broker redirects to
`/api/reylex/callback` on the registered staging origin. The fixed launch
origin is `https://reylex-id.jeffmyall6.workers.dev`. Keep the redeem endpoint
private to the service binding. No D1 migration is required.

The broker assertion must identify a native JWorks company UUID and user UUID;
neither account creation nor role assignment occurs here. The pilot rejects
owner accounts, inactive companies, disabled memberships, and a user with
more than one membership (even a disabled additional one). The native 30-minute
session stays pinned to that company and rechecks current access every request.
The existing password sign-in and logout behavior remains unchanged.

Run `python tests/reylex_identity_smoke.py` for a disposable SQLite mock of
the broker and JWorks endpoints. Validate again using two staging Workers and
disposable D1 data; this is not a live Cloudflare sign-in test.
