# Changelog

All notable changes to EduBrain / ocsjs-ai-answer-service are documented here.

## [Unreleased]

### Changed
- Persist the UTC daily AI call budget in SQLite so restarts and multiple workers share one atomic limit.

### Reliability
- Use bounded jittered backoff for provider connection failures and honor valid Retry-After headers for 429/5xx responses.
- Fail fast instead of retrying before an upstream Retry-After delay longer than the synchronous request budget.

### Added
- Repository security disclosure and ownership guidance.
- Cross-platform automated regression checks for service safety, portable foundations, offline assets and browser logic.

### Security
- CI must use synthetic credentials and mock providers only. Never load or print developer `.env` files or live credentials.
