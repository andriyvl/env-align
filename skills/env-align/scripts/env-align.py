#!/usr/bin/env python3
"""env-align — rebuild and reconcile env files WITHOUT exposing secret values.

Subcommands
  merge    Write a new env file that adopts the .env.example STRUCTURE (order, sections, comments)
           filled with the CURRENT env file's VALUES. Backs up the target first.
  check    Value-blind proof that every non-empty value in OLD survives unchanged in NEW.
  compare  Value-blind key-by-key comparison of two env files (e.g. local vs server): which keys
           match, differ, or exist on one side only.
  sync     Copy chosen values between two env files (e.g. a stale local .env and the server's),
           key by key, with backups and a built-in value-blind verification. Dry-run by default.
  clean    Value-blind audit of a directory of env files: key names and modes per file, stale backup
           copies (*.bak, *.last-good, *.tmp, ...), loose permissions, and files a manifest doesn't
           declare. A preview unless --apply; --prune deletes the backups, --fix-perms sets 0700/0600.

FILE LOCATIONS
  merge/check/compare/sync accept a local path or a remote file over ssh, written `host:/abs/path`,
  `host:~/path` or `ssh://[user@]host[:port]/abs/path` (host may be an ~/.ssh/config alias). Remote
  content travels only through the ssh pipe into this process's memory; nothing value-bearing is
  written to a local temp file. The remote needs `python3`. ENV_ALIGN_SSH overrides the ssh command
  (default `ssh -o BatchMode=yes`).

SECURITY INVARIANT
  This script may READ values internally, but it MUST NEVER print a value to stdout/stderr. Every
  line it emits is a key name, a count, a path, or fixed prose — safe to appear in a terminal or an
  agent transcript. That is the whole point: the merge happens here so the caller never has to look
  at the secrets.
"""
import argparse
import hashlib
import inspect
import os
import re
import shlex
import stat
import subprocess
import sys
import textwrap

# KEY=value, tolerating leading whitespace and an optional `export ` prefix. Everything after the
# first `=` is the value verbatim (so DATABASE_URL=...&a=b and values containing `#` survive intact).
KEY_RE = re.compile(r"^(\s*)(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")

SECRET_SAFE_MODE = 0o600  # new env files hold secrets → never world-readable
BACKUP_SUFFIXES = (".bak", ".last-good", ".backup", ".old", ".orig", ".tmp", ".copy", "~")
CLEAN_SKIPPED_DIRS = {".git", ".hg", ".svn", "node_modules", ".venv", "__pycache__"}


# ── file access: local and over ssh share ONE implementation ──────────────────────────────────


def env_file_op(op, path, expected_sha=None, data=None):
    """`read` → bytes, or None when absent. `replace` → backup path (None for a new file).

    Shipped verbatim to the remote host over ssh, so it must stay self-contained (stdlib imports
    inside, no module globals). `replace` is compare-and-swap: it refuses when the file no longer
    hashes to `expected_sha` (None = must not exist), because a running service may rewrite its own
    env file (e.g. refreshed credentials) between our read and our write. The backup is created
    exclusively and never overwrites an earlier one — that earlier backup may be the only copy of a
    value someone still needs. Backup and new file keep the original mode and owner, and neither is
    ever readable by others mid-write.
    """
    import hashlib
    import os
    import tempfile
    import time

    if op == "read":
        try:
            with open(path, "rb") as f:
                return f.read()
        except FileNotFoundError:
            return None

    # Write through a symlinked env file (e.g. .env -> ../shared/.env) instead of replacing the link.
    if os.path.islink(path):
        path = os.path.realpath(path)
    try:
        with open(path, "rb") as f:
            current = f.read()
        st = os.stat(path)
    except FileNotFoundError:
        current, st = None, None
    current_sha = None if current is None else hashlib.sha256(current).hexdigest()
    if current_sha != expected_sha:
        raise RuntimeError(f"{path} changed since it was read; nothing was written. Re-run.")
    mode = 0o600 if st is None else st.st_mode & 0o777

    def write_exclusive(fd, payload):
        try:
            os.fchmod(fd, mode)
            if st is not None:
                try:
                    os.fchown(fd, st.st_uid, st.st_gid)
                except PermissionError:
                    pass  # not root: the file stays ours, which is what we had permission to write
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)

    backup = None
    if current is not None:
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        candidates = [path + ".bak"] + [f"{path}.{stamp}{'' if n == 0 else '-' + str(n)}.bak" for n in range(100)]
        for candidate in candidates:
            try:
                fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                continue
            write_exclusive(fd, current)
            backup = candidate
            break
        else:
            raise RuntimeError(f"no free backup name beside {path}; nothing was written")

    directory = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=os.path.basename(path) + ".", suffix=".env-align.tmp")
    try:
        write_exclusive(fd, data)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return backup


