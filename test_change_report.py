"""Local integration tests; commits and Git configuration stay in fixtures."""

import errno
from contextlib import nullcontext
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from change_report import main, parse_status, quote_path, render_report


SCRIPT = Path(__file__).with_name("change_report.py").resolve()


class ReportIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = tempfile.TemporaryDirectory()
        self.addCleanup(self.fixture.cleanup)
        self.root = Path(self.fixture.name)
        self.repo = self.root / "repository"
        self.repo.mkdir()
        # Isolate tests from the machine's Git settings without changing them.
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_TEMPLATE_DIR=str(self.root / "empty-template"))
        (self.root / "empty-template").mkdir()
        self.git("init", "--quiet")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], env=self.env,
                              check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def report(self, directory=None, env=None, no_argument=False, cwd=None):
        command = [sys.executable, "-B", str(SCRIPT)]
        if not no_argument:
            command.append(str(self.repo if directory is None else directory))
        return subprocess.run(command, cwd=str(self.root if cwd is None else cwd),
                              env=self.env if env is None else env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, check=False)

    def test_empty_repository_argument_from_working_tree(self):
        (self.repo / "unrelated.txt").write_text("fixture")
        result = self.report("", cwd=self.repo)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("repository argument must not be empty", result.stderr)

    def test_current_repository_arguments_from_working_tree(self):
        (self.repo / "current.txt").write_text("fixture")
        for no_argument in (True, False):
            with self.subTest(no_argument=no_argument):
                result = self.report(".", no_argument=no_argument, cwd=self.repo)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")
                self.assertIn(quote_path("current.txt"), result.stdout)

    def test_whitespace_repository_arguments_from_working_tree(self):
        (self.repo / "unrelated.txt").write_text("fixture")
        for name in (" ", "\t", " repository "):
            with self.subTest(name=name):
                target = self.repo / name
                target.mkdir()
                subprocess.run(["git", "-C", str(target), "init", "--quiet"],
                               env=self.env, check=True, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE)
                (target / "target.txt").write_text("fixture")
                result = self.report(name, cwd=self.repo)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")
                self.assertIn(quote_path("target.txt"), result.stdout)
                self.assertNotIn("unrelated.txt", result.stdout)

    def test_explicit_target_overrides_hook_repository_and_index(self):
        other = self.root / "other"
        other.mkdir()
        subprocess.run(["git", "-C", str(other), "init", "--quiet"],
                       env=self.env, check=True, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE)
        (self.repo / "hook-only.txt").write_text("hook content")
        (other / "target-only.txt").write_text("target content")
        subprocess.run(["git", "-C", str(other), "add", "target-only.txt"],
                       env=self.env, check=True, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE)
        alternate_index = self.root / "alternate-index"
        hook_env = dict(self.env, GIT_DIR=str(self.repo / ".git"),
                        GIT_WORK_TREE=str(self.repo),
                        GIT_INDEX_FILE=str(alternate_index))
        subprocess.run(["git", "add", "hook-only.txt"], cwd=str(self.repo),
                       env=hook_env, check=True, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE)
        target_index = other / ".git" / "index"
        before = [(p.read_bytes(), p.stat().st_mtime_ns)
                  for p in (alternate_index, target_index)]
        expected = self.report(other)
        result = self.report(other, env=hook_env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, expected.stdout)
        self.assertIn('`A `', result.stdout)
        self.assertIn("target-only.txt", result.stdout)
        self.assertNotIn("hook-only.txt", result.stdout)
        inherited = self.report(env=hook_env, no_argument=True)
        self.assertEqual(inherited.returncode, 0, inherited.stderr)
        self.assertIn('- `A ` ' + quote_path("hook-only.txt"), inherited.stdout)
        self.assertNotIn("target-only.txt", inherited.stdout)
        self.assertEqual(before, [(p.read_bytes(), p.stat().st_mtime_ns)
                                  for p in (alternate_index, target_index)])

    def test_hook_environment_without_argument_and_nonrepo_target(self):
        (self.repo / "hook-only.txt").write_text("hook content")
        hook_env = dict(self.env, GIT_DIR=str(self.repo / ".git"),
                        GIT_WORK_TREE=str(self.repo))
        result = self.report(env=hook_env, no_argument=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("hook-only.txt", result.stdout)
        result = self.report(self.root, env=hook_env)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("Git working repository", result.stderr)

    def test_explicit_target_preserves_normal_configuration(self):
        excludes = self.root / "global-ignore"
        excludes.write_text("globally-ignored.txt\n")
        config = self.root / "gitconfig"
        config.write_text('[core]\n\texcludesFile = "{}"\n'.format(
            excludes.as_posix()))
        (self.repo / "globally-ignored.txt").write_text("ignored content")
        (self.repo / "visible.txt").write_text("visible content")
        env = dict(self.env, GIT_CONFIG_GLOBAL=str(config))
        result = self.report(env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("visible.txt", result.stdout)
        self.assertNotIn("globally-ignored.txt", result.stdout)

    def test_rename_detection_preserves_git_configuration(self):
        (self.repo / "old.txt").write_text("fixture\n")
        self.git("add", "old.txt")
        self.git("-c", "user.name=Fixture", "-c",
                 "user.email=fixture@example.invalid", "-c",
                 "commit.gpgSign=false", "commit", "--quiet", "-m", "fixture")
        self.git("mv", "old.txt", "new.txt")
        for setting in (None, "false", "true"):
            if setting is not None:
                self.git("config", "status.renames", setting)
            status = self.git("--no-optional-locks", "status", "--porcelain=v1",
                              "-z", "--untracked-files=all",
                              "--ignore-submodules=none").stdout
            expected = (b"A  new.txt\0D  old.txt\0" if setting == "false"
                        else b"R  new.txt\0old.txt\0")
            self.assertEqual(status, expected)
            for no_argument in (False, True):
                with self.subTest(setting=setting, no_argument=no_argument):
                    result = self.report(no_argument=no_argument, cwd=self.repo)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, "")
                    self.assertEqual(result.stdout, render_report(parse_status(status)))

    def test_clean_and_nonrepo(self):
        result = self.report()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        for group in ("Conflicts", "Staged", "Unstaged", "Untracked"):
            self.assertIn("## {} (0)".format(group), result.stdout)
        result = self.report(self.root)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("Git working repository", result.stderr)

    def test_closed_stdout_pipe_at_both_report_sizes(self):
        for large in (False, True):
            with self.subTest(large=large):
                if large:
                    for number in range(2000):
                        (self.repo / (str(number) + "x" * 180)).touch()
                expected = render_report(parse_status(self.git(
                    "status", "--porcelain=v1", "-z").stdout))
                if large:
                    self.assertGreater(len(expected), 262144)
                else:
                    self.assertLess(len(expected), 4096)
                normal = self.report()
                self.assertEqual(normal.returncode, 0, normal.stderr)
                self.assertEqual(normal.stdout, expected)
                self.assertEqual(normal.stderr, "")
                reader, writer = os.pipe()
                # Close before spawning: no race with the child's first write.
                os.close(reader)
                try:
                    result = subprocess.run(
                        [sys.executable, "-B", str(SCRIPT), str(self.repo)],
                        env=self.env, stdout=writer, stderr=subprocess.PIPE,
                        text=True, check=False, timeout=30)
                finally:
                    os.close(writer)
                self.assertEqual(result.stderr, "")
                self.assertEqual(result.returncode, 1)

    def test_unreadable_untracked_directory_warns_without_raw_diagnostics(self):
        blocked = self.repo / "private-directory\nname"
        blocked.mkdir()
        (blocked / "hidden.txt").write_text("PRIVATE_HIDDEN_CONTENT")
        (self.repo / "visible.txt").write_text("PRIVATE_VISIBLE_CONTENT")
        mode = blocked.stat().st_mode
        try:
            blocked.chmod(0)
            try:
                os.listdir(str(blocked))
            except PermissionError:
                pass
            else:
                self.skipTest("Directory read permissions are not enforced")
            status = self.git(
                "--no-optional-locks", "status", "--porcelain=v1", "-z",
                "--untracked-files=all", "--renames", "--ignore-submodules=none")
            self.assertEqual(status.returncode, 0)
            self.assertTrue(status.stderr)
            self.assertNotIn(b"hidden.txt", status.stdout)
            result = self.report()
        finally:
            blocked.chmod(mode)
        self.assertEqual(result.returncode, 0)
        self.assertIn(quote_path("visible.txt"), result.stdout)
        self.assertNotIn("hidden.txt", result.stdout)
        self.assertEqual(result.stderr,
                         "warning: Git status reported diagnostics; the scope "
                         "report may be incomplete.\n")
        self.assertNotIn(blocked.name, result.stderr)
        self.assertNotIn("PRIVATE_", result.stdout + result.stderr)
        restored = self.report()
        self.assertEqual(restored.returncode, 0, restored.stderr)
        self.assertEqual(restored.stderr, "")
        self.assertIn(quote_path(blocked.name + "/hidden.txt"), restored.stdout)

    def test_dirty_submodule_overrides_ignore_settings(self):
        source = self.root / "submodule-source"
        source.mkdir()

        def source_git(*args):
            return subprocess.run(
                ["git", "-C", str(source), *args], env=self.env,
                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        commit_args = ("-c", "user.name=Fixture", "-c",
                       "user.email=fixture@example.invalid", "-c",
                       "commit.gpgSign=false", "commit", "--quiet", "-m", "fixture")
        source_git("init", "--quiet")
        (source / "tracked.txt").write_text("initial\n")
        source_git("add", "tracked.txt")
        source_git(*commit_args)
        # Permit only this local fixture clone; no network or persistent setting.
        self.git("-c", "protocol.file.allow=always", "submodule", "add",
                 "--quiet", str(source), "nested")
        self.git(*commit_args)
        nested = self.repo / "nested"
        for setting in ("diff.ignoreSubmodules", "submodule.nested.ignore"):
            for ignore in ("all", "dirty", "untracked"):
                self.git("config", setting, ignore)
                for dirty in ("tracked", "untracked"):
                    with self.subTest(setting=setting, ignore=ignore, dirty=dirty):
                        clean = self.report()
                        self.assertEqual(clean.returncode, 0, clean.stderr)
                        self.assertIn("## Unstaged (0)", clean.stdout)
                        path = nested / ("tracked.txt" if dirty == "tracked"
                                         else "new.txt")
                        path.write_text("PRIVATE_NESTED_CONTENT\n")
                        result = self.report()
                        if dirty == "tracked":
                            path.write_text("initial\n")
                        else:
                            path.unlink()
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertIn("## Unstaged (1)", result.stdout)
                        self.assertIn('- ` M` ' + quote_path("nested"), result.stdout)
                        self.assertNotIn("tracked.txt", result.stdout)
                        self.assertNotIn("new.txt", result.stdout)
                        self.assertNotIn("PRIVATE_NESTED_CONTENT", result.stdout)
                self.git("config", "--unset", setting)

    def test_mixed_untracked_ignored_and_read_only(self):
        name = 'mixed space\tline\n"`|é.txt'
        path = self.repo / name
        path.write_text("PRIVATE_STAGED_CONTENT", encoding="utf-8")
        self.git("add", "--", name)
        path.write_text("PRIVATE_WORKTREE_CONTENT", encoding="utf-8")
        (self.repo / ".gitignore").write_text("ignored*\n", encoding="utf-8")
        (self.repo / "ignored-secret").write_text("PRIVATE_IGNORED_CONTENT")
        (self.repo / "untracked directory").mkdir()
        (self.repo / "untracked directory" / "new file").write_text("PRIVATE_NEW_CONTENT")
        index = self.repo / ".git" / "index"
        before = (index.read_bytes(), index.stat().st_mtime_ns)
        result = self.report()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("## Staged (1)", result.stdout)
        self.assertIn("## Unstaged (1)", result.stdout)
        self.assertIn("## Untracked (2)", result.stdout)
        self.assertEqual(result.stdout.count("(staged and unstaged)"), 2)
        self.assertEqual(result.stdout.count(quote_path(name)), 2)
        self.assertIn('untracked directory/new file', result.stdout)
        self.assertNotIn("ignored-secret", result.stdout)
        self.assertNotIn("PRIVATE_", result.stdout)
        self.assertEqual(before, (index.read_bytes(), index.stat().st_mtime_ns))
        subdirectory_result = self.report(self.repo / "untracked directory")
        self.assertEqual(result.stdout, subdirectory_result.stdout)

    def test_execute_only_git_directory_without_index(self):
        (self.repo / "visible.txt").write_text("fixture\n")
        git_dir = self.repo / ".git"
        self.assertFalse((git_dir / "index").exists())
        mode = git_dir.stat().st_mode
        try:
            git_dir.chmod(0o100)
            try:
                os.listdir(str(git_dir))
            except PermissionError:
                pass
            else:
                self.skipTest("Directory read permissions are not enforced")
            status = self.git("--no-optional-locks", "status",
                              "--porcelain=v1", "-z",
                              "--untracked-files=all").stdout
            self.assertEqual(status, b"?? visible.txt\0")
            for inherited in (False, True):
                with self.subTest(inherited=inherited):
                    result = self.report(no_argument=inherited, cwd=self.repo)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, "")
                    self.assertEqual(result.stdout, render_report(parse_status(status)))
                    self.assertFalse((git_dir / "index").exists())
        finally:
            git_dir.chmod(mode)

    def test_split_index_repository_path_with_symlink_parent(self):
        (self.repo / "outer.txt").write_text("outer\n")
        self.git("add", "outer.txt")
        inner = self.repo / "inner"
        inner.mkdir()

        def inner_git(*args):
            return subprocess.run(["git", "-C", str(inner)] + list(args),
                                  env=self.env, check=True, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE)

        inner_git("init", "--quiet")
        (inner / "inner.txt").write_text("inner\n")
        inner_git("add", "inner.txt")
        inner_git("update-index", "--split-index")
        (inner / "subdirectory").mkdir()
        (self.repo / "link").symlink_to(inner / "subdirectory",
                                       target_is_directory=True)
        shared = list((inner / ".git").glob("sharedindex.*"))
        self.assertTrue(shared)
        paths = [self.repo / ".git" / "index", inner / ".git" / "index"] + shared
        for directory in (str(self.repo / "link" / ".."), "repository/link/.."):
            with self.subTest(directory=directory):
                status = subprocess.run(
                    ["git", "--no-optional-locks", "-C", directory, "status",
                     "--porcelain=v1", "-z", "--untracked-files=all",
                     "--ignore-submodules=none"], cwd=str(self.root), env=self.env,
                    check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                self.assertEqual(status.stdout, b"A  inner.txt\0")
                for path in paths:
                    os.utime(str(path), ns=(1000000000000000000,) * 2)
                before = [(p.read_bytes(), p.stat().st_mtime_ns) for p in paths]
                result = self.report(directory)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")
                self.assertEqual(result.stdout, render_report(parse_status(status.stdout)))
                self.assertEqual(before, [(p.read_bytes(), p.stat().st_mtime_ns)
                                          for p in paths])
                self.assertEqual(set(shared),
                                 set((inner / ".git").glob("sharedindex.*")))

    def test_split_index_preserves_bytes_and_mtime(self):
        tracked = self.repo / "tracked.txt"
        tracked.write_text("initial\n")
        self.git("add", "tracked.txt")
        self.git("-c", "user.name=Fixture", "-c",
                 "user.email=fixture@example.invalid", "-c",
                 "commit.gpgSign=false", "commit", "--quiet", "-m", "fixture")
        self.git("config", "core.splitIndex", "true")
        self.git("update-index", "--split-index")
        for dirty in (False, True):
            if dirty:
                tracked.write_text("staged\n")
                self.git("add", "tracked.txt")
                tracked.write_text("unstaged\n")
                (self.repo / "new.txt").write_text("untracked\n")
            for inherited in (False, True):
                with self.subTest(dirty=dirty, inherited=inherited):
                    paths = [self.repo / ".git" / "index"]
                    shared = list((self.repo / ".git").glob("sharedindex.*"))
                    self.assertTrue(shared)
                    paths.extend(shared)
                    # A fixed old timestamp exposes writes even on filesystems
                    # whose timestamp resolution is coarser than this test.
                    for path in paths:
                        os.utime(str(path), ns=(1000000000000000000,) * 2)
                    before = [(p.read_bytes(), p.stat().st_mtime_ns) for p in paths]
                    result = self.report(no_argument=inherited, cwd=self.repo)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, "")
                    for group in ("Staged", "Unstaged", "Untracked"):
                        self.assertIn("## {} ({})".format(group, int(dirty)),
                                      result.stdout)
                    if dirty:
                        self.assertIn('- `MM` ' + quote_path("tracked.txt"),
                                      result.stdout)
                        self.assertIn(quote_path("new.txt"), result.stdout)
                    self.assertEqual(before, [(p.read_bytes(), p.stat().st_mtime_ns)
                                              for p in paths])
                    self.assertEqual(set(shared),
                                     set((self.repo / ".git").glob("sharedindex.*")))

    def test_split_index_racy_entry_matches_git_status(self):
        self.git("config", "core.trustctime", "false")
        self.git("config", "core.checkStat", "minimal")
        tracked = self.repo / "tracked.txt"
        tracked.write_bytes(b"initial\n")
        timestamp = 1000000000000000000
        os.utime(str(tracked), ns=(timestamp, timestamp))
        self.git("add", "tracked.txt")
        self.git("-c", "user.name=Fixture", "-c",
                 "user.email=fixture@example.invalid", "-c",
                 "commit.gpgSign=false", "commit", "--quiet", "-m", "fixture")
        self.git("update-index", "--split-index")
        index = self.repo / ".git" / "index"
        os.utime(str(index), ns=(timestamp, timestamp))
        shared = list((self.repo / ".git").glob("sharedindex.*"))
        self.assertTrue(shared)
        paths = [index] + shared
        for dirty in (False, True):
            if dirty:
                tracked.write_bytes(b"changed\n")
                os.utime(str(tracked), ns=(timestamp, timestamp))
            status = self.git("--no-optional-locks", "status", "--porcelain=v1",
                              "-z", "--untracked-files=all",
                              "--ignore-submodules=none").stdout
            self.assertEqual(status, b" M tracked.txt\0" if dirty else b"")
            for inherited in (False, True):
                with self.subTest(dirty=dirty, inherited=inherited):
                    before = [(p.read_bytes(), p.stat().st_mtime_ns) for p in paths]
                    result = self.report(no_argument=inherited, cwd=self.repo)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, "")
                    self.assertEqual(result.stdout, render_report(parse_status(status)))
                    self.assertEqual(before, [(p.read_bytes(), p.stat().st_mtime_ns)
                                              for p in paths])
                    self.assertEqual(set(shared),
                                     set((self.repo / ".git").glob("sharedindex.*")))

    def test_split_index_in_linked_worktree_with_alternate_index(self):
        (self.repo / "tracked.txt").write_text("initial\n")
        self.git("add", "tracked.txt")
        self.git("-c", "user.name=Fixture", "-c",
                 "user.email=fixture@example.invalid", "-c",
                 "commit.gpgSign=false", "commit", "--quiet", "-m", "fixture")
        linked = self.root / "linked"
        self.git("worktree", "add", "--quiet", "--detach", str(linked))
        alternate = self.root / "alternate-index"
        env = dict(self.env, GIT_INDEX_FILE=str(alternate))

        def linked_git(*args):
            return subprocess.run(["git", "-C", str(linked)] + list(args),
                                  env=env, check=True, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE)

        linked_git("read-tree", "HEAD")
        (linked / "staged.txt").write_text("staged\n")
        linked_git("add", "staged.txt")
        linked_git("update-index", "--split-index")
        git_dir = Path(os.fsdecode(linked_git("rev-parse", "--absolute-git-dir")
                                   .stdout[:-1]))
        shared = list(git_dir.glob("sharedindex.*"))
        self.assertTrue(shared)
        paths = [alternate, git_dir / "index", self.repo / ".git" / "index"] + shared
        for path in paths:
            os.utime(str(path), ns=(1000000000000000000,) * 2)
        before = [(p.read_bytes(), p.stat().st_mtime_ns) for p in paths]
        result = self.report(no_argument=True, cwd=linked, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertIn('- `A ` ' + quote_path("staged.txt"), result.stdout)
        self.assertIn("## Unstaged (0)", result.stdout)
        self.assertEqual(before, [(p.read_bytes(), p.stat().st_mtime_ns) for p in paths])

    def test_staged_add_with_unstaged_deletion(self):
        path = self.repo / "removed"
        path.write_text("content")
        self.git("add", "--", "removed")
        path.unlink()
        result = self.report()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count('`AD`'), 2)

    def test_all_unmerged_index_states_appear_only_in_conflicts(self):
        # Git derives each unmerged XY from the present base/ours/theirs stages.
        stages_by_status = {
            "DD": (1,), "AU": (2,), "UD": (1, 2), "UA": (3,),
            "DU": (1, 3), "AA": (2, 3), "UU": (1, 2, 3),
        }
        mixed = self.repo / "mixed.txt"
        mixed.write_text("staged\n")
        self.git("add", "--", mixed.name)
        oid = self.git("hash-object", "-w", "--", mixed.name).stdout.decode().strip()
        mixed.write_text("unstaged\n")
        records = []
        for status, stages in stages_by_status.items():
            name = "conflict-{}.txt".format(status)
            (self.repo / name).write_text("unresolved\n")
            records.extend("100644 {} {}\t{}\n".format(oid, stage, name)
                           for stage in stages)
        subprocess.run(
            ["git", "-C", str(self.repo), "update-index", "--index-info"],
            input="".join(records).encode(), env=self.env, check=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        changes = parse_status(self.git("status", "--porcelain=v1", "-z").stdout)
        actual = {c.path: c.index + c.worktree for c in changes}
        for status in stages_by_status:
            self.assertEqual(actual["conflict-{}.txt".format(status)], status)
        index = self.repo / ".git" / "index"
        before = (index.read_bytes(), index.stat().st_mtime_ns)
        result = self.report()
        self.assertEqual(result.returncode, 0, result.stderr)
        conflicts, normal = result.stdout.split("## Staged", 1)
        self.assertIn("## Conflicts (7)", conflicts)
        self.assertNotIn("(staged and unstaged)", conflicts)
        for status in stages_by_status:
            name = "conflict-{}.txt".format(status)
            self.assertEqual(result.stdout.count(quote_path(name)), 1)
            self.assertIn("- `{}` {}".format(status, quote_path(name)), conflicts)
            self.assertNotIn(name, normal)
        self.assertIn("## Staged (1)", result.stdout)
        self.assertIn("## Unstaged (1)", result.stdout)
        self.assertEqual(normal.count('`AM`'), 2)
        self.assertEqual(normal.count("(staged and unstaged)"), 2)
        self.assertEqual(before, (index.read_bytes(), index.stat().st_mtime_ns))


class HelpTests(unittest.TestCase):
    def test_help_with_open_and_closed_stdout(self):
        expected = None
        for flag in ("-h", "--help"):
            for unbuffered in (False, True):
                with self.subTest(flag=flag, unbuffered=unbuffered):
                    command = [sys.executable, "-B"]
                    if unbuffered:
                        command.append("-u")
                    command.extend([str(SCRIPT), flag])
                    normal = subprocess.run(
                        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        text=True, check=False, timeout=30)
                    self.assertEqual(normal.returncode, 0, normal.stderr)
                    self.assertEqual(normal.stderr, "")
                    self.assertIn("usage:", normal.stdout)
                    self.assertIn("Summarize Git path status", normal.stdout)
                    self.assertIn("repository directory", normal.stdout)
                    self.assertIn("-h, --help", normal.stdout)
                    if expected is None:
                        expected = normal.stdout
                    self.assertEqual(normal.stdout, expected)
                    reader, writer = os.pipe()
                    os.close(reader)
                    try:
                        result = subprocess.run(
                            command, stdout=writer, stderr=subprocess.PIPE,
                            text=True, check=False, timeout=30)
                    finally:
                        os.close(writer)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertEqual(result.stderr, "")

    def test_usage_error(self):
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--unknown-option"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, check=False, timeout=30)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("usage:", result.stderr)
        self.assertIn("unrecognized arguments: --unknown-option", result.stderr)


class DiagnosticTests(unittest.TestCase):
    def test_unrelated_stdout_errors_propagate(self):
        result = subprocess.CompletedProcess([], 0, b"", b"")
        for argv, operation in ((argv, operation)
                                for argv in ([], ["-h"], ["--help"])
                                for operation in ("write", "flush")):
            with self.subTest(argv=argv, operation=operation):
                stdout = mock.Mock()
                error = OSError(errno.ENOSPC, "No space left on device")
                getattr(stdout, operation).side_effect = error
                with mock.patch("change_report.subprocess.run", return_value=result), \
                        mock.patch("change_report.read_only_index",
                                   return_value=nullcontext(None)), \
                        mock.patch("sys.stdout", stdout):
                    with self.assertRaises(OSError) as caught:
                        main(argv)
                self.assertIs(caught.exception, error)

    def test_successful_status_diagnostics_are_sanitized(self):
        # Do not depend on Git's diagnostic language or text encoding.
        for diagnostics in (b"", b"localized diagnostic: private-path\n\xff"):
            with self.subTest(diagnostics=bool(diagnostics)):
                result = subprocess.CompletedProcess([], 0, b"", diagnostics)
                stdout, stderr = io.StringIO(), io.StringIO()
                with mock.patch("change_report.subprocess.run", return_value=result), \
                        mock.patch("change_report.read_only_index",
                                   return_value=nullcontext(None)), \
                        mock.patch("sys.stdout", stdout), \
                        mock.patch("sys.stderr", stderr):
                    code = main([])
                self.assertEqual(code, 0)
                self.assertIn("## Untracked (0)", stdout.getvalue())
                self.assertEqual(stderr.getvalue(),
                                 "warning: Git status reported diagnostics; the "
                                 "scope report may be incomplete.\n"
                                 if diagnostics else "")


class PorcelainTests(unittest.TestCase):
    def test_rename_destination_precedes_source_and_mixed_status(self):
        for status in (b"R ", b"RM", b" R"):
            with self.subTest(status=status):
                changes = parse_status(status + b" new\nname\0old name\0?? next\0")
                self.assertEqual(changes[0].source, "old name")
                self.assertEqual(changes[0].path, "new\nname")
                self.assertEqual(changes[1].path, "next")
                self.assertIn(quote_path("old name") + " -> " + quote_path("new\nname"),
                              render_report(changes))

    def test_unusual_bytes_and_markdown(self):
        changes = parse_status(b"?? quote\"`|\t\n\xff\0")
        report = render_report(changes)
        self.assertIn("\\t\\n", report)
        self.assertTrue(report.isascii())
        self.assertIn('`` ', report)

    def test_missing_rename_source(self):
        with self.assertRaisesRegex(ValueError, "rename source"):
            parse_status(b"R  destination\0")


if __name__ == "__main__":
    unittest.main()
