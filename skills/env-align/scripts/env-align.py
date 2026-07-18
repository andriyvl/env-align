#!/usr/bin/env python3
"""env-align — rebuild a .env from a template's structure WITHOUT exposing secret values.

Subcommands
  merge   Write a new env file that adopts the .env.example STRUCTURE (order, sections, comments)
          filled with the CURRENT env file's VALUES. Backs up the target first (preserving file
          mode), appends any keys present in the env but absent from the template so no active
          value is lost, and prints a value-blind report (key names + counts only). Aborts before
          touching anything if the env has lines it cannot parse (e.g. multi-line quoted values),
          reporting their line numbers only.

  check   Value-blind comparison of two env files: verify every key that had a non-empty value in
          OLD still has the identical value in NEW (compared internally, never printed). Prints key
          names only, exits 1 on any regression.

SECURITY INVARIANT
  This script may READ values internally, but it MUST NEVER print a value to stdout/stderr. Every
  line it emits is a key name, a count, a path, or fixed prose — safe to appear in a terminal or an
  agent transcript. That is the whole point: the merge happens here so the caller never has to look
  at the secrets.
"""
import argparse
import os
import re
import shutil
import sys

# KEY=value, tolerating leading whitespace and an optional `export ` prefix. Everything after the
# first `=` is the value verbatim (so DATABASE_URL=...&a=b and values containing `#` survive intact).
KEY_RE = re.compile(r"^(\s*)(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")

SECRET_SAFE_MODE = 0o600  # new env files hold secrets → never world-readable


def _is_comment(line: str) -> bool:
    return line.lstrip().startswith("#")


def parse_values(path: str) -> dict:
    """{KEY: raw_value} for active (non-comment) assignments. Last occurrence wins (dotenv-style)."""
    values = {}
    with open(path, "r", encoding="utf-8-sig") as f:
        for line in f:
            if _is_comment(line):
                continue
            m = KEY_RE.match(line.rstrip("\r\n"))
            if m:
                values[m.group(2)] = m.group(3)
    return values


def _example_keys(path: str) -> list:
    keys = []
    with open(path, "r", encoding="utf-8-sig") as f:
        for line in f:
            if _is_comment(line):
                continue
            m = KEY_RE.match(line.rstrip("\r\n"))
            if m:
                keys.append(m.group(2))
    return keys


