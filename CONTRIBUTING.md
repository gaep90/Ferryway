# Contributing

External contributions are not accepted yet: the contributor agreement is still being defined.
Issues and discussion are welcome.

## Rule on Arkeep

Ferryway is written from scratch. No code, user-interface text or documentation from the
Arkeep project may enter this repository, neither copied nor translated. Work from ideas,
described in your own words.

## Ground rules

- No value specific to a real installation in code, tests or docs (addresses, names, gateways).
  Examples use invented values (`example.test`, RFC 5737 addresses).
- Secrets (passwords, keys, stack definitions) never appear in logs, error messages, tests or commits.
- Behaviour of restic, rclone, Docker, Compose and Portainer is checked against official
  documentation or with a test; cite the source in the code or in `spikes/`.
- Every change passes `./dev lint` and `./dev test`.
- Code, comments, commit messages and repository docs are in English.
