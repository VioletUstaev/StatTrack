# Security policy

StatTrack is a local, single-user prototype and is not suitable for public deployment. It binds to `127.0.0.1`; do not change that, expose the service to a network, or use a tunnel as a workaround for provider redirect requirements.

## Reporting a concern

Do not publish secrets, access tokens, account data, or an unpatched vulnerability in a public issue.

## Safe handling

- Keep `.env` local and never commit or share it.
- Git ignore rules do not prevent force-adding files or protect files already tracked by Git. Review staged changes before every commit. If a secret is committed, revoke or rotate it immediately; deleting the file in a later commit does not remove it from repository history.
- Use only accounts you control and provider-authorized scopes.
- OAuth tokens are held in process memory and are lost when the app stops.
- The SQLite database is local and may contain account post content and metrics; protect or remove it before sharing the computer or project folder.
- The example dashboard is synthetic and should not be presented as live account data.
