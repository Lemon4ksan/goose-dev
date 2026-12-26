# Security policy

## Supported versions

The `main` branch and latest tagged release receive security fixes.

## Reporting a vulnerability

Report security issues privately through GitHub Security Advisories on `Lemon4ksan/goose-dev` rather than opening a public issue.

## Supply-chain practices

- `goose-dev verify-lean` verifies SHA-256 digests on downloaded `hiss` release archives before extraction.
- Reusable workflows pin GitHub Actions to major tags and default to `permissions: contents: read`.
- Zero third-party Python dependencies are required at runtime.
