# Security

## Reporting vulnerabilities

If you discover a security issue, please report it privately to the repository maintainers rather than opening a public issue.

## Secrets and configuration

- Never commit `config/settings.yaml`, `.env`, or files containing API keys, passwords, or internal URLs.
- Use `config/settings.yaml.example` and `.env.example` as templates only.
- LLM API keys should be supplied via environment variables (`*_env` fields in settings) or a local untracked `.env` file.

## Runtime artifacts

Test runs may write screenshots, DOM snapshots, and prompt logs under `output/ui_test/`. Review and scrub these directories before sharing logs externally.