_REMOTE_MAIN = """
import hashlib, os, sys
op, path, expected = sys.argv[1], os.path.expanduser(sys.argv[2]), sys.argv[3]
try:
    if op == "read":
        data = env_file_op("read", path)
        if data is None:
            sys.exit(4)
        sys.stdout.buffer.write(data)
    else:
        data = sys.stdin.buffer.read()
        if hashlib.sha256(data).hexdigest() != sys.argv[4]:
            raise RuntimeError(f"incomplete transfer to {path}; nothing was written. Re-run.")
        backup = env_file_op("replace", path, None if expected == "-" else expected, data)
        sys.stdout.write(backup or "")
except Exception as error:  # message only: paths and fixed prose, never file content
    sys.stderr.write(f"{type(error).__name__}: {error}\\n")
    sys.exit(3)
"""


class Location:
    def __init__(self, spec):
        self.spec = spec
        self.host, self.path = _split_remote(spec)
        if self.host is None:
            self.path = os.path.expanduser(self.path)
        self.read_sha = None

    @property
    def is_remote(self):
        return self.host is not None

    def read_text(self, required=True):
        """Content as text (None if absent and not required). Remembers its hash for `replace`."""
        data = self._remote("read") if self.is_remote else env_file_op("read", self.path)
        if data is None:
            if required:
                raise SystemExit(f"error: not found: {self.spec}")
            self.read_sha = None
            return None
        self.read_sha = hashlib.sha256(data).hexdigest()
        try:
            return data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise SystemExit(f"error: {self.spec} is not UTF-8 text; nothing was changed") from None

    def replace_text(self, text):
        """Atomic, compare-and-swap against the last `read_text`. Returns the backup location spec."""
        data = text.encode("utf-8")
        if self.is_remote:
            backup = self._remote("replace", data).decode().strip() or None
            if not backup:
                return None
            return f"ssh://{self.host}{backup}" if self.spec.startswith("ssh://") else f"{self.host}:{backup}"
        try:
            return env_file_op("replace", self.path, self.read_sha, data)
        except RuntimeError as error:
            raise SystemExit(f"error: {error}")

    def _remote(self, op, data=None):
        program = textwrap.dedent(inspect.getsource(env_file_op)) + _REMOTE_MAIN
        expected = self.read_sha if op == "replace" and self.read_sha else "-"
        data_sha = hashlib.sha256(data).hexdigest() if data is not None else "-"
        command = " ".join(shlex.quote(part) for part in ("python3", "-c", program, op, self.path, expected, data_sha))
        ssh = shlex.split(os.environ.get("ENV_ALIGN_SSH", "ssh -o BatchMode=yes"))
        # OpenSSH takes ssh://[user@]host[:port] as the destination itself, port included.
        destination = f"ssh://{self.host}" if self.spec.startswith("ssh://") else self.host
        # An empty stdin for reads: ssh must not consume (or wait on) the caller's terminal input.
        result = subprocess.run([*ssh, destination, command], input=data or b"", capture_output=True)
        if op == "read" and result.returncode == 4:
            return None
        if result.returncode != 0:
            # stderr carries ssh / helper diagnostics (paths, fixed prose), never file content.
            detail = result.stderr.decode(errors="replace").strip() or f"exit {result.returncode}"
            raise SystemExit(f"error: {op} {self.spec} failed: {detail}")
        return result.stdout


