"""Behaviour tests for scripts/env-align.py. Run: python3 -m unittest discover tests

Every secret below contains SECRET_MARK. `run()` fails the test if the mark ever reaches stdout or
stderr, so each test also proves the value-blind contract for the path it exercises. Remote paths run
through a stand-in for ssh that executes the command locally with HOME set to the test's folder.
"""
import hashlib
import importlib.util
import os
import stat
import subprocess
import sys
import tempfile
import unittest

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "skills", "env-align", "scripts", "env-align.py")
SECRET_MARK = "s3cr3t-MARK"
# A base64 body line shaped like KEY=value (letters and digits, `=` padding): it must never be
# reported as a key name.
BODY_MARK = "S3cr3tBodyTail"
PEM = f'"-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n{BODY_MARK}==\n-----END PRIVATE KEY-----"'

spec = importlib.util.spec_from_file_location("env_align", SCRIPT)
env_align = importlib.util.module_from_spec(spec)
spec.loader.exec_module(env_align)


class EnvAlignCase(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp(prefix="env-align-test-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", self.dir])
        fake_ssh = self.path("fake-ssh")
        self.write(fake_ssh, '#!/bin/sh\n# args: [options...] destination command\n'
                             'while [ "$#" -gt 2 ]; do shift; done\necho "$1" >> "$HOME/ssh-destinations"\n'
                             'exec sh -c "$2"\n', mode=0o755)
        self.env = {**os.environ, "HOME": self.dir, "ENV_ALIGN_SSH": fake_ssh}

    def path(self, *parts):
        return os.path.join(self.dir, *parts)

    def write(self, path, text, mode=0o600):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as handle:
            handle.write(text)
        os.chmod(path, mode)
        return path

    def read(self, path):
        with open(path) as handle:
            return handle.read()

    def run_tool(self, *args, code=0):
        result = subprocess.run([sys.executable, SCRIPT, *args], capture_output=True, text=True, env=self.env)
        output = result.stdout + result.stderr
        self.assertNotIn(SECRET_MARK, output, "a secret value was printed")
        self.assertNotIn(BODY_MARK, output, "part of a multi-line secret was printed")
        self.assertEqual(result.returncode, code, output)
        return output

    def backups(self, name=".env"):
        return sorted(f for f in os.listdir(self.dir) if f.startswith(name + ".") and f.endswith(".bak"))


