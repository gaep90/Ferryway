# Changelog

All notable changes are listed here. Versions follow major.minor.patch.

## 0.1.0

First version, an early one: keep another backup of data you cannot afford to lose.

- **Nodes and agents:** one agent container per Docker host, enrolled with one command or through
  Portainer, connected to the central over mutual TLS. Agents run a closed list of operations.
- **Inventory and definitions:** Compose projects, Portainer stacks and standalone containers,
  with their volumes, bind folders, networks and images. Definitions are stored encrypted.
- **Destinations:** local or NFS folder, SMB, SFTP, FTP/FTPS and S3, append-only for the nodes.
- **Backups in two passes:** a first copy while the stack is on, then a short stop to copy only
  what changed. Scheduled rounds, heartbeat address, optional full read while stopped.
- **Retention and checks:** rules per stack, weekly clean-up and repository checks.
- **Restore:** in place after a safety copy, into new volumes, or the whole stack on another node.
- **Recovery:** encrypted copy of the catalog next to the backups, and an offline tool that needs
  only the master key.
- **Users and alerts:** two roles, mandatory two-factor sign-in, audit log, Telegram and webhook.
- **Web interface** in English and Italian, with three Overview layouts chosen by each user.