def _split_remote(spec):
    if spec.startswith("ssh://"):
        host, slash, path = spec[len("ssh://"):].partition("/")
        if not host or not slash:
            raise SystemExit(f"error: expected ssh://host/abs/path, got {spec}")
        path = "/" + path
    else:
        host, colon, path = spec.partition(":")
        if not (colon and host and "/" not in host and (path.startswith("/") or path.startswith("~"))):
            return None, spec
    if host.startswith("-"):
        raise SystemExit(f"error: a host name can't start with '-': {spec}")  # ssh would read it as an option
    return host, path


# ── parsing ───────────────────────────────────────────────────────────────────────────────────


def _is_comment(line: str) -> bool:
    return line.lstrip().startswith("#")


def _closing_quote_at(text: str, quote: str, start: int) -> int:
    """Index of the first unescaped `quote` in text[start:], or -1."""
    index = start
    while index < len(text):
        if quote == '"' and text[index] == "\\":
            index += 2
            continue
        if text[index] == quote:
            return index
        index += 1
    return -1


def scan_env(text: str):
    """([(first_line, last_line, key, value)], stray_line_numbers), lines 1-based.

    A value that opens a quote and doesn't close it on its line runs on to the line that closes it,
    joined with newlines (PEM keys and the like), so its body lines never pass for KEY=value lines.
    Stray lines are anything else that isn't blank or a comment: shell syntax, or an unquoted value
    spilling over several lines. Their content may be a secret, so callers report numbers only."""
    lines = text.splitlines()
    assignments, stray = [], []
    index = 0
    while index < len(lines):
        line, first = lines[index], index + 1
        index += 1
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m = KEY_RE.match(line)
        if not m:
            stray.append(first)
            continue
        value = m.group(3)
        opened = value.strip()
        if opened[:1] in ("\"", "'") and _closing_quote_at(opened, opened[0], 1) == -1:
            parts, closed = [value], False
            while index < len(lines) and not closed:
                parts.append(lines[index])
                index += 1
                closed = _closing_quote_at(parts[-1], opened[0], 0) != -1
            if not closed:  # the quote runs to the end of the file: nothing after it can be trusted
                stray.extend(range(first, index + 1))
                continue
            value = "\n".join(parts)
        assignments.append((first, index, m.group(2), value))
    return assignments, stray


def parse_values(text: str) -> dict:
    """{KEY: raw_value} for active (non-comment) assignments. Last occurrence wins (dotenv-style)."""
    return {key: value for _, _, key, value in scan_env(text)[0]}


def unparsed_line_numbers(text: str, allow_multiline: bool = False) -> list:
    """Line numbers a reader can't trust (stray lines) and, unless `allow_multiline`, the lines of
    multi-line quoted values too, which a line-based rewrite cannot carry over. Numbers only."""
    assignments, stray = scan_env(text)
    numbers = set(stray)
    if not allow_multiline:
        for first, last, _, _ in assignments:
            if last > first:
                numbers.update(range(first, last + 1))
    return sorted(numbers)


def _refuse_unparsed(label: str, text: str, allow_multiline: bool = False) -> None:
    orphans = unparsed_line_numbers(text, allow_multiline)
    if orphans:
        kind = "KEY=value lines or comments" if allow_multiline else "single-line KEY=value lines or comments"
        print(f"error: {label} line(s) {', '.join(map(str, orphans))} are not {kind}: likely"
              " multi-line values or shell syntax.", file=sys.stderr)
        print("Nothing was changed. Fix those lines by hand first.", file=sys.stderr)
        raise SystemExit(2)


def _block(label, keys):
    print(f"{label:<22} {len(keys):>3}")
    if keys:
        print("   " + ", ".join(keys))


# ── merge / check ─────────────────────────────────────────────────────────────────────────────