class MergeAndCheck(EnvAlignCase):
    def test_merge_adopts_template_keeps_values_and_check_passes(self):
        example = self.write(self.path(".env.example"), "# ── auth ──\nAPI_KEY=\nDB_URL=postgres://localhost\nNEW_FLAG=on\n")
        env = self.write(self.path(".env"),
                         f"export DB_URL=postgres://u:{SECRET_MARK}@db/x?a=b#frag\nAPI_KEY={SECRET_MARK}-1\n"
                         f"API_KEY={SECRET_MARK}-2\nLEGACY={SECRET_MARK}-legacy\n")

        out = self.run_tool("merge", "--example", example, "--env", env)

        self.assertEqual(self.read(env),
                         f"# ── auth ──\nAPI_KEY={SECRET_MARK}-2\nDB_URL=postgres://u:{SECRET_MARK}@db/x?a=b#frag\n"
                         "NEW_FLAG=on\n\n# ── carried over from the previous env file (not in the template) ──\n"
                         "# Review these yourself: fold each into the template above, or delete if obsolete.\n"
                         f"LEGACY={SECRET_MARK}-legacy\n")
        self.assertIn("LEGACY", out)
        self.assertEqual(stat.S_IMODE(os.stat(env).st_mode), 0o600)
        self.assertEqual(self.backups(), [".env.bak"])
        self.run_tool("check", "--old", env + ".bak", "--new", env)

    def test_second_merge_never_overwrites_the_first_backup(self):
        example = self.write(self.path(".env.example"), "A=\n")
        env = self.write(self.path(".env"), f"A={SECRET_MARK}-original\n")
        self.run_tool("merge", "--example", example, "--env", env)
        self.write(env, f"A={SECRET_MARK}-second\n")

        self.run_tool("merge", "--example", example, "--env", env)

        backups = self.backups()
        self.assertEqual(len(backups), 2)
        self.assertIn(f"{SECRET_MARK}-original", self.read(self.path(".env.bak")))

    def test_merge_refuses_unclosed_multiline_value_and_touches_nothing(self):
        example = self.write(self.path(".env.example"), "KEY=\nB=\n")
        original = f'KEY="-----BEGIN {SECRET_MARK}\n\n# looks like a comment\n-----END"\nB=1\n'
        env = self.write(self.path(".env"), original)

        out = self.run_tool("merge", "--example", example, "--env", env, code=2)

        self.assertIn("line(s) 1, 2, 3, 4", out)
        self.assertEqual(self.read(env), original)
        self.assertEqual(self.backups(), [])

    def test_merge_refuses_a_multiline_template_value(self):
        example = self.write(self.path(".env.example"), 'CERT="-----BEGIN\nplaceholder\n-----END"\n')
        env = self.write(self.path(".env"), f"CERT={SECRET_MARK}\n")

        out = self.run_tool("merge", "--example", example, "--env", env, code=2)

        self.assertIn(".env.example line(s) 1, 2, 3", out)
        self.assertEqual(self.read(env), f"CERT={SECRET_MARK}\n")

    def test_merge_keeps_the_template_export_prefix(self):
        example = self.write(self.path(".env.example"), "export A=\n")
        env = self.write(self.path(".env"), f"A={SECRET_MARK}\n")

        self.run_tool("merge", "--example", example, "--env", env)

        self.assertEqual(self.read(env), f"export A={SECRET_MARK}\n")

    def test_check_and_compare_read_multiline_values_whole(self):
        old = self.write(self.path("old.env"), f"A=1\nPRIVATE_KEY={PEM}\n")
        new = self.write(self.path("new.env"), "A=1\nPRIVATE_KEY=" + PEM.replace(BODY_MARK, BODY_MARK + "x") + "\n")

        out = self.run_tool("check", "--old", old, "--new", new, code=1)
        self.assertIn("values CHANGED:       1   PRIVATE_KEY", out)
        out = self.run_tool("compare", "--left", old, "--right", new, code=1)
        self.assertIn("DIFFERENT value:         1\n   PRIVATE_KEY", out)

    def test_check_refuses_a_quote_left_open_to_the_end_of_the_file(self):
        env = self.write(self.path("a.env"), f'A=1\nB="abc\nC={SECRET_MARK}\nD=4\n')

        out = self.run_tool("check", "--old", env, "--new", env, code=2)

        self.assertIn("line(s) 2, 3, 4", out)

    def test_check_refuses_an_unquoted_value_spilling_over_lines(self):
        old = self.write(self.path("old.env"), f"KEY=-----BEGIN\n{BODY_MARK}+/abc\n{BODY_MARK}==\n")

        out = self.run_tool("check", "--old", old, "--new", old, code=2)

        self.assertIn("line(s) 2", out)

    def test_merge_writes_through_a_symlinked_env(self):
        example = self.write(self.path(".env.example"), "A=\n")
        target = self.write(self.path("shared", "app.env"), f"A={SECRET_MARK}\n", mode=0o640)
        link = self.path(".env")
        os.symlink(target, link)

        self.run_tool("merge", "--example", example, "--env", link)

        self.assertTrue(os.path.islink(link))
        self.assertEqual(self.read(target), f"A={SECRET_MARK}\n")
        self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o640)
        self.assertTrue(os.path.exists(target + ".bak"))

    def test_check_fails_on_lost_or_changed_value(self):
        old = self.write(self.path("old.env"), f"A={SECRET_MARK}-a\nB={SECRET_MARK}-b\n")
        new = self.write(self.path("new.env"), f"A={SECRET_MARK}-changed\n")

        out = self.run_tool("check", "--old", old, "--new", new, code=1)

        self.assertIn("values LOST:          1   B", out)
        self.assertIn("values CHANGED:       1   A", out)

    def test_non_utf8_env_is_refused_cleanly(self):
        example = self.write(self.path(".env.example"), "A=\n")
        env = self.path(".env")
        with open(env, "wb") as handle:
            handle.write(b"A=\xff\xfe\n")

        out = self.run_tool("merge", "--example", example, "--env", env, code=1)

        self.assertIn("not UTF-8", out)
        self.assertNotIn("Traceback", out)