def unparsed_line_numbers(path: str) -> list:
    """1-based numbers of lines that are neither blank, comment, nor KEY=value — content the merge
    cannot represent (multi-line quoted values, shell syntax). Numbers only, never the content."""
    numbers = []
    with open(path, "r", encoding="utf-8-sig") as f:
        for number, line in enumerate(f, 1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if not KEY_RE.match(line.rstrip("\r\n")):
                numbers.append(number)
    return numbers


def cmd_merge(args) -> int:
    example_path, env_path = args.example, args.env
    out_path = args.out or env_path

    for p in (example_path, env_path):
        if not os.path.isfile(p):
            print(f"error: not found: {p}", file=sys.stderr)
            return 2

    orphans = unparsed_line_numbers(env_path)
    if orphans:
        print(f"error: {env_path} line(s) {', '.join(map(str, orphans))} are neither KEY=value nor"
              " comments — likely multi-line quoted values or shell syntax the merge would corrupt.",
              file=sys.stderr)
        print("Nothing was changed. Migrate those lines by hand first.", file=sys.stderr)
        return 2

    env_values = parse_values(env_path)
    template_keys = _example_keys(example_path)

    consumed = set()
    final = {}  # KEY -> value, for the value-blind empty report only
    out_lines = []

    with open(example_path, "r", encoding="utf-8-sig") as f:
        for line in f:
            raw = line.rstrip("\r\n")
            if not _is_comment(raw):
                m = KEY_RE.match(raw)
                if m:
                    key = m.group(2)
                    if key in env_values:
                        out_lines.append(f"{key}={env_values[key]}")
                        consumed.add(key)
                        final[key] = env_values[key]
                        continue
                    final[key] = m.group(3)  # template's own default
            out_lines.append(raw)

    extras = [k for k in env_values if k not in consumed]
    if extras:
        out_lines += [
            "",
            "# ── carried over from the previous env file (not in the template) ──",
            "# Review these yourself: fold each into the template above, or delete if obsolete.",
        ]
        for k in extras:
            out_lines.append(f"{k}={env_values[k]}")
            final[k] = env_values[k]

    # Preserve the target's permissions across the rewrite; default to 0600 for a brand-new file.
    orig_mode = os.stat(out_path).st_mode & 0o777 if os.path.exists(out_path) else SECRET_SAFE_MODE

    backup_path = None
    if os.path.exists(out_path):
        backup_path = out_path + ".bak"
        shutil.copy2(out_path, backup_path)  # keeps mode + mtime

    # O_CREAT with 0600 so a brand-new file is never world-readable, not even mid-write.
    fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, SECRET_SAFE_MODE)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(out_lines) + "\n")
    os.chmod(out_path, orig_mode)

    filled = sorted(consumed)
    template_default = sorted(k for k in template_keys if k not in env_values)
    empty_after = sorted(k for k, v in final.items() if v.strip() == "")

    def block(label, keys):
        print(f"{label:<22} {len(keys):>3}")
        if keys:
            print("   " + ", ".join(keys))

    print(f"merged -> {out_path}" + (f"   (backup: {backup_path})" if backup_path else ""))
    print(f"new file mode:         {oct(orig_mode)}")
    print()
    block("filled from env:", filled)
    block("template default:", template_default)   # in template, no value in env → left as-is
    block("carried over:", extras)                  # in env, not in template → appended for review
    block("empty after merge:", empty_after)        # no value anywhere (expected for unset secrets)
    print()
    print("No values were printed. Review the file and any 'carried over' / .bak entries yourself.")
    return 0


def cmd_check(args) -> int:
    for p in (args.old, args.new):
        if not os.path.isfile(p):
            print(f"error: not found: {p}", file=sys.stderr)
            return 2

    old = parse_values(args.old)
    new = parse_values(args.new)
    nonempty = lambda d: {k for k, v in d.items() if v.strip() != ""}
    old_ne, new_ne = nonempty(old), nonempty(new)

    lost = sorted(old_ne - new_ne)   # had a value in old, missing/empty in new — a real regression
    changed = sorted(k for k in old_ne & new_ne if old[k] != new[k])  # compared here, never printed
    added = sorted(new_ne - old_ne)

    print(f"old: {args.old}")
    print(f"new: {args.new}")
    print(f"values identical:   {len(old_ne & new_ne) - len(changed):>3} / {len(old_ne)} non-empty keys in old")
    print(f"values LOST:        {len(lost):>3}" + (("   " + ", ".join(lost)) if lost else ""))
    print(f"values CHANGED:     {len(changed):>3}" + (("   " + ", ".join(changed)) if changed else ""))
    print(f"new non-empty keys: {len(added):>3}" + (("   " + ", ".join(added)) if added else ""))
    if lost or changed:
        print("\nFAIL: a key that had a value in old is empty, absent, or different in new. Restore from the .bak.")
        return 1
    print("\nOK: every value present in old survives unchanged in new. (Key names only were shown.)")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="Value-blind env-file alignment.")
    sub = p.add_subparsers(dest="cmd", required=True)

    m = sub.add_parser("merge", help="rewrite env to the example's structure, keeping values")
    m.add_argument("--example", required=True, help="path to .env.example (the template)")
    m.add_argument("--env", required=True, help="path to the real env file (the value source)")
    m.add_argument("--out", help="output path (default: overwrite --env, backing it up to .bak)")
    m.set_defaults(func=cmd_merge)

    c = sub.add_parser("check", help="value-blind: confirm no value was lost or changed")
    c.add_argument("--old", required=True, help="the .bak backup (before)")
    c.add_argument("--new", required=True, help="the rewritten env file (after)")
    c.set_defaults(func=cmd_check)

    args = p.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