def cmd_merge(args) -> int:
    example = Location(args.example)
    env = Location(args.env)
    out = Location(args.out) if args.out else env

    example_text = example.read_text()
    env_text = env.read_text()
    _refuse_unparsed(example.spec, example_text)
    _refuse_unparsed(env.spec, env_text)
    if out is not env:
        out.read_text(required=False)  # arms compare-and-swap for the output path

    env_values = parse_values(env_text)
    template_keys = [key for _, _, key, _ in scan_env(example_text)[0]]

    consumed = set()
    final = {}  # KEY -> value, for the value-blind empty report only
    out_lines = []

    for raw in example_text.splitlines():
        if not _is_comment(raw):
            m = KEY_RE.match(raw)
            if m:
                key = m.group(2)
                if key in env_values:
                    out_lines.append(raw[: m.start(3)] + env_values[key])  # keeps the template's `export `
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

    merged_text = "\n".join(out_lines) + "\n"
    backup = out.replace_text(merged_text)
    if out.read_text() != merged_text:
        print(f"FAIL: {out.spec} does not hold what was written. Restore it from {backup or 'nothing (new file)'}.")
        return 1

    filled = sorted(consumed)
    template_default = sorted(k for k in template_keys if k not in env_values)
    empty_after = sorted(k for k, v in final.items() if v.strip() == "")

    print(f"merged -> {out.spec}" + (f"   (backup: {backup})" if backup else ""))
    print()
    _block("filled from env:", filled)
    _block("template default:", template_default)   # in template, no value in env → left as-is
    _block("carried over:", extras)                  # in env, not in template → appended for review
    _block("empty after merge:", empty_after)        # no value anywhere (expected for unset secrets)
    print()
    print("No values were printed. Review the file and any 'carried over' / backup entries yourself.")
    return 0


def _read_values(location: "Location") -> dict:
    text = location.read_text()
    _refuse_unparsed(location.spec, text, allow_multiline=True)
    return parse_values(text)


def cmd_check(args) -> int:
    old = _read_values(Location(args.old))
    new = _read_values(Location(args.new))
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
        print("\nFAIL: a key that had a value in old is empty, absent, or different in new. Restore from the backup.")
        return 1
    print("\nOK: every value present in old survives unchanged in new. (Key names only were shown.)")
    return 0


# ── compare / sync ────────────────────────────────────────────────────────────────────────────
# An EMPTY value is a value, not a gap: `FEATURE_PROVIDER=` is how an operator switches a feature
# off. So "only on one side" means the key is ABSENT on the other; empty-vs-set is a difference
# that needs a decision, never something to fill in automatically.


def _classify(left: dict, right: dict) -> dict:
    groups = {"same": [], "differ": [], "only_left": [], "only_right": []}
    for key in sorted(set(left) | set(right)):
        if key not in right:
            groups["only_left"].append(key)
        elif key not in left:
            groups["only_right"].append(key)
        elif left[key] == right[key]:
            groups["same"].append(key)
        else:
            groups["differ"].append(key)
    return groups


def _differ_label(key, left, right):
    if left[key].strip() == "":
        return f"{key} (left empty)"
    if right[key].strip() == "":
        return f"{key} (right empty)"
    return key


def cmd_compare(args) -> int:
    left_loc, right_loc = Location(args.left), Location(args.right)
    left, right = _read_values(left_loc), _read_values(right_loc)
    groups = _classify(left, right)
    print(f"left:  {left_loc.spec}")
    print(f"right: {right_loc.spec}")
    print()
    same_empty = [k for k in groups["same"] if left[k].strip() == ""]
    _block("same value:", [k + (" (both empty)" if k in same_empty else "") for k in groups["same"]])
    _block("DIFFERENT value:", [_differ_label(k, left, right) for k in groups["differ"]])
    _block("only in left:", groups["only_left"])
    _block("only in right:", groups["only_right"])
    print()
    print("No values were printed. Values were compared inside the script.")
    return 0 if not (groups["differ"] or groups["only_left"] or groups["only_right"]) else 1


def _keys(values) -> list:
    """`--flag A,B --flag C` → [A, B, C]."""
    return [key.strip() for item in values or [] for key in item.split(",") if key.strip()]