class CompareAndSync(EnvAlignCase):
    def pair(self):
        left = self.write(self.path("local.env"),
                          f"SAME={SECRET_MARK}-s\nROTATED={SECRET_MARK}-old\nNETWORK=testnet\n"
                          f"SWITCH={SECRET_MARK}-on\nLOCAL_ONLY={SECRET_MARK}-l\n")
        right = self.write(self.path("srv", "app.env"),
                           f"SAME={SECRET_MARK}-s\nexport ROTATED={SECRET_MARK}-new\nNETWORK=mainnet\nSWITCH=\n"
                           f"SERVER_ONLY={SECRET_MARK}-r\n")
        return left, right

    def test_compare_reports_by_key_and_exits_1_on_difference(self):
        left, right = self.pair()

        out = self.run_tool("compare", "--left", left, "--right", right, code=1)

        self.assertIn("DIFFERENT value:         3\n   NETWORK, ROTATED, SWITCH (right empty)", out)
        self.assertIn("only in left:            1\n   LOCAL_ONLY", out)
        self.assertIn("only in right:           1\n   SERVER_ONLY", out)

    def test_sync_dry_run_writes_nothing(self):
        left, right = self.pair()
        before = (self.read(left), self.read(right))

        out = self.run_tool("sync", "--left", left, "--right", right, "--from-right", "ROTATED", "--fill", "left")

        self.assertIn("UNRESOLVED differ:", out)
        self.assertEqual((self.read(left), self.read(right)), before)

    def test_sync_apply_copies_only_chosen_keys_and_verifies(self):
        left, right = self.pair()

        out = self.run_tool("sync", "--left", left, "--right", right, "--from-right", "ROTATED,SWITCH",
                            "--keep", "NETWORK", "--fill", "left", "--apply")

        self.assertIn("verified", out)
        local = self.read(left)
        self.assertIn(f"ROTATED={SECRET_MARK}-new\n", local)
        self.assertIn("SWITCH=\n", local)  # an empty value is a value: copied, not skipped
        self.assertIn("NETWORK=testnet\n", local)
        self.assertIn(f"SERVER_ONLY={SECRET_MARK}-r\n", local)
        self.assertNotIn("LOCAL_ONLY", self.read(right))
        self.assertTrue(os.path.exists(left + ".bak"))
        self.assertFalse(os.path.exists(right + ".bak"))  # nothing was written on the right

    def test_sync_rejects_a_key_named_twice(self):
        left, right = self.pair()

        out = self.run_tool("sync", "--left", left, "--right", right, "--from-left", "ROTATED",
                            "--keep", "ROTATED", "--apply", code=2)

        self.assertIn("ROTATED is named in more than one", out)

    def test_remote_paths_over_ssh_including_home_relative(self):
        left, right = self.pair()

        self.run_tool("compare", "--left", left, "--right", "box:~/srv/app.env", code=1)
        out = self.run_tool("sync", "--left", left, "--right", "ssh://deploy@box:2222/" + right.lstrip("/"),
                            "--from-left", "NETWORK", "--apply")

        self.assertIn(f"backup: ssh://deploy@box:2222{right}.bak", out)
        self.assertEqual(set(self.read(self.path("ssh-destinations")).split()), {"box", "ssh://deploy@box:2222"})
        self.assertIn("NETWORK=testnet\n", self.read(right))
        self.assertIn(f"export ROTATED={SECRET_MARK}-new\n", self.read(right))  # untouched line keeps its form

    def test_truncated_transfer_writes_nothing_on_the_server(self):
        left, right = self.pair()
        before = self.read(right)
        cutting_ssh = self.path("cutting-ssh")
        self.write(cutting_ssh, '#!/bin/sh\nwhile [ "$#" -gt 2 ]; do shift; done\n'
                                'head -c 10 | sh -c "$2"\n', mode=0o755)
        self.env["ENV_ALIGN_SSH"] = cutting_ssh

        out = self.run_tool("sync", "--left", left, "--right", "box:" + right, "--from-left", "NETWORK",
                            "--apply", code=1)

        self.assertIn("incomplete transfer", out)
        self.assertEqual(self.read(right), before)

    def test_host_starting_with_dash_is_refused(self):
        left, _ = self.pair()

        out = self.run_tool("compare", "--left", left, "--right=-oProxyCommand=sh:/x", code=1)

        self.assertIn("can't start with '-'", out)

    def test_replace_refuses_when_file_changed_since_read(self):
        env = self.write(self.path(".env"), f"A={SECRET_MARK}\n")
        stale_sha = hashlib.sha256(b"something else").hexdigest()

        with self.assertRaisesRegex(RuntimeError, "changed since it was read"):
            env_align.env_file_op("replace", env, stale_sha, b"A=new\n")

        self.assertEqual(self.read(env), f"A={SECRET_MARK}\n")
        self.assertEqual(self.backups(), [])


