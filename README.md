# env-align

A [Claude Code](https://claude.com/claude-code) skill that cleans up and aligns environment files — `.env` against `.env.example` — **without the agent ever reading a single secret value**.

Environment files rot. The `.env.example` gets new variables, the real `.env` accumulates leftovers, duplicates, and dead comments, and the two drift until nobody trusts either. This skill fixes both, in order: tidy the template, then reshape the real file to match it.

## Why this is safe

The whole point of this skill is its security contract:

- The agent **never opens the real env file**. Not with `cat`, not with its Read tool, not with `grep`/`diff`/`sort` — never.
- All value movement happens inside a bundled, dependency-free Python script (`env-align.py`, stdlib only). It reads values internally and writes them to disk, but every line it prints is a key *name*, a count, or a path — never a value.
- So no credential can end up in the conversation, the transcript, or any session log — places that can be read later and can't be scrubbed.
- A value-blind `check` pass verifies byte-for-byte (inside the script) that every value survived the rewrite, and the original is kept as a `.bak` beside the file until you're happy.
- If the env contains anything the parser can't represent (multi-line quoted values, shell syntax), the merge **aborts before touching anything** and reports line numbers only.

## What it does

1. **Preflight** — finds the template/env pair, confirms the real file is git-ignored (warns if not).
2. **Tidy the template** — reorganizes `.env.example` into grouped, de-duplicated, commented sections. This is judgment work on a safe, committed file.
3. **Secure merge** — rewrites the real env to the template's structure, keeping every existing value; keys missing from the template are carried over under a marked section so nothing is lost. File mode is preserved (`0600` for new files).
4. **Value-blind verify** — proves no value was lost or changed, by key name only.
5. **Report** — names and counts, never values.

## Install

### As a plugin (recommended)

```
/plugin marketplace add andriyvl/env-align
/plugin install env-align@env-align-marketplace
```

### For a whole team

Commit this to your project's `.claude/settings.json` — everyone who trusts the repo gets a one-click install prompt:

```json
{
  "extraKnownMarketplaces": {
    "env-align-marketplace": {
      "source": { "source": "github", "repo": "andriyvl/env-align" }
    }
  },
  "enabledPlugins": {
    "env-align@env-align-marketplace": true
  }
}
```

### Standalone (no plugin system)

Copy the skill folder into your personal or project skills directory:

```sh
git clone https://github.com/andriyvl/env-align
mkdir -p ~/.claude/skills
cp -R env-align/skills/env-align ~/.claude/skills/env-align   # or <project>/.claude/skills/
```

## Use

Just ask Claude Code, in any project:

> clean up my env files
> align .env with .env.example
> my env files are a mess

or invoke it directly: `/env-align`.

Works with **any file names** (`local.env`, `secrets.conf`, `.env.production`, per-package pairs in monorepos) — the only requirement is dotenv format, i.e. `KEY=value` lines. YAML/JSON/TOML configs are out of scope.

## Hardening (optional but recommended)

The contract above is behavioral — the agent follows the skill's rules. For a hard guarantee in a given project, deny the agent read access to env files entirely in `.claude/settings.json`:

```json
{
  "permissions": {
    "deny": ["Read(./.env)", "Read(./.env.*)", "Read(./**/.env)", "Read(./**/.env.*)"]
  }
}
```

The skill still works — the bundled script does the reading, not the agent.

## License

[MIT](LICENSE)