def _apply_assignments(text: str, assignments: dict, source_label: str) -> str:
    """Set each KEY's value in `text`: replace it in place on its effective (last) line, keeping the
    line's own prefix (`export `, spacing); keys the file lacks are appended under a marked header."""
    lines = text.splitlines()
    last_line = {}
    for index, line in enumerate(lines):
        if not _is_comment(line):
            m = KEY_RE.match(line)
            if m:
                last_line[m.group(2)] = (index, m)
    appended = []
    for key, value in assignments.items():
        if key in last_line:
            index, m = last_line[key]
            lines[index] = lines[index][: m.start(3)] + value
        else:
            appended.append(f"{key}={value}")
    if appended:
        lines += ["", f"# ── added by env-align sync from {source_label} ──", *appended]
    return "\n".join(lines) + "\n"


def cmd_sync(args) -> int:
    left_loc, right_loc = Location(args.left), Location(args.right)
    left_text, right_text = left_loc.read_text(), right_loc.read_text()
    _refuse_unparsed(left_loc.spec, left_text)
    _refuse_unparsed(right_loc.spec, right_text)
    left, right = parse_values(left_text), parse_values(right_text)
    groups = _classify(left, right)

    from_left, from_right, keep = set(_keys(args.from_left)), set(_keys(args.from_right)), set(_keys(args.keep))
    errors = []
    for key in sorted((from_left & from_right) | (from_left & keep) | (from_right & keep)):
        errors.append(f"{key} is named in more than one of --from-left / --from-right / --keep")
    for key in sorted(from_left - set(left)):
        errors.append(f"--from-left {key}: the left file has no such key")
    for key in sorted(from_right - set(right)):
        errors.append(f"--from-right {key}: the right file has no such key")
    if errors:
        for error in errors:
            print(f"error: {error}", file=sys.stderr)
        return 2

    to_left, to_right = {}, {}  # KEY -> value to write on that side
    unresolved = []
    for key in groups["differ"]:
        if key in keep:
            continue
        source = "left" if key in from_left else "right" if key in from_right else args.prefer
        if source == "left":
            to_right[key] = left[key]
        elif source == "right":
            to_left[key] = right[key]
        else:
            unresolved.append(key)
    for key in groups["only_left"]:
        if key in keep:
            continue
        if key in from_left or args.fill in ("right", "both"):
            to_right[key] = left[key]
    for key in groups["only_right"]:
        if key in keep:
            continue
        if key in from_right or args.fill in ("left", "both"):
            to_left[key] = right[key]

    def label(assignments, base):
        return [k + (" (+new)" if k not in base else " (set empty)" if v.strip() == "" else "")
                for k, v in sorted(assignments.items())]

    print(f"left:  {left_loc.spec}")
    print(f"right: {right_loc.spec}")
    print(f"mode:  {'APPLY' if args.apply else 'dry run (add --apply to write)'}")
    print()
    _block("already same:", groups["same"])
    _block("right -> left:", label(to_left, left))
    _block("left -> right:", label(to_right, right))
    _block("kept different:", sorted(k for k in groups["differ"] if k in keep))
    _block("UNRESOLVED differ:", [_differ_label(k, left, right) for k in unresolved])
    _block("left only, untouched:", [k for k in groups["only_left"] if k not in to_right])
    _block("right only, untouched:", [k for k in groups["only_right"] if k not in to_left])
    print()

    if not args.apply:
        print("Dry run: nothing was written. No values were printed.")
        return 0
    if not to_left and not to_right:
        print("Nothing to write. No values were printed.")
        return 0

    written = []
    for loc, before, text, assignments, other in (
        (left_loc, left, left_text, to_left, right_loc),
        (right_loc, right, right_text, to_right, left_loc),
    ):
        if not assignments:
            continue
        backup = loc.replace_text(_apply_assignments(text, assignments, other.spec))
        print(f"wrote {loc.spec}   (backup: {backup})")
        written.append((loc, before, assignments))

    # Value-blind verification of what actually landed on disk: every intended key holds exactly the
    # intended value, and every other key is byte-identical to before.
    failed = False
    for loc, before, assignments in written:
        after = parse_values(loc.read_text())
        wrong = sorted(k for k, v in assignments.items() if after.get(k) != v)
        disturbed = sorted(k for k in before if k not in assignments and after.get(k) != before[k])
        extra = sorted(k for k in after if k not in before and k not in assignments)
        if wrong or disturbed or extra:
            failed = True
            print(f"FAIL {loc.spec}: wrong={wrong} disturbed={disturbed} unexpected={extra}")
        else:
            untouched = len(set(before) - set(assignments))
            print(f"verified {loc.spec}: {len(assignments)} key(s) set, {untouched} other key(s) unchanged")
    print()
    if failed:
        print("FAIL: restore from the backup(s) above. No values were printed.")
        return 1
    print("OK. No values were printed. Restart whatever reads these files to pick up the change.")
    return 0


