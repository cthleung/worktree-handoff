"""worktree-handoff between two throwaway clones, "mac" and "pc", that share a local bare
repo standing in for GitHub. Nothing here touches a real repo or a real remote. Each test
reads the JSON log to see what the script decided.

Run from the repo root:  python -m unittest
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = str(ROOT / "scripts" / "worktree_handoff.py")
PREFIX = "refs/worktree-handoff/"
REF = PREFIX + "main"


def clean_env(**extra):
    env = {k: v for k, v in os.environ.items()
           if k != "CLAUDE_PROJECT_DIR" and not k.startswith("WORKTREE_HANDOFF")}
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", GIT_TERMINAL_PROMPT="0", **extra)
    return env


class TwoComputers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="worktree-handoff-test-")
        self.dirs = {}
        self.origin = os.path.join(self.tmp, "origin.git")
        self.sh("git", "init", "-q", "--bare", "-b", "main", self.origin, cwd=self.tmp)
        seed = os.path.join(self.tmp, "seed")
        self.sh("git", "init", "-q", "-b", "main", seed, cwd=self.tmp)
        self.configure(seed)
        self.write(seed, "src/one.txt", "one v1\n")
        self.write(seed, "src/two.txt", "two v1\n")
        self.write(seed, ".gitignore", "ignored.txt\n")
        self.sh("git", "add", "-A", cwd=seed)
        self.sh("git", "commit", "-qm", "init", cwd=seed)
        self.sh("git", "remote", "add", "origin", self.origin, cwd=seed)
        self.sh("git", "push", "-q", "origin", "main", cwd=seed)
        for host in ("mac", "pc"):
            d = os.path.join(self.tmp, host)
            self.sh("git", "clone", "-q", self.origin, d, cwd=self.tmp)
            self.configure(d)
            self.dirs[host] = d
        self.logs = {}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------ helpers

    def sh(self, *args, cwd, check=True):
        r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, env=clean_env())
        if check and r.returncode:
            raise AssertionError(f"{' '.join(args)} failed: {r.stderr}")
        return r.stdout.strip()

    def git(self, host, *args, check=True):
        return self.sh("git", *args, cwd=self.dirs[host], check=check)

    def configure(self, d):
        self.sh("git", "config", "user.email", "t@t", cwd=d)
        self.sh("git", "config", "user.name", "t", cwd=d)

    def write(self, where, path, text):
        full = os.path.join(self.dirs.get(where, where), path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)

    def read(self, host, path):
        full = os.path.join(self.dirs[host], path)
        if not os.path.exists(full):
            return None
        with open(full, encoding="utf-8") as f:
            return f.read()

    def log_file(self, host):
        return os.path.join(self.tmp, f"{host}.log")

    def run_handoff(self, where, *args, host=None, **env):
        """`where` is a folder in self.dirs. `host` is the computer it's on, which is the
        folder's own name unless a test gives a second folder on the same computer."""
        return subprocess.run([sys.executable, "-I", SCRIPT, *args], cwd=self.dirs[where],
                              capture_output=True, text=True,
                              env=clean_env(WORKTREE_HANDOFF_HOST=host or where,
                                            WORKTREE_HANDOFF_LOG=self.log_file(where), **env))

    def handoff(self, where, *args, host=None, **env):
        """Run the script in one folder; return the events it logged, by name."""
        r = self.run_handoff(where, *args, host=host, **env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.last_stdout = r.stdout
        path = self.log_file(where)
        if not os.path.exists(path):
            return {}
        with open(path, encoding="utf-8") as f:
            f.seek(self.logs.get(where, 0))
            lines = f.read()
            self.logs[where] = f.tell()
        return {e["event"]: e for e in map(json.loads, lines.splitlines())}

    def status(self, host):
        return self.git(host, "status", "--porcelain")

    def commit_all(self, host, msg):
        self.git(host, "add", "-A")
        self.git(host, "commit", "-qm", msg)
        self.git(host, "push", "-q", "origin", "HEAD")

    def preserve_staging(self, host):
        config = os.path.join(self.tmp, "seed", ".worktree-handoff.json")
        if not os.path.exists(config):
            self.write(os.path.join(self.tmp, "seed"), ".worktree-handoff.json",
                       json.dumps({"preserve_staging": True}))
            self.sh("git", "add", ".worktree-handoff.json", cwd=os.path.join(self.tmp, "seed"))
            self.sh("git", "commit", "-qm", "enable staging preservation", cwd=os.path.join(self.tmp, "seed"))
            self.sh("git", "push", "-q", "origin", "main", cwd=os.path.join(self.tmp, "seed"))
            for d in self.dirs.values():
                self.sh("git", "pull", "-q", cwd=d)

    def remote_refs(self, host="mac"):
        return self.git(host, "ls-remote", "origin")

    def hold_lock(self, host, pid):
        lock = os.path.join(self.dirs[host], ".git", "worktree-handoff", "lock")
        os.makedirs(lock)
        with open(os.path.join(lock, "pid"), "w") as f:
            f.write(str(pid))

    # ------------------------------------------------------------ the basics

    def test_bundle_leaves_the_tree_and_index_alone(self):
        self.write("mac", "src/one.txt", "one mac\n")
        self.write("mac", "new.txt", "brand new\n")
        self.git("mac", "add", "src/one.txt")  # something staged by hand stays staged
        before = self.status("mac")
        ev = self.handoff("mac", "end")
        self.assertIn("bundle.pushed", ev)
        self.assertEqual(self.status("mac"), before)
        self.assertIn(REF, self.remote_refs())
        self.assertNotIn("refs/heads/worktree", self.remote_refs())

    def test_plain_handoff(self):
        self.write("mac", "src/one.txt", "one mac\n")
        self.write("mac", "new.txt", "brand new\n")
        self.handoff("mac", "end")
        ev = self.handoff("pc", "start")
        self.assertIn("handoff.unwrapped", ev)
        self.assertEqual(self.read("pc", "src/one.txt"), "one mac\n")
        self.assertEqual(self.read("pc", "new.txt"), "brand new\n")
        self.assertEqual(self.git("pc", "diff", "--cached", "--name-only"), "")  # nothing staged
        self.assertIn("handoff.unwrapped", self.last_stdout)  # the agent hears about it

    def test_staged_only_edit_is_restored_staged_when_opted_in(self):
        self.preserve_staging("mac")
        self.preserve_staging("pc")
        self.write("mac", "src/one.txt", "one staged\n")
        self.git("mac", "add", "src/one.txt")
        before = self.status("mac")
        self.handoff("mac", "end")
        self.assertEqual(self.status("mac"), before)
        ev = self.handoff("pc", "start")
        self.assertEqual(self.read("pc", "src/one.txt"), "one staged\n")
        self.assertEqual(self.git("pc", "diff", "--cached", "--name-only"), "src/one.txt")
        self.assertIn("staging=restored", self.last_stdout)
        self.assertEqual(ev["handoff.unwrapped"]["staging"], "restored")

    def test_staged_and_unstaged_files_retain_their_split(self):
        self.preserve_staging("mac")
        self.preserve_staging("pc")
        self.write("mac", "src/one.txt", "one staged\n")
        self.git("mac", "add", "src/one.txt")
        self.write("mac", "src/two.txt", "two unstaged\n")
        self.handoff("mac", "end")
        self.handoff("pc", "start")
        self.assertEqual(self.git("pc", "diff", "--cached", "--name-only"), "src/one.txt")
        self.assertEqual(self.git("pc", "diff", "--name-only"), "src/two.txt")

    def test_partial_hunks_in_one_file_retain_their_split(self):
        self.preserve_staging("mac")
        self.preserve_staging("pc")
        original = "".join(f"line {n}\n" for n in range(1, 11))
        self.write("mac", "src/one.txt", original)
        self.git("mac", "add", "src/one.txt")
        self.git("mac", "commit", "-qm", "replace test fixture")
        self.git("mac", "push", "-q", "origin", "HEAD")
        self.git("pc", "pull", "-q")
        staged = original.replace("line 1\n", "staged line\n", 1)
        self.write("mac", "src/one.txt", staged.replace("line 10\n", "unstaged line\n"))
        subprocess.run(["git", "add", "-p", "src/one.txt"], cwd=self.dirs["mac"],
                       input="y\nn\n", text=True, capture_output=True, check=True, env=clean_env())
        self.assertIn("staged line", self.git("mac", "show", ":src/one.txt"))
        self.assertNotIn("unstaged line", self.git("mac", "show", ":src/one.txt"))
        self.handoff("mac", "end")
        self.handoff("pc", "start")
        self.assertEqual(self.git("pc", "show", ":src/one.txt"), staged.rstrip("\n"))
        self.assertEqual(self.read("pc", "src/one.txt"), staged.replace("line 10\n", "unstaged line\n"))

    def test_permitted_staged_new_file_remains_staged(self):
        self.preserve_staging("mac")
        self.preserve_staging("pc")
        self.write("mac", "new.txt", "new staged\n")
        self.git("mac", "add", "new.txt")
        self.handoff("mac", "end")
        self.handoff("pc", "start")
        self.assertEqual(self.git("pc", "diff", "--cached", "--name-only"), "new.txt")
        self.assertEqual(self.read("pc", "new.txt"), "new staged\n")

    def test_staged_secret_never_enters_either_bundle_tree(self):
        self.preserve_staging("mac")
        self.write("mac", "notes.txt", "token ghp_" + "a" * 36 + "\n")
        self.git("mac", "add", "notes.txt")
        self.write("mac", "notes.txt", "safe working copy\n")
        self.write("mac", "src/two.txt", "safe change\n")
        ev = self.handoff("mac", "end")
        self.assertIn("bundle.secrets_skipped", ev)
        bundle = self.git("mac", "rev-parse", REF)
        index_commit = self.git("mac", "rev-parse", f"{bundle}^2")
        for tree in (f"{bundle}^{{tree}}", f"{index_commit}^{{tree}}"):
            self.assertNotIn("notes.txt", self.git("mac", "ls-tree", "-r", "--name-only", tree))

    def test_oversized_staged_addition_never_enters_either_bundle_tree(self):
        self.preserve_staging("mac")
        path = os.path.join(self.dirs["mac"], "large.bin")
        with open(path, "wb") as f:
            f.truncate(50 * 1024 * 1024 + 1)
        self.git("mac", "add", "large.bin")
        self.write("mac", "src/two.txt", "safe change\n")
        ev = self.handoff("mac", "end")
        self.assertIn("bundle.secrets_skipped", ev)
        bundle = self.git("mac", "rev-parse", REF)
        index_commit = self.git("mac", "rev-parse", f"{bundle}^2")
        for tree in (f"{bundle}^{{tree}}", f"{index_commit}^{{tree}}"):
            self.assertNotIn("large.bin", self.git("mac", "ls-tree", "-r", "--name-only", tree))

    def test_clean_branch_movement_restores_staging_split(self):
        self.preserve_staging("mac")
        self.preserve_staging("pc")
        self.write("mac", "src/one.txt", "one staged\n")
        self.git("mac", "add", "src/one.txt")
        self.write("mac", "src/two.txt", "two unstaged\n")
        self.handoff("mac", "end")
        self.write("pc", "branch.txt", "branch moved independently\n")
        self.commit_all("pc", "advance branch")
        ev = self.handoff("pc", "start")
        self.assertEqual(ev["handoff.unwrapped"]["staging"], "restored")
        self.assertEqual(self.git("pc", "diff", "--cached", "--name-only"), "src/one.txt")
        self.assertEqual(self.git("pc", "diff", "--name-only"), "src/two.txt")
        self.assertEqual(self.read("pc", "src/two.txt"), "two unstaged\n")

    def test_committed_final_content_is_not_replaced_by_staged_intermediate(self):
        self.preserve_staging("mac")
        self.preserve_staging("pc")
        self.write("mac", "src/one.txt", "staged intermediate\n")
        self.git("mac", "add", "src/one.txt")
        self.write("mac", "src/one.txt", "final content\n")
        self.handoff("mac", "end")
        self.write("pc", "src/one.txt", "final content\n")
        self.commit_all("pc", "commit bundle final content")
        self.handoff("pc", "start")
        self.assertEqual(self.read("pc", "src/one.txt"), "final content\n")
        self.assertEqual(self.status("pc"), "")

    def test_conflicting_branch_movement_flattens_and_reports_staging(self):
        self.preserve_staging("mac")
        self.preserve_staging("pc")
        self.write("mac", "src/one.txt", "one from mac\n")
        self.git("mac", "add", "src/one.txt")
        self.handoff("mac", "end")
        self.write("pc", "src/one.txt", "one from pc\n")
        self.commit_all("pc", "conflict with bundle")
        ev = self.handoff("pc", "start")
        self.assertEqual(ev["unwrap.conflict_markers"]["staging"], "flattened")
        self.assertIn("<<<<<<<", self.read("pc", "src/one.txt"))
        self.assertEqual(self.git("pc", "diff", "--cached", "--name-only"), "")
        self.assertIn("Staging was flattened", self.last_stdout)

    def test_conflicted_staged_only_delta_remains_recoverable(self):
        self.preserve_staging("mac")
        self.preserve_staging("pc")
        self.write("mac", "src/one.txt", "one staged version\n")
        self.git("mac", "add", "src/one.txt")
        self.write("mac", "src/one.txt", "one v1\n")
        self.write("mac", "src/two.txt", "two from mac\n")
        self.handoff("mac", "end")
        self.write("pc", "src/one.txt", "one from pc\n")
        self.commit_all("pc", "conflict with staged-only delta")
        ev = self.handoff("pc", "start")
        self.assertIn("unwrap.conflict_markers", ev)
        self.assertEqual(ev["unwrap.conflict_markers"]["staging"], "flattened")
        self.assertIn("<<<<<<<", self.read("pc", "src/one.txt"))
        self.assertEqual(self.read("pc", "src/two.txt"), "two from mac\n")
        self.assertEqual(self.git("pc", "diff", "--cached", "--name-only"), "")

    def test_force_backup_keeps_local_staged_tree_before_replacing_it(self):
        self.preserve_staging("mac")
        self.preserve_staging("pc")
        self.write("mac", "src/one.txt", "one from mac\n")
        self.git("mac", "add", "src/one.txt")
        self.handoff("mac", "end")
        self.write("pc", "src/two.txt", "two staged locally\n")
        self.git("pc", "add", "src/two.txt")
        self.assertIn("handoff.conflict", self.handoff("pc", "start"))
        self.assertIn("handoff.unwrapped", self.handoff("pc", "unwrap", "--force"))
        self.assertEqual(self.git("pc", "diff", "--cached", "--name-only"), "src/one.txt")
        backup = self.git("pc", "for-each-ref", "--format=%(refname)", "refs/worktree-handoff-backup/")
        index_commit = self.git("pc", "rev-parse", f"{backup}^2")
        self.assertEqual(self.git("pc", "show", f"{index_commit}:src/two.txt"), "two staged locally")

    def seed_config(self, config, files=()):
        """Commit a config (and any files) to the seed repo and pull it into every clone."""
        seed = os.path.join(self.tmp, "seed")
        self.sh("git", "pull", "-q", "origin", "main", cwd=seed)
        self.write(seed, ".worktree-handoff.json", json.dumps(config))
        for path, text in files:
            self.write(seed, path, text)
        self.sh("git", "add", "-A", cwd=seed)
        self.sh("git", "commit", "-qm", "config", cwd=seed)
        self.sh("git", "push", "-q", "origin", "main", cwd=seed)
        for d in self.dirs.values():
            self.sh("git", "pull", "-q", cwd=d)

    def test_receiver_index_tree_equals_the_senders(self):
        self.preserve_staging("mac")
        self.write("mac", "src/one.txt", "one, staged\n")
        self.git("mac", "add", "src/one.txt")
        self.write("mac", "src/one.txt", "one, staged, then more\n")
        self.write("mac", "src/two.txt", "two, unstaged\n")
        sent_index = self.git("mac", "write-tree")
        self.handoff("mac", "end")
        self.handoff("pc", "start")
        self.assertEqual(self.git("pc", "write-tree"), sent_index)
        self.assertEqual(self.git("pc", "rev-parse", f"{REF}^{{tree}}"),
                         self.git("mac", "rev-parse", f"{REF}^{{tree}}"))
        self.assertEqual(self.read("pc", "src/one.txt"), "one, staged, then more\n")

    def test_restaging_after_a_bundle_is_not_rolled_back(self):
        """The tree still matches our last bundle but the staging changed since. Lifting the
        old bundle off to pull would put the old staging back, so it bundles again first."""
        self.preserve_staging("mac")
        self.write("mac", "src/one.txt", "one mac\n")
        self.write("mac", "src/two.txt", "two mac\n")
        self.handoff("mac", "end")
        self.git("mac", "add", "src/two.txt")
        self.handoff("pc", "start")
        self.git("pc", "add", "src/one.txt")
        self.git("pc", "commit", "-qm", "pc commits one")
        self.git("pc", "push", "-q", "origin", "HEAD")
        ev = self.handoff("mac", "start")
        self.assertIn("handoff.reapplied", ev)
        self.assertEqual(self.git("mac", "diff", "--cached", "--name-only"), "src/two.txt")
        self.assertEqual(self.read("mac", "src/two.txt"), "two mac\n")

    def test_switch_keeps_staged_files_the_bundle_leaves_out(self):
        self.seed_config({"preserve_staging": True, "exclude": ["chats"]}, [("chats/log.md", "chat v1\n")])
        self.make_branch("mac", "feature/x")
        self.write("mac", "chats/log.md", "chat, staged\n")
        self.git("mac", "add", "chats/log.md")
        self.write("mac", "src/one.txt", "one, staged on main\n")
        self.git("mac", "add", "src/one.txt")
        self.write("mac", "src/two.txt", "two, unstaged on main\n")
        ev = self.handoff("mac", "switch", "feature/x")
        self.assertIn("switch.done", ev)
        self.assertEqual(self.git("mac", "diff", "--cached", "--name-only"), "chats/log.md")
        self.assertEqual(self.read("mac", "src/one.txt"), "one v1\n")
        self.handoff("mac", "switch", "main")
        self.assertEqual(sorted(self.git("mac", "diff", "--cached", "--name-only").splitlines()),
                         ["chats/log.md", "src/one.txt"])
        self.assertEqual(self.git("mac", "diff", "--name-only"), "src/two.txt")

    def test_refused_switch_keeps_a_partial_stage(self):
        self.seed_config({"preserve_staging": True, "exclude": ["chats"]}, [("chats/log.md", "chat v1\n")])
        self.git("mac", "checkout", "-qb", "feature/x")
        self.write("mac", "chats/log.md", "chat, as the feature has it\n")
        self.commit_all("mac", "feature's chat")
        self.git("mac", "checkout", "-q", "main")
        self.write("mac", "chats/log.md", "chat, still going\n")  # git won't carry this across
        self.write("mac", "src/one.txt", "one, staged\n")
        self.git("mac", "add", "src/one.txt")
        self.write("mac", "src/one.txt", "one, staged, then more\n")
        before = self.git("mac", "write-tree")
        ev = self.handoff("mac", "switch", "feature/x")
        self.assertIn("switch.refused", ev)
        self.assertEqual(self.git("mac", "branch", "--show-current"), "main")
        self.assertEqual(self.git("mac", "write-tree"), before)
        self.assertEqual(self.read("mac", "src/one.txt"), "one, staged, then more\n")

    def test_force_added_ignored_file_stays_home(self):
        self.preserve_staging("mac")
        self.write("mac", "ignored.txt", "private\n")
        self.git("mac", "add", "-f", "ignored.txt")
        self.write("mac", "src/one.txt", "one mac\n")
        self.handoff("mac", "end")
        names = self.git("mac", "ls-tree", "-r", "--name-only", f"{REF}^2").splitlines()
        self.assertNotIn("ignored.txt", names)
        self.assertNotIn("ignored.txt", self.git("mac", "ls-tree", "-r", "--name-only", REF).splitlines())
        self.handoff("pc", "start")
        self.assertIsNone(self.read("pc", "ignored.txt"))
        self.assertEqual(self.read("pc", "src/one.txt"), "one mac\n")
        self.assertIn("ignored.txt", self.git("mac", "diff", "--cached", "--name-only"))

    def test_file_held_only_in_its_working_copy_stays_home_staged_too(self):
        """A clean staged edit plus a token on an unstaged line: the file is held, so the
        staged copy stays home as well, and the other computer's file isn't touched."""
        self.preserve_staging("mac")
        self.write("mac", "src/one.txt", "one, staged\n")
        self.git("mac", "add", "src/one.txt")
        self.write("mac", "src/one.txt", "one, staged\ntoken ghp_" + "a" * 36 + "\n")
        self.write("mac", "src/two.txt", "two mac\n")
        self.handoff("mac", "end")
        self.assertEqual(self.git("mac", "show", f"{REF}^2:src/one.txt"), "one v1")
        self.handoff("pc", "start")
        self.assertEqual(self.read("pc", "src/one.txt"), "one v1\n")
        self.assertNotIn("src/one.txt", self.git("pc", "diff", "--cached", "--name-only"))
        self.assertEqual(self.read("pc", "src/two.txt"), "two mac\n")

    def test_round_trip_with_a_staged_excluded_file(self):
        self.seed_config({"preserve_staging": True, "exclude": ["chats"]}, [("chats/log.md", "chat v1\n")])
        self.write("mac", "chats/log.md", "chat, staged\n")
        self.git("mac", "add", "chats/log.md")
        self.write("mac", "src/one.txt", "one mac\n")
        self.handoff("mac", "end")
        self.handoff("pc", "start")
        self.write("pc", "src/two.txt", "two pc\n")
        self.handoff("pc", "end")
        ev = self.handoff("mac", "start")
        self.assertNotIn("handoff.conflict", ev)
        self.assertIn("handoff.unwrapped", ev)
        self.assertEqual(self.read("mac", "src/two.txt"), "two pc\n")
        self.assertIn("chats/log.md", self.git("mac", "diff", "--cached", "--name-only"))

    def test_flat_bundle_unwraps_after_staging_is_turned_on(self):
        self.write("mac", "src/one.txt", "one mac\n")
        self.git("mac", "add", "src/one.txt")
        self.handoff("mac", "end")
        self.preserve_staging("pc")
        ev = self.handoff("pc", "start")
        self.assertIn("handoff.unwrapped", ev)
        self.assertEqual(self.read("pc", "src/one.txt"), "one mac\n")
        self.assertEqual(self.git("pc", "diff", "--cached", "--name-only"), "")

    def test_staged_bundle_unwraps_after_staging_is_turned_off(self):
        self.preserve_staging("mac")
        self.write("mac", "src/one.txt", "one mac\n")
        self.git("mac", "add", "src/one.txt")
        self.handoff("mac", "end")
        self.seed_config({})
        ev = self.handoff("pc", "start")
        self.assertIn("handoff.unwrapped", ev)
        self.assertEqual(self.read("pc", "src/one.txt"), "one mac\n")
        self.assertEqual(self.git("pc", "diff", "--cached", "--name-only"), "")

    def test_staging_is_flattened_by_default(self):
        self.write("mac", "src/one.txt", "one staged\n")
        self.git("mac", "add", "src/one.txt")
        self.handoff("mac", "end")
        ev = self.handoff("pc", "start")
        self.assertEqual(self.git("pc", "diff", "--cached", "--name-only"), "")
        self.assertEqual(ev["handoff.unwrapped"]["staging"], "flattened")

    def test_ignored_and_excluded_files_stay_home(self):
        self.write("mac", ".worktree-handoff.json", json.dumps({"exclude": ["chats"]}))
        self.write("mac", "ignored.txt", "private\n")
        self.write("mac", "chats/today.md", "chat log\n")
        self.write("mac", "src/one.txt", "one mac\n")
        self.handoff("mac", "end")
        self.handoff("pc", "start")
        self.assertEqual(self.read("pc", "src/one.txt"), "one mac\n")
        self.assertIsNone(self.read("pc", "ignored.txt"))
        self.assertIsNone(self.read("pc", "chats/today.md"))

    def test_deletions_travel(self):
        os.remove(os.path.join(self.dirs["mac"], "src/two.txt"))
        self.handoff("mac", "end")
        self.handoff("pc", "start")
        self.assertIsNone(self.read("pc", "src/two.txt"))

    def test_back_and_forth_replaces_the_stale_bundle(self):
        self.write("mac", "src/one.txt", "one mac\n")
        self.handoff("mac", "end")
        self.handoff("pc", "start")
        self.write("pc", "src/one.txt", "one mac then pc\n")
        self.handoff("pc", "end")
        ev = self.handoff("mac", "start")
        self.assertIn("tree.reverted_to_head", ev)
        self.assertIn("handoff.unwrapped", ev)
        self.assertEqual(self.read("mac", "src/one.txt"), "one mac then pc\n")
        self.assertTrue(self.git("mac", "for-each-ref", "refs/worktree-handoff-backup/"))

    def test_committed_work_is_not_reapplied(self):
        self.write("mac", "src/one.txt", "one mac\n")
        self.handoff("mac", "end")
        self.handoff("pc", "start")
        self.commit_all("pc", "pc commits the mac work")
        self.handoff("pc", "end")  # clean tree: drops nothing of its own, mac's bundle stays
        ev = self.handoff("mac", "start")
        self.assertNotIn("handoff.conflict", ev)
        self.assertEqual(self.read("mac", "src/one.txt"), "one mac\n")
        self.assertEqual(self.status("mac"), "")

    def test_bundle_fetch_leaves_fetch_head_alone(self):
        # another hook's `git pull` reads FETCH_HEAD; bundle refs there make it fail with
        # "Cannot fast-forward to multiple branches"
        self.write("mac", "src/one.txt", "one mac\n")
        self.handoff("mac", "end")
        self.git("pc", "fetch", "-q")
        self.handoff("pc", "status")
        with open(os.path.join(self.dirs["pc"], ".git", "FETCH_HEAD"), encoding="utf-8") as f:
            self.assertNotIn(PREFIX, f.read())
        self.git("pc", "merge", "--ff-only", "-q", "FETCH_HEAD")

    def test_revert_leaves_an_excluded_file_a_hook_just_committed(self):
        # a chat-sync hook commits an excluded file between reading the tree and lifting the
        # bundle off; the lift-off must not try to roll that file back
        self.seed_config({"exclude": ["chats"]}, [("chats/log.md", "chat v1\n")])
        mac = self.dirs["mac"]
        self.write("mac", "src/one.txt", "one mac\n")
        self.write("mac", "chats/log.md", "chat v2\n")
        sys.path.insert(0, str(ROOT / "scripts"))
        from handoff.gitops import Git
        old = os.getcwd()
        try:
            os.chdir(mac)
            g = Git(Path(mac))
            cur, _ = g.worktree_tree()
            self.git("mac", "add", "chats/log.md")
            self.git("mac", "commit", "-qm", "chat sync")
            g.revert_to_head(cur)
        finally:
            os.chdir(old)
        self.assertEqual(self.read("mac", "src/one.txt"), "one v1\n")
        self.assertEqual(self.read("mac", "chats/log.md"), "chat v2\n")

    def test_three_way_when_the_branch_moved(self):
        self.write("mac", "src/one.txt", "one mac\n")
        self.handoff("mac", "end")
        self.write("pc", "src/two.txt", "two pc, committed\n")
        self.commit_all("pc", "pc commits something else")
        self.git("pc", "pull", "-q")
        ev = self.handoff("pc", "start")
        self.assertIn("handoff.unwrapped", ev)
        self.assertIn("3-way", ev["handoff.unwrapped"]["how"])
        self.assertEqual(self.read("pc", "src/one.txt"), "one mac\n")
        self.assertEqual(self.git("pc", "diff", "--cached", "--name-only"), "")

    def test_same_line_clash_leaves_markers(self):
        self.write("mac", "src/one.txt", "one mac\n")
        self.handoff("mac", "end")
        self.write("pc", "src/one.txt", "one pc, committed\n")
        self.commit_all("pc", "pc changes the same line")
        ev = self.handoff("pc", "start")
        self.assertIn("unwrap.conflict_markers", ev)
        self.assertIn("<<<<<<<", self.read("pc", "src/one.txt"))
        self.assertEqual(self.git("pc", "diff", "--cached", "--name-only"), "")

    def test_guard_refuses_over_unsent_local_edits(self):
        self.write("mac", "src/one.txt", "one mac\n")
        self.handoff("mac", "end")
        self.write("pc", "src/two.txt", "two pc, never sent\n")
        ev = self.handoff("pc", "start")
        self.assertIn("handoff.conflict", ev)
        self.assertEqual(self.read("pc", "src/one.txt"), "one v1\n")  # nothing changed
        self.assertIn("handoff.conflict", self.last_stdout)
        ev = self.handoff("pc", "status")
        self.assertEqual(ev["status.would_do"]["action"], "conflict")
        ev = self.handoff("pc", "unwrap", "--force")
        self.assertIn("handoff.unwrapped", ev)
        self.assertEqual(self.read("pc", "src/one.txt"), "one mac\n")
        backup = self.git("pc", "for-each-ref", "--format=%(refname)", "refs/worktree-handoff-backup/")
        self.assertEqual(self.git("pc", "show", f"{backup}:src/two.txt"), "two pc, never sent")

    def test_clean_tree_drops_our_own_bundle(self):
        self.write("mac", "src/one.txt", "one mac\n")
        self.handoff("mac", "end")
        self.git("mac", "checkout", "--", ".")
        self.assertIn("bundle.dropped", self.handoff("mac", "end"))
        self.assertNotIn(REF, self.remote_refs())

    def test_unchanged_tree_is_not_pushed_twice(self):
        self.write("mac", "src/one.txt", "one mac\n")
        self.handoff("mac", "end")
        self.assertIn("bundle.unchanged", self.handoff("mac", "end"))

    def test_drop(self):
        self.write("mac", "src/one.txt", "one mac\n")
        self.handoff("mac", "end")
        self.assertIn("bundle.dropped", self.handoff("pc", "drop"))
        self.assertNotIn(REF, self.remote_refs("pc"))

    # ------------------------------------------------------------ branches

    def test_printed_lines_name_the_repo(self):
        """Several repos can use the plugin, so what the agent sees says which one."""
        self.write("mac", "src/one.txt", "one mac\n")
        self.handoff("mac", "end")
        ev = self.handoff("pc", "start")
        self.assertIn("worktree-handoff [pc]: ", self.last_stdout)
        self.assertTrue(ev["handoff.unwrapped"]["agent"].startswith("This is the pc repo. "))
        self.assertEqual(ev["handoff.unwrapped"]["repo"], "pc")

    def test_each_branch_gets_its_own_bundle(self):
        self.git("mac", "checkout", "-qb", "feature/x")
        self.git("mac", "push", "-q", "-u", "origin", "feature/x")
        self.write("mac", "src/one.txt", "one on feature\n")
        self.handoff("mac", "end")
        self.assertIn(PREFIX + "feature/x", self.remote_refs())
        self.assertNotIn(REF + "\n", self.remote_refs() + "\n")
        ev = self.handoff("pc", "start")  # pc is on main
        self.assertIn("bundle.other_branches", ev)
        self.assertEqual(ev["bundle.other_branches"]["bundles"][0]["branch"], "feature/x")
        self.assertEqual(self.read("pc", "src/one.txt"), "one v1\n")
        self.git("pc", "checkout", "-q", "feature/x")
        ev = self.handoff("pc", "start")
        self.assertIn("handoff.unwrapped", ev)
        self.assertEqual(self.read("pc", "src/one.txt"), "one on feature\n")

    def test_other_branch_bundle_is_announced_once(self):
        """A side branch that keeps pushing heartbeat bundles comes up once per folder,
        not at every chat start. It comes up again after it goes away and comes back."""
        self.git("mac", "checkout", "-qb", "side/x")
        self.write("mac", "notes.md", "side work\n")
        self.handoff("mac", "end")
        ev = self.handoff("pc", "start")
        self.assertIn("bundle.other_branches", ev)
        self.assertIn("bundle.other_branches", self.last_stdout)
        ev = self.handoff("pc", "start")
        self.assertNotIn("bundle.other_branches", ev)
        self.assertIn("bundle.other_branches_known", ev)
        self.assertNotIn("other_branches", self.last_stdout)
        self.write("mac", "notes.md", "more side work\n")
        self.handoff("mac", "end")
        self.assertNotIn("bundle.other_branches", self.handoff("pc", "start"))
        # status shows it, and looking doesn't use anything up
        self.assertIn("bundle.other_branches", self.handoff("pc", "status"))
        self.assertNotIn("bundle.other_branches", self.handoff("pc", "start"))
        self.handoff("mac", "drop")
        self.assertNotIn("bundle.other_branches_known", self.handoff("pc", "start"))
        self.write("mac", "notes.md", "back again\n")
        self.handoff("mac", "end")
        self.assertIn("bundle.other_branches", self.handoff("pc", "start"))

    def test_side_folder_on_another_branch(self):
        """A second folder made with `git worktree add`, on its own branch on the same
        computer, keeps its own bundle and state. The main folder next to it is never
        touched, and the other computer hears about the side branch once."""
        side = os.path.join(self.tmp, "pc-side")
        self.git("pc", "worktree", "add", "-q", "-b", "side/guide", side)
        self.dirs["pc-side"] = side
        self.write("pc", "src/one.txt", "one, a main draft\n")
        self.write("pc-side", "guide.md", "side task output\n")
        self.handoff("pc", "end")
        self.handoff("pc-side", "end", host="pc")
        refs = self.remote_refs()
        self.assertIn(PREFIX + "side/guide", refs)
        self.assertIn(REF, refs)
        own_state = os.path.join(self.dirs["pc"], ".git", "worktrees", "pc-side", "worktree-handoff")
        self.assertTrue(os.path.exists(os.path.join(own_state, "state.json")))
        ev = self.handoff("pc", "start")
        self.assertNotIn("bundle.other_branches", ev)
        self.assertNotIn("handoff.unwrapped", ev)
        self.assertEqual(self.read("pc", "src/one.txt"), "one, a main draft\n")
        self.assertIsNone(self.read("pc", "guide.md"))
        ev = self.handoff("pc-side", "start", host="pc")
        self.assertNotIn("handoff.unwrapped", ev)
        self.assertNotIn("handoff.conflict", ev)
        self.assertEqual(self.read("pc-side", "guide.md"), "side task output\n")
        self.assertEqual(self.read("pc-side", "src/one.txt"), "one v1\n")
        ev = self.handoff("mac", "start")
        self.assertIn("handoff.unwrapped", ev)
        self.assertEqual(self.read("mac", "src/one.txt"), "one, a main draft\n")
        self.assertIsNone(self.read("mac", "guide.md"))
        self.assertEqual([b["branch"] for b in ev["bundle.other_branches"]["bundles"]], ["side/guide"])

    # ------------------------------------------------------------ switching branches

    def make_branch(self, host, name):
        self.git(host, "branch", name)
        self.git(host, "push", "-q", "-u", "origin", name)

    def test_switch_parks_each_branch_and_brings_it_back(self):
        self.make_branch("mac", "feature/x")
        self.write("mac", "src/one.txt", "one, a main draft\n")
        self.write("mac", "ideas.md", "new on main\n")
        ev = self.handoff("mac", "switch", "feature/x")
        self.assertIn("switch.parked", ev)
        self.assertEqual(self.git("mac", "branch", "--show-current"), "feature/x")
        self.assertEqual(self.status("mac"), "")
        self.assertIn(REF, self.remote_refs())
        self.write("mac", "src/two.txt", "two, on the feature\n")
        ev = self.handoff("mac", "switch", "main")
        self.assertIn("handoff.unparked", ev)
        self.assertIn("handoff.unparked", self.last_stdout)
        self.assertEqual(self.read("mac", "src/one.txt"), "one, a main draft\n")
        self.assertEqual(self.read("mac", "ideas.md"), "new on main\n")
        self.assertEqual(self.read("mac", "src/two.txt"), "two v1\n")
        self.assertEqual(self.git("mac", "diff", "--cached", "--name-only"), "")
        self.handoff("mac", "switch", "feature/x")
        self.assertEqual(self.read("mac", "src/two.txt"), "two, on the feature\n")
        self.assertIsNone(self.read("mac", "ideas.md"))
        # coming back without changes doesn't push the same bundle again
        self.handoff("mac", "switch", "main")
        self.assertIn("bundle.unchanged", self.handoff("mac", "end"))

    def test_switch_leaves_what_the_bundle_leaves_out(self):
        self.write("mac", ".worktree-handoff.json", json.dumps({"exclude": ["chats"]}))
        self.write("mac", "chats/log.md", "chat v1\n")
        self.commit_all("mac", "chats and config")
        self.make_branch("mac", "feature/x")
        self.write("mac", "chats/log.md", "chat, still going\n")
        self.write("mac", ".env", "API_KEY=hunter2\n")
        self.write("mac", "src/one.txt", "one, a main draft\n")
        self.handoff("mac", "switch", "feature/x")
        self.assertEqual(self.read("mac", "src/one.txt"), "one v1\n")
        self.assertEqual(self.read("mac", "chats/log.md"), "chat, still going\n")
        self.assertEqual(self.read("mac", ".env"), "API_KEY=hunter2\n")

    def test_refused_switch_puts_everything_back(self):
        self.write("mac", ".worktree-handoff.json", json.dumps({"exclude": ["chats"]}))
        self.write("mac", "chats/log.md", "chat v1\n")
        self.commit_all("mac", "chats and config")
        self.git("mac", "checkout", "-qb", "feature/x")
        self.write("mac", "chats/log.md", "chat, as the feature has it\n")
        self.commit_all("mac", "feature's chat")
        self.git("mac", "checkout", "-q", "main")
        self.write("mac", "chats/log.md", "chat, still going\n")  # git won't carry this across
        self.write("mac", "src/one.txt", "one, a main draft\n")
        ev = self.handoff("mac", "switch", "feature/x")
        self.assertIn("switch.refused", ev)
        self.assertEqual(self.git("mac", "branch", "--show-current"), "main")
        self.assertEqual(self.read("mac", "src/one.txt"), "one, a main draft\n")
        self.assertEqual(self.read("mac", "chats/log.md"), "chat, still going\n")
        self.assertIn("bundle.unchanged", self.handoff("mac", "end"))

    def test_parked_work_reaches_the_other_computer(self):
        self.make_branch("mac", "feature/x")
        self.write("mac", "src/one.txt", "one, a main draft\n")
        self.handoff("mac", "switch", "feature/x")
        ev = self.handoff("pc", "start")  # pc is on main
        self.assertIn("handoff.unwrapped", ev)
        self.assertEqual(self.read("pc", "src/one.txt"), "one, a main draft\n")

    def test_new_chat_after_a_hand_switch_unparks(self):
        self.make_branch("mac", "feature/x")
        self.write("mac", "src/one.txt", "one, a main draft\n")
        self.handoff("mac", "switch", "feature/x")
        self.git("mac", "switch", "-q", "main")  # by hand, not through the handoff
        ev = self.handoff("mac", "start")
        self.assertIn("handoff.unparked", ev)
        self.assertNotIn("resume.own_bundle_tree_clean", ev)
        self.assertEqual(self.read("mac", "src/one.txt"), "one, a main draft\n")

    def test_switch_parks_offline_and_pushes_later(self):
        self.make_branch("mac", "feature/x")
        self.write("mac", "src/one.txt", "one, a main draft\n")
        good = self.git("mac", "remote", "get-url", "origin")
        self.git("mac", "remote", "set-url", "origin", os.path.join(self.tmp, "nowhere.git"))
        self.handoff("mac", "switch", "feature/x")
        self.git("mac", "remote", "set-url", "origin", good)
        self.assertNotIn(REF, self.remote_refs())
        self.git("mac", "switch", "-q", "main")
        ev = self.handoff("mac", "start")
        self.assertIn("handoff.unparked", ev)
        self.assertEqual(self.read("mac", "src/one.txt"), "one, a main draft\n")
        self.assertIn(REF, self.remote_refs())

    def test_switch_c_makes_a_new_branch(self):
        self.write("mac", "src/one.txt", "one, a main draft\n")
        ev = self.handoff("mac", "switch", "-c", "side/task", "origin/main")
        self.assertIn("switch.done", ev)
        self.assertEqual(self.git("mac", "branch", "--show-current"), "side/task")
        self.assertEqual(self.status("mac"), "")
        self.assertEqual(self.run_handoff("mac", "switch").returncode, 2)

    # ------------------------------------------------------------ opting out and skipping

    def test_opt_out_by_config_file(self):
        self.write("mac", ".worktree-handoff.json", json.dumps({"enabled": False}))
        self.write("mac", "src/one.txt", "one mac\n")
        self.assertEqual(self.handoff("mac", "end"), {})
        self.assertNotIn(PREFIX, self.remote_refs())

    def test_opt_out_on_one_computer(self):
        self.git("mac", "config", "worktree-handoff.enabled", "false")
        self.write("mac", "src/one.txt", "one mac\n")
        self.assertEqual(self.handoff("mac", "end"), {})
        self.assertNotIn(PREFIX, self.remote_refs())

    def test_off_everywhere(self):
        self.write("mac", "src/one.txt", "one mac\n")
        self.assertEqual(self.handoff("mac", "end", WORKTREE_HANDOFF="off"), {})
        self.assertNotIn(PREFIX, self.remote_refs())

    def test_no_remote_is_skipped_quietly(self):
        self.git("mac", "remote", "remove", "origin")
        self.write("mac", "src/one.txt", "one mac\n")
        ev = self.handoff("mac", "start")
        self.assertIn("skip.no_remote", ev)
        self.assertEqual(self.last_stdout, "")

    def test_not_a_repo_is_ignored(self):
        plain = os.path.join(self.tmp, "plain")
        os.makedirs(plain)
        r = subprocess.run([sys.executable, "-I", SCRIPT, "start"], cwd=plain,
                           capture_output=True, text=True, env=clean_env())
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_skips_during_a_rebase(self):
        self.write("mac", "src/one.txt", "one mac\n")
        os.makedirs(os.path.join(self.dirs["mac"], ".git", "rebase-merge"))
        ev = self.handoff("mac", "end")
        self.assertIn("skip.in_progress", ev)
        self.assertNotIn(PREFIX, self.remote_refs())

    def test_start_is_silent_when_nothing_happens(self):
        self.handoff("mac", "start")
        self.assertEqual(self.last_stdout, "")

    # ------------------------------------------------------------ the secrets guard

    def test_secret_looking_files_stay_home(self):
        self.write("mac", ".env", "API_KEY=hunter2\n")
        self.write("mac", "deploy.pem", "not really a key\n")
        self.write("mac", "notes.md", "token ghp_" + "a" * 36 + "\n")
        self.write("mac", "fine.md", "nothing to see\n")
        ev = self.handoff("mac", "end")
        held = {h["path"] for h in ev["bundle.secrets_skipped"]["files"]}
        self.assertEqual(held, {".env", "deploy.pem", "notes.md"})
        self.handoff("pc", "start")
        self.assertEqual(self.read("pc", "fine.md"), "nothing to see\n")
        for path in (".env", "deploy.pem", "notes.md"):
            self.assertIsNone(self.read("pc", path), path)

    def test_a_key_pasted_into_a_tracked_file_stays_home(self):
        self.write("mac", "src/one.txt", "one v1\nAKIA" + "B" * 16 + "\n")
        self.write("mac", "src/two.txt", "two mac\n")
        ev = self.handoff("mac", "end")
        self.assertEqual(ev["bundle.secrets_skipped"]["files"][0]["path"], "src/one.txt")
        self.handoff("pc", "start")
        self.assertEqual(self.read("pc", "src/one.txt"), "one v1\n")
        self.assertEqual(self.read("pc", "src/two.txt"), "two mac\n")

    def test_allow_list_lets_a_file_through(self):
        self.write("mac", ".worktree-handoff.json", json.dumps({"allow": [".env.example"]}))
        self.write("mac", ".env.example", "API_KEY=\n")
        self.handoff("mac", "end")
        self.handoff("pc", "start")
        self.assertEqual(self.read("pc", ".env.example"), "API_KEY=\n")

    # ------------------------------------------------------------ a remote that says no

    def test_refused_push_backs_off(self):
        hook = os.path.join(self.origin, "hooks", "pre-receive")
        with open(hook, "w", newline="\n") as f:
            f.write("#!/bin/sh\necho 'permission denied for this ref' >&2\nexit 1\n")
        os.chmod(hook, 0o755)
        self.write("mac", "src/one.txt", "one mac\n")
        ev = self.handoff("mac", "end")
        self.assertIn("push.denied", ev)
        self.write("mac", "src/one.txt", "one mac, more\n")
        ev = self.handoff("mac", "end")
        self.assertIn("push.skipped", ev)

    # ------------------------------------------------------------ the heartbeat

    def test_tick_waits_its_turn(self):
        self.write("mac", "src/one.txt", "one mac\n")
        self.assertIn("bundle.pushed", self.handoff("mac", "tick"))
        self.write("mac", "src/one.txt", "one mac again\n")
        self.assertEqual(self.handoff("mac", "tick"), {})  # too soon: no run, no log lines
        self.assertIn("bundle.pushed", self.handoff("mac", "tick", WORKTREE_HANDOFF_TICK_MIN="0"))

    def test_tick_then_new_chat_on_the_same_computer(self):
        self.write("mac", "src/one.txt", "one mac\n")
        self.handoff("mac", "tick")
        self.write("mac", "src/two.txt", "two mac, after the tick\n")
        ev = self.handoff("mac", "start")
        self.assertNotIn("handoff.conflict", ev)
        self.assertEqual(self.read("mac", "src/two.txt"), "two mac, after the tick\n")
        self.handoff("pc", "start")
        self.assertEqual(self.read("pc", "src/one.txt"), "one mac\n")

    # ------------------------------------------------------------ the lock

    def test_lock_left_by_a_killed_run_is_cleared(self):
        """Resuming a chat starts, kills and restarts it; a killed start used to leave its
        lock behind, so the real start stepped aside and nothing got unwrapped."""
        dead = subprocess.Popen([sys.executable, "-c", ""])
        dead.wait()
        self.write("mac", "src/one.txt", "one mac\n")
        self.handoff("mac", "end")
        self.hold_lock("pc", dead.pid)
        ev = self.handoff("pc", "start")
        self.assertIn("lock.cleared", ev)
        self.assertIn("handoff.unwrapped", ev)

    def test_live_lock_is_waited_for_then_stepped_around(self):
        self.hold_lock("mac", os.getpid())  # this test process is alive
        self.write("mac", "src/one.txt", "one mac\n")
        ev = self.handoff("mac", "end", WORKTREE_HANDOFF_LOCK_WAIT="1")
        self.assertIn("lock.waiting", ev)
        self.assertIn("lock.busy", ev)
        self.assertNotIn("bundle.pushed", ev)

    @unittest.skipIf(os.name == "nt", "no SIGTERM to send on Windows")
    def test_stopped_run_logs_and_exits(self):
        self.hold_lock("mac", os.getpid())
        proc = subprocess.Popen([sys.executable, "-I", SCRIPT, "end"], cwd=self.dirs["mac"],
                                env=clean_env(WORKTREE_HANDOFF_HOST="mac",
                                              WORKTREE_HANDOFF_LOG=self.log_file("mac")),
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        log = Path(self.log_file("mac"))
        for _ in range(100):
            if log.exists() and "lock.waiting" in log.read_text():
                break
            time.sleep(0.05)
        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(timeout=10), 128 + signal.SIGTERM)
        self.assertIn("run.stopped", log.read_text())


    # ------------------------------------------------------------ the computer's name

    def test_host_name_is_picked_once_and_kept(self):
        home = os.path.join(self.tmp, "home")
        os.makedirs(home)
        env = clean_env(HOME=home, USERPROFILE=home, XDG_CONFIG_HOME=home,
                        WORKTREE_HANDOFF_LOG=self.log_file("mac"))
        self.write("mac", "src/one.txt", "one mac\n")
        r = subprocess.run([sys.executable, "-I", SCRIPT, "end"], cwd=self.dirs["mac"],
                           capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        kept = subprocess.run(["git", "config", "--global", "worktree-handoff.host"],
                              capture_output=True, text=True, env=env).stdout.strip()
        self.assertTrue(kept)
        self.assertNotIn(".", kept)
        with open(self.log_file("mac"), encoding="utf-8") as f:
            made = [json.loads(line) for line in f]
        self.assertTrue(any(e.get("host") == kept for e in made))


if __name__ == "__main__":
    unittest.main()
