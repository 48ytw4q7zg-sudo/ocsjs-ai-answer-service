# Security Policy

## Reporting a vulnerability

Do not post API keys, provider credentials, access tokens, private configuration files, or exploit details in a public issue.

Use GitHub private vulnerability reporting / Security Advisories for this repository when available. Otherwise, contact the repository owner privately through the GitHub profile for `48ytw4q7zg-sudo`. Provide the affected commit/release, a minimal reproduction, impact, and sanitized logs.

Reports are reviewed on a best-effort basis; no fixed response or remediation SLA is promised.

## Scope and sensitive data

This service handles question payloads, generated answers, provider endpoints, API credentials, access tokens, and optional dashboard/session data. Never commit `.env`, live provider settings, real credentials, user-submitted questions, private answer logs, or unredacted portable-app data.

Use synthetic fixtures and mock providers for CI. Keep access control enabled for non-loopback or reverse-proxy deployments. Do not run live provider calls in pull-request tests, and do not attach private user content to public bug reports.