# ── clean ─────────────────────────────────────────────────────────────────────────────────────


def _declared_paths(manifest_path: str) -> set:
    """Relative paths a manifest declares. Each line is one path, or a TSV/CSV row whose first two
    cells are a folder and a file name, as in a deploy manifest (`agent<TAB>file<TAB>...`). A header
    row only declares names no real file has, so it needs no special handling."""
    declared = set()
    with open(manifest_path, encoding="utf-8-sig") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            cells = [cell.strip() for cell in re.split(r"[\t,]", line)]
            if len(cells) >= 2 and cells[1]:
                declared.add(os.path.normpath(os.path.join(cells[0], cells[1])))
                declared.add(os.path.normpath(cells[1]))
            else:
                declared.add(os.path.normpath(cells[0]))
    return declared


def cmd_clean(args) -> int:
    top = os.path.expanduser(args.dir)
    if not os.path.isdir(top):
        print(f"error: directory not found: {args.dir}", file=sys.stderr)
        return 2
    declared = None
    if args.manifest:
        if not os.path.isfile(args.manifest):
            print(f"error: manifest not found: {args.manifest}", file=sys.stderr)
            return 2
        declared = _declared_paths(args.manifest)

    env_files, backups, untracked, not_env, links, perm_fixes = [], [], [], [], [], []

    def note_mode(path, label, st, wanted):
        if args.fix_perms and stat.S_IMODE(st.st_mode) != wanted:
            perm_fixes.append((label, stat.S_IMODE(st.st_mode), wanted, path))

    note_mode(top, "./", os.stat(top), 0o700)
    for root, dirs, files in os.walk(top):
        kept_dirs = []
        for name in sorted(dirs):
            path = os.path.join(root, name)
            st = os.lstat(path)
            if stat.S_ISLNK(st.st_mode):
                links.append(os.path.relpath(path, top) + "/")
            elif name not in CLEAN_SKIPPED_DIRS:
                note_mode(path, os.path.relpath(path, top) + "/", st, 0o700)
                kept_dirs.append(name)
        dirs[:] = kept_dirs

        for name in sorted(files):
            path = os.path.join(root, name)
            rel = os.path.relpath(path, top)
            st = os.lstat(path)
            if stat.S_ISLNK(st.st_mode):
                links.append(rel)  # never chmod or delete through a link: its target may be anywhere
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            if name.endswith(BACKUP_SUFFIXES):
                backups.append((rel, path))
                if not args.prune:
                    note_mode(path, rel, st, SECRET_SAFE_MODE)  # a kept backup holds the same secrets
                continue
            note_mode(path, rel, st, SECRET_SAFE_MODE)
            if declared is not None and os.path.normpath(rel) not in declared and name not in declared:
                untracked.append(rel)
            # Only env-named files: a raw key stored alone in a file (`jwt_secret` holding `AbC...=`)
            # parses as KEY=value, and its "key name" would be the secret itself.
            if not (name == ".env" or name.startswith(".env.") or name.endswith(".env")):
                not_env.append(rel)
                continue
            try:
                with open(path, encoding="utf-8-sig") as handle:
                    text = handle.read()
            except UnicodeDecodeError:
                not_env.append(rel)
                continue
            if unparsed_line_numbers(text, allow_multiline=True):
                not_env.append(rel)  # any key names read from it could be fragments of a secret
                continue
            env_files.append((rel, stat.S_IMODE(st.st_mode), sorted(parse_values(text))))

    if args.apply:
        if args.prune:
            for _, path in backups:
                os.remove(path)
        for _, _, wanted, path in perm_fixes:
            os.chmod(path, wanted)

    print(f"directory: {args.dir}   ({'APPLY' if args.apply else 'preview: add --apply to change anything'})")
    print()
    print(f"files read for key names: {len(env_files)}")
    for rel, mode, keys in env_files:
        print(f"   {rel}   mode {mode:04o}   {len(keys)} key(s)" + (f": {', '.join(keys)}" if keys else ""))
    if not_env:
        _block("other files, keys not read:", sorted(not_env))
    if links:
        _block("symlinks, left alone:", sorted(links))
    if backups:
        verb = ("pruned" if args.apply else "would prune") if args.prune else "kept (add --prune)"
        _block(f"backup copies, {verb}:", sorted(rel for rel, _ in backups))
    if declared is not None:
        _block("not in the manifest:", sorted(untracked))
    if args.fix_perms:
        verb = "fixed" if args.apply else "would fix"
        print(f"permissions, {verb}: {len(perm_fixes)}")
        for label, old, new, _ in sorted(perm_fixes):
            print(f"   {label}   {old:04o} -> {new:04o}")
    print()
    print("No values were printed.")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(
        description="Value-blind env-file alignment. FILE arguments may be local paths or host:/abs/path over ssh.")
    sub = p.add_subparsers(dest="cmd", required=True)

    m = sub.add_parser("merge", help="rewrite env to the example's structure, keeping values")
    m.add_argument("--example", required=True, help="path to .env.example (the template)")
    m.add_argument("--env", required=True, help="path to the real env file (the value source)")
    m.add_argument("--out", help="output path (default: overwrite --env, backing it up)")
    m.set_defaults(func=cmd_merge)

    c = sub.add_parser("check", help="value-blind: confirm no value was lost or changed")
    c.add_argument("--old", required=True, help="the backup (before)")
    c.add_argument("--new", required=True, help="the rewritten env file (after)")
    c.set_defaults(func=cmd_check)

    cp = sub.add_parser("compare", help="value-blind: which keys match, differ, or exist on one side only")
    cp.add_argument("--left", required=True, help="first env file (e.g. the local .env)")
    cp.add_argument("--right", required=True, help="second env file (e.g. host:/srv/app/.env)")
    cp.set_defaults(func=cmd_compare)

    s = sub.add_parser("sync", help="copy chosen values between two env files; dry run unless --apply")
    s.add_argument("--left", required=True, help="first env file (e.g. the local .env)")
    s.add_argument("--right", required=True, help="second env file (e.g. host:/srv/app/.env)")
    s.add_argument("--from-left", action="append", metavar="KEYS",
                   help="comma-separated keys whose LEFT value is copied to the right (repeatable)")
    s.add_argument("--from-right", action="append", metavar="KEYS",
                   help="comma-separated keys whose RIGHT value is copied to the left (repeatable)")
    s.add_argument("--keep", action="append", metavar="KEYS",
                   help="comma-separated keys that legitimately differ per environment; never copied")
    s.add_argument("--prefer", choices=("left", "right"),
                   help="direction for every differing key not named in --from-*/--keep")
    s.add_argument("--fill", choices=("left", "right", "both"),
                   help="also add keys ABSENT on that side, copied from the other side (never --keep keys)")
    s.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    s.set_defaults(func=cmd_sync)

    cl = sub.add_parser("clean", help="value-blind directory audit; preview unless --apply")
    cl.add_argument("--dir", required=True, help="directory of env files (e.g. .env-config/)")
    cl.add_argument("--prune", action="store_true",
                    help="delete backup copies (*.bak, *.last-good, *.old, *.tmp, *~, ...) with --apply")
    cl.add_argument("--fix-perms", action="store_true", help="set 0700 on directories and 0600 on files with --apply")
    cl.add_argument("--manifest", help="file listing the expected files (one path per line, or TSV/CSV folder,file)")
    cl.add_argument("--apply", action="store_true", help="make the changes (default: preview)")
    cl.set_defaults(func=cmd_clean)

    args = p.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
