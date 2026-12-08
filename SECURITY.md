# Security

Report problems privately through GitHub's "Report a vulnerability" on this repository.

## Design

- The API key is sent only in the `X-API-Key` header, never in a URL, and is never logged.
- Only files whose real path resolves inside `BOOKS_DIR` are opened, so a path from the API
  can't lead it to write anywhere else.
- A repaired EPUB replaces the original only after it passes a CRC and structure check.
  If anything fails, the original is left untouched.
- The container runs as an unprivileged user and needs no published port. The suggested compose
  file adds a read-only root, no capabilities and no new privileges.
- No third-party Python packages.

CI runs the tests and fuzz tests, ruff, bandit, a gitleaks secret scan, Snyk Code and a Trivy
image scan on every push and weekly. Dependabot watches the base image and GitHub Actions.
Bandit check skipped on purpose: B310 (the URL comes from the operator's own configuration).
