# Changelog

## 2026-12-01

- `clean` audits a folder of secret files value-blind: key names and modes per file, stale backup copies, loose permissions, files a manifest doesn't list. It previews unless `--apply`; `--prune` deletes the backups and `--fix-perms` sets `0700` / `0600`. Key names come only from env-named files in env format; every other file is listed by name only. Symlinks are left alone, `.git` and `node_modules` are not walked.
- Multi-line quoted values (PEM keys and the like) are read whole. `check` and `compare` now catch a change inside the body, and a body line can no longer be reported as a key name. `merge` and `sync` refuse them, in the template too, even when the following lines look blank or like comments. Every command refuses a file with lines that aren't `KEY=value` or comments, or a quote left open to the end of the file.
- Writes to a server are checked end to end: if the ssh transfer is cut short, nothing is written. `merge` re-reads the file after writing and fails loudly if it doesn't match.
- ssh no longer reads the caller's terminal input, and a host name starting with `-` is refused.
- `merge` keeps a template line's `export ` prefix.
- A symlinked env file is written through and stays a symlink.
- Server paths accept `host:~/path` and `ssh://user@host:port/path`.
- A file that isn't UTF-8 is refused with a one-line error instead of a traceback.
- Tests: `python3 -m unittest discover tests`. Every test also fails if a secret value reaches the output.
- Author is Andriy Viychuk; the README has a screenshot, requirements and a privacy note.

## 2026-10-17

- `compare` and `sync` subcommands reconcile two env files, typically a local `.env` and a server's. `compare` reports key by key whether values match, differ, or exist on one side only. `sync` copies values in the direction chosen for each key (`--from-left`, `--from-right`, `--keep`, `--prefer`, `--fill`). It is a dry run until `--apply`, and after writing it verifies every key on disk. An empty value counts as a deliberate value, never as a gap to fill.
- `merge`, `check`, `compare`, and `sync` accept `host:/abs/path` and `ssh://host/abs/path`. They need `python3` on the remote, and `ENV_ALIGN_SSH` overrides the ssh command.
- All writes are atomic and compare-and-swap: a write is refused if the file changed since it was read. They keep the original mode and owner.
- Backups no longer overwrite each other. When `.bak` is taken, the backup gets a timestamped name.

## 2026-07-18

- Initial open-source release as a Claude Code plugin + marketplace.
- Value-blind `merge` and `check` subcommands (stdlib-only Python).
- Merge aborts, by line number only, on content it cannot represent (multi-line quoted values, shell syntax).
- `check` verifies values byte-for-byte inside the script — lost *or changed* values fail.
- BOM- and CRLF-tolerant parsing; new files created `0600` from the first byte.
