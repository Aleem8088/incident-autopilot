# Security

This is a personal portfolio project, not a supported product. If you find a security
problem, please open a [private security advisory](https://github.com/Aleem8088/incident-autopilot/security/advisories/new)
rather than a public issue.

Things worth knowing before running it anywhere real:

- The service can change your infrastructure. Keep `AUTOPILOT_DRY_RUN=true` until you
  have read every runbook, and keep `AUTOPILOT_ACTION_ALLOWLIST`,
  `AUTOPILOT_HTTP_ACTION_ALLOWED_HOSTS` and `AUTOPILOT_K8S_ALLOWED_NAMESPACES` as small as possible.
- The webhook token and the API token are separate on purpose. Alertmanager only gets the
  webhook token, which cannot read incidents or approve actions.
- Anyone with the API token can approve actions. There are no per-user identities or roles.
- `/metrics`, `/healthz` and `/readyz` are unauthenticated; keep them on a private network.
- Every token, password and URL in `demo/` is a throwaway demo value.
