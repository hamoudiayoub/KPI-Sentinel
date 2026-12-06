# Security policy

## Reporting a vulnerability

Please do not open a public issue for a security problem. Report it privately through GitHub: **Security → Report a vulnerability** on this repository.

Include what you found, the affected component (for example `platform-api` or the Debezium configuration), the steps to reproduce, and the impact you expect. You will get an answer within a week, and a fix or a mitigation plan once the report is confirmed.

## Supported versions

The project is under active development: only the latest commit of `main` is supported.

## What is in place

- Secrets never enter the repository: local credentials live in `infra/compose/.env`, which Git ignores, and every value in `.env.example` is a dummy.
- Pre-commit hooks and CI scan for secrets with gitleaks, on the whole history.
- Trivy scans dependencies, configuration and the project's container images; CI fails on critical vulnerabilities that have a fix.
- CodeQL analyzes the code and the workflows.
- Dependabot proposes dependency updates every week.
- GitHub Actions are pinned by commit SHA, with read-only permissions by default.
- Every service port of the local stack is bound to `127.0.0.1`.
