# Changelog

## 2026-07-18

- Initial open-source release as a Claude Code plugin + marketplace.
- Value-blind `merge` and `check` subcommands (stdlib-only Python).
- Merge aborts, by line number only, on content it cannot represent (multi-line quoted values, shell syntax).
- `check` verifies values byte-for-byte inside the script — lost *or changed* values fail.
- BOM- and CRLF-tolerant parsing; new files created `0600` from the first byte.
