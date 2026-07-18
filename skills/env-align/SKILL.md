---
name: env-align
description: >-
  Clean up and align environment files (.env / .env.example) for any project — reorganize the example
  into a tidy, grouped, de-duplicated, well-commented template, then securely rewrite the real .env to
  match that structure while preserving every existing value. Crucially it does this WITHOUT the agent
  ever reading or printing a single secret value, so no credentials leak into the conversation. Use it
  whenever the user wants to tidy, clean up, reorganize, align, sync, or de-duplicate env files, when a
  .env has drifted from its .env.example, when env files are "a mess" or "all over the place", or when
  env structure needs syncing across projects — even if they never say the word "skill".
---

# env-align

Environment files rot. The `.env.example` gets new variables, the real `.env` accumulates leftovers,
duplicates, and dead comments, and the two drift until nobody trusts either. This skill fixes both, in
order: **tidy the template, then reshape the real file to match it — without ever looking at the secrets.**

## The security contract (this is the whole point)

The real env file holds credentials. They must never end up in the conversation, the transcript, or any
file that outlives the session — because that history can be read later by anyone with access to it.

So the rule is absolute:

- **Never read, `cat`, `Read`, `tail`, `head`, or `grep`-with-output the real env file (`.env`, `.env.local`,
  `apps/*/.env`, `.env.bak`, …).** Not to "just check", not to verify, not once. The same goes for any
  other command whose output would echo its content — `diff`, `sort`, `awk`, `sed`, `base64`, editors, …
- `.env.example` (and `.env.sample` / `.env.template`) are **safe to read** — they hold placeholders, not
  secrets, and are committed to git. Read those freely.
- **All value movement happens inside the bundled script** `scripts/env-align.py`. It reads values
  internally and writes them to disk, but every line it prints is a key *name*, a count, or a path —
  never a value. Trust its report; do not go looking behind it.
- If you ever feel you need to see a value to make a decision, you don't — reshape structure by key name,
  and let the user inspect values themselves.

Breaking this contract leaks a live credential into a place it can't be scrubbed from. Treat it as
inviolable.

## Workflow

Run `scripts/env-align.py` with the interpreter directly (`python3 ${CLAUDE_SKILL_DIR}/scripts/env-align.py …`).
It is dependency-free (Python 3 stdlib only).

### Phase 0 — Preflight (safety + discovery)

1. **Find the pair.** Locate the template and the real file (commonly `.env.example` ↔ `.env`, but also
   `.env.sample`, `.env.template`, or per-package files like `apps/bot/.env`). If more than one plausible
   pair exists, ask the user which pair to align — don't guess across packages.
   File *names* don't matter — the script takes explicit paths, so `local.env`, `secrets.conf`,
   `.env.production` all work. File *format* does: content must be dotenv-style `KEY=value` lines.
   For YAML / JSON / TOML config this skill does not apply — say so instead of forcing it.
2. **Confirm the real file is git-ignored.** Run `git check-ignore <real-env>`. If it prints nothing
   (i.e. the file is *tracked* or not ignored), **stop and warn the user**: reshaping a tracked env file
   risks committing secrets. Offer to add it to `.gitignore` first. The `.bak` backup must be ignored too.

### Phase 1 — Order the template (`.env.example`)

This is judgment work on a safe file. Read `.env.example` and rewrite it into something a newcomer could
read top to bottom. (If what you find looks like *real* credentials rather than placeholders — long random
strings, live-looking URLs with passwords — stop and warn the user: their template is leaking secrets into
git, which is a bigger problem than untidy structure.)

- Group related variables under clear section headers; keep a logical order (network/auth → infra →
  services → client).
- Remove duplicates and dead/misleading comments; write a short comment for anything non-obvious (what it
  does, and the safe default).
- **Keep every key** — reordering and commenting only. Never drop a variable the code might read.
- *Optional completeness check:* grep the codebase for how env is read (`process.env.`, `import.meta.env.`,
  `env.`, `os.environ`, `Deno.env`, config loaders) and flag any variable the code uses that the template
  is missing. A template that documents every read is the thing that stops future drift.

Apply the tidy structure to `.env.example` and commit it as normal work (it has no secrets).

### Phase 2 — Securely align the real env

Rewrite the real file to the freshly-ordered template structure, filled with its current values:

```
python3 ${CLAUDE_SKILL_DIR}/scripts/env-align.py merge --example <template> --env <real-env>
```

This backs up the real file to `<real-env>.bak` (preserving its mode), writes the new file adopting the
template's order/sections/comments filled with the existing values, appends any keys that were in the env
but not the template under a clearly-marked "carried over" section (so **no active value is lost**), keeps
the file mode restrictive (`0600` for a new file), and prints a value-blind report.

If the real env contains lines the parser can't represent (multi-line quoted values, shell syntax), the
merge **aborts before touching anything** and reports the offending line numbers — numbers only, never
content. Tell the user which lines to migrate by hand; don't work around the abort.

Read only that report. It tells you, by key name and count: what was `filled from env`, what was left at
`template default`, what was `carried over` (in the env, not in the template), and what is `empty after
merge` (no value anywhere — normal for secrets not yet set).

### Phase 3 — Verify, value-blind

Confirm the rewrite didn't drop a single value:

```
python3 ${CLAUDE_SKILL_DIR}/scripts/env-align.py check --old <real-env>.bak --new <real-env>
```

It reports, by name only, whether every key that had a non-empty value before still has the *identical*
value after (compared inside the script, never printed), and exits non-zero if any value was lost or
changed. If it fails, the `.bak` is the untouched original — restore it.

### Phase 4 — Hand back

Report to the user in names and counts, never values. Specifically call out two things they must review
themselves (because you won't):

- the **carried over** keys — decide whether each belongs in the template or is obsolete;
- anything stashed only in **comments** of the old file (e.g. commented-out alternate keys) — these live in
  `.bak` only; the merge migrates active assignments, not commented ones, so tell the user to check `.bak`
  for anything they still want and move it by hand.

Once they're satisfied, the `.bak` can be deleted.

## Notes on behavior

- **Duplicate keys** in the real env resolve last-wins (matching how most dotenv loaders read a single
  file), so the effective value is the one that survives.
- **Values with `=`, `&`, or `#`** (connection strings, query params) survive intact — everything after the
  first `=` is treated as the value.
- The script writes only to the target file and its `.bak`, both beside the original — it never puts a
  value-bearing file in `/tmp` or any shared location that could outlive the session.