class Clean(EnvAlignCase):
    def tree(self):
        top = self.path(".env-config")
        self.write(self.path(".env-config", "green", "green.env"), f"TOKEN={SECRET_MARK}\n", mode=0o644)
        self.write(self.path(".env-config", "green", "green.env.last-good"), f"TOKEN={SECRET_MARK}-old\n")
        self.write(self.path(".env-config", "red", "red.env"), f"KEY={SECRET_MARK}\n")
        self.write(self.path(".env-config", "red", "stray.env"), "X=1\n")
        with open(self.path(".env-config", "red", "cert.p12"), "wb") as handle:
            handle.write(b"\x30\x82\xff\xfe")
        self.write(self.path(".env-config", "red", "deploy.pem"), PEM.strip('"') + "\n")
        self.write(self.path(".env-config", "red", "notes.txt"), f"see vault\n{BODY_MARK}==\n")
        self.write(self.path(".env-config", "red", "jwt_secret"), f"{BODY_MARK}AbCdEfG=\n")
        self.write(self.path(".env-config", "red", "broken.env"), f"A=1\n{BODY_MARK}==\n-----END\n")
        self.write(self.path(".env-config", "red", "app.env"), f"A=1\nPRIVATE_KEY={PEM}\n")
        os.makedirs(self.path(".env-config", ".git"))
        self.write(self.path(".env-config", ".git", "HEAD.orig"), "ref\n")
        outside = self.write(self.path("outside.env"), "Y=1\n", mode=0o644)
        os.symlink(outside, self.path(".env-config", "linked.env"))
        os.chmod(top, 0o755)
        return top

    def test_preview_changes_nothing(self):
        top = self.tree()

        out = self.run_tool("clean", "--dir", top, "--prune", "--fix-perms")

        self.assertIn("would prune", out)
        self.assertIn("green/green.env   0644 -> 0600", out)
        self.assertTrue(os.path.exists(self.path(".env-config", "green", "green.env.last-good")))
        self.assertEqual(stat.S_IMODE(os.stat(top).st_mode), 0o755)

    def test_apply_prunes_fixes_perms_and_leaves_links_git_and_binaries(self):
        top = self.tree()
        manifest = self.write(self.path("env-files.tsv"), "agent\tfile\tstate\ngreen\tgreen.env\tmanaged\n"
                                                          "red\tred.env\tmanaged\n")

        out = self.run_tool("clean", "--dir", top, "--prune", "--fix-perms", "--manifest", manifest, "--apply")

        self.assertFalse(os.path.exists(self.path(".env-config", "green", "green.env.last-good")))
        self.assertTrue(os.path.exists(self.path(".env-config", ".git", "HEAD.orig")))
        self.assertEqual(stat.S_IMODE(os.stat(self.path(".env-config", "green", "green.env")).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(top).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.path("outside.env")).st_mode), 0o644)
        self.assertIn("other files, keys not read:   5\n   red/broken.env, red/cert.p12, red/deploy.pem, "
                      "red/jwt_secret, red/notes.txt", out)
        self.assertIn("red/app.env   mode 0600   2 key(s): A, PRIVATE_KEY", out)
        self.assertIn("symlinks, left alone:", out)
        self.assertIn("not in the manifest:     7\n   red/app.env, red/broken.env, red/cert.p12, red/deploy.pem, "
                      "red/jwt_secret, red/notes.txt, red/stray.env", out)

    def test_missing_manifest_is_an_error(self):
        top = self.tree()

        out = self.run_tool("clean", "--dir", top, "--manifest", self.path("nope.tsv"), code=2)

        self.assertIn("manifest not found", out)


if __name__ == "__main__":
    unittest.main()
