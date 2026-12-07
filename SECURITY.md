# Security Policy

Lannotex is a **local-first application**: it makes no network requests and never
uploads your images or annotations. We still take security seriously.

## Reporting a vulnerability

Please **do not** open a public issue for security problems. Use GitHub's
private vulnerability reporting instead: open the repository's **Security** tab
and choose **Report a vulnerability**
(<https://github.com/Lourdhu02/Lannotex/security/advisories/new>). Include:

- A description of the vulnerability and the affected versions.
- Steps to reproduce, including any project/sample data needed.
- Impact assessment, if you have one.

We will acknowledge receipt within 48 hours and work with you on a fix and
disclosure timeline. Reports are handled confidentially.

## Security-relevant design notes

- Annotation and image data never leaves the machine; exports are written to a
  folder the user chooses.
- SQLite connections use WAL mode and `synchronous=FULL` to protect data integrity.
- Labelme import validates image dimensions against the annotation metadata and
  rejects mismatches before writing anything.
- `PRAGMA integrity_check` is run before restoring any backup.
- Team hosting is the one feature that listens on the network, and only after you start
  it. Every request needs a per-reviewer bearer token, stored on the host as a SHA-256
  hash; tokens and image names are never logged. Images are addressed by project id, never
  by path. The host drops idle connections after 15 seconds, caps connections per computer
  and in total, bounds request size and polygon complexity, and runs TLS handshakes off the
  accept loop. `--cert` without `--key` (or the reverse) is refused rather than served as
  plain HTTP. Plain HTTP hosting is meant for a trusted LAN or VPN; see
  [docs/TEAM.md](docs/TEAM.md).
