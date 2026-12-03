# Security Policy

## Local-First Security Architecture

Typbook is designed as a single-user, local-first publishing tool. Its built-in Web Workbench (`typbook ui`) enforces defense-in-depth protections for localhost operation:

- **Loopback-only binding by default**: `typbook ui` binds strictly to `127.0.0.1` unless explicitly overridden.
- **Per-session high-entropy token**: Each startup generates a fresh cryptographic session token (`secrets.token_urlsafe(24)`). Opening the printed URL sets an `HttpOnly; SameSite=Strict` cookie and redirects to `/`.
- **CSRF & DNS-rebinding guards**: All `/api/*` endpoints verify the session token (cookie, `X-Typbook-Token` header, or query token for images/SSE), reject non-local `Host` headers, and validate same-origin `Origin` headers. Unauthorized requests receive `HTTP 403`.
- **Zero-disk credential policy**: API keys are read from process environment variables or stored exclusively in process memory when entered in the workbench settings drawer. Keys are never written to disk configuration files, never returned in API responses, and redacted from error logs and terminal output.
- **Archive & input hardening**: Native EPUB and DOCX importers validate against ZIP-slip path traversal (`..` / absolute paths), enforce per-entry decompression limits, and reject DRM-encrypted content files.

## Supported Versions

Security fixes are maintained on the latest `1.x` release line.

| Version | Supported |
| --- | --- |
| `1.0.x` | Yes |
| `< 1.0` | No |

## Reporting a Vulnerability

If you discover a security vulnerability (such as authentication bypass, secret leakage, path traversal, XSS/injection in the Web Workbench, or archive parser DoS):

1. **Do not** open a public issue with exploit details.
2. Use GitHub's **Private Vulnerability Reporting** ("Security" tab -> "Report a vulnerability") if enabled on the repository, or contact the repository maintainer privately.
3. Please include:
   - A clear description of the vulnerability and affected component/file.
   - Minimal offline reproduction steps.
   - Potential impact and any suggested remediation.

We aim to acknowledge reports within 72 hours and publish a fix promptly once verified.
