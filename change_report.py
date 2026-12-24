#!/usr/bin/env python3
"""Summarize Git path status without reading or displaying file contents."""

import argparse
from contextlib import contextmanager
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass


# Repository-local overrides can be exported by hooks. Keep configuration and
# other process settings intact when selecting an explicit repository.
REPOSITORY_ENV_VARS = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_GRAFT_FILE", "GIT_SHALLOW_FILE", "GIT_IMPLICIT_WORK_TREE",
    "GIT_PREFIX", "GIT_NO_REPLACE_OBJECTS", "GIT_REPLACE_REF_BASE",
)


@dataclass(frozen=True)
class Change:
    index: str
    worktree: str
    path: str
    source: str = None


def parse_status(data):
    """Parse porcelain v1 -z; rename records contain destination then source."""
    records = iter(data.split(b"\0"))
    changes = []
    for record in records:
        if not record:
            continue
        if len(record) < 4 or record[2:3] != b" ":
            raise ValueError("Invalid Git status record")
        index, worktree = chr(record[0]), chr(record[1])
        source = None
        if index in "RC" or worktree in "RC":
            source_record = next(records, b"")
            if not source_record:
                raise ValueError("Missing Git rename source")
            source = os.fsdecode(source_record)
        changes.append(Change(index, worktree, os.fsdecode(record[3:]), source))
    return changes


def quote_path(path):
    # JSON escapes control characters and undecodable filesystem bytes. Variable
    # code-span delimiters keep literal Markdown (including backticks) harmless.
    value = json.dumps(path, ensure_ascii=True)
    delimiter = "`" * (1 + max((len(s) for s in re.findall(r"`+", value)), default=0))
    return delimiter + " " + value + " " + delimiter


def render_report(changes):
    unmerged = {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}
    conflicts = []
    ordinary = []
    for change in changes:
        target = conflicts if change.index + change.worktree in unmerged else ordinary
        target.append(change)
    groups = [
        ("Conflicts", conflicts),
        ("Staged", [c for c in ordinary if c.index not in " ?!"]),
        ("Unstaged", [c for c in ordinary if c.worktree not in " ?!"]),
        ("Untracked", [c for c in ordinary if c.index == "?"]),
    ]
    lines = ["# Local Git change report", "",
             "Paths are relative to the repository root. Status codes are Git's "
             "`XY` (index, worktree). Paths use JSON escaping.", "",
             "This is a scope summary, not a check for sensitive file contents.", ""]
    for title, entries in groups:
        lines.extend(["## {} ({})".format(title, len(entries)), ""])
        for change in entries:
            path = quote_path(change.path)
            if change.source is not None:
                path = quote_path(change.source) + " -> " + path
            mixed = (title != "Conflicts" and change.index not in " ?!"
                     and change.worktree not in " ?!")
            lines.append("- `{}` {}{}".format(
                change.index + change.worktree, path,
                " (staged and unstaged)" if mixed else ""))
        if not entries:
            lines.append("None.")
        lines.append("")
    return "\n".join(lines)


def write_stdout(text):
    try:
        print(text, end="")
        # Small reports and help may stay buffered until interpreter shutdown.
        sys.stdout.flush()
    except BrokenPipeError:
        # Prevent shutdown from retrying buffered output to the closed reader.
        with open(os.devnull, "w") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
        return 1
    return 0


class ReportArgumentParser(argparse.ArgumentParser):
    def print_help(self, file=None):
        if file is not None and file is not sys.stdout:
            return super().print_help(file)
        # Use the same error handling as reports, even on Python versions whose
        # argparse output helper suppresses write errors.
        if write_stdout(self.format_help()):
            self.exit(1)


@contextmanager
def read_only_index(git, env):
    """Expand a split index in scratch space before status reads it."""
    def git_path(*options):
        result = subprocess.run(git + ["rev-parse"] + list(options), env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if result.returncode:
            raise ValueError("Git status failed; the directory must be an "
                             "accessible Git working repository.")
        path = os.fsdecode(result.stdout[:-1])
        # Resolve symlinks before parent components, matching Git's -C lookup.
        # Lexical normalization of link/.. can select another repository's index.
        return os.path.realpath(os.path.join(git[-1], path))

    index = git_path("--git-path", "index")
    # An unborn repository may have no index at all. In that case there is
    # nothing to snapshot, and Git need not be able to list its directory.
    if not os.path.exists(index):
        yield env
        return

    git_dir = git_path("--absolute-git-dir")
    shared = [name for name in os.listdir(git_dir)
              if name.startswith("sharedindex.")]
    if not shared:
        yield env
        return

    common_dir = git_path("--git-common-dir")
    with tempfile.TemporaryDirectory(prefix="change-report-") as scratch:
        # Git freshens shared indexes even with optional locks disabled. Give
        # update-index a private Git directory so it only touches scratch files.
        for name in ["HEAD"] + shared:
            shutil.copyfile(os.path.join(git_dir, name), os.path.join(scratch, name))
        scratch_index = os.path.join(scratch, "index")
        index_times = None
        if os.path.exists(index):
            index_stat = os.stat(index)
            index_times = (index_stat.st_atime_ns, index_stat.st_mtime_ns)
            shutil.copyfile(index, scratch_index)
            # Git uses the index mtime to identify entries whose stat data may
            # hide same-size edits. Preserve that boundary during expansion.
            os.utime(scratch_index, ns=index_times)
        private_env = dict(os.environ if env is None else env,
                           GIT_DIR=scratch, GIT_COMMON_DIR=common_dir,
                           GIT_INDEX_FILE=scratch_index)
        result = subprocess.run(git + ["update-index", "--no-split-index"],
                                env=private_env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        if result.returncode:
            raise ValueError("Could not prepare a read-only Git index snapshot")
        if index_times is not None:
            # Expansion rewrites the index; status needs the original boundary
            # too, rather than the scratch file's newer creation time.
            os.utime(scratch_index, ns=index_times)
        # Use the original repository selection and configuration for status;
        # only its index is replaced with the now standalone disposable copy.
        yield dict(os.environ if env is None else env,
                   GIT_INDEX_FILE=scratch_index)


def main(argv=None):
    parser = ReportArgumentParser(description=__doc__)
    parser.add_argument("repository", nargs="?", default=None,
                        help="repository directory (default: current directory)")
    args = parser.parse_args(argv)
    if args.repository == "":
        print("error: repository argument must not be empty", file=sys.stderr)
        return 1
    env = None
    if args.repository is not None:
        env = os.environ.copy()
        for name in REPOSITORY_ENV_VARS:
            env.pop(name, None)
    try:
        git = ["git", "--no-optional-locks", "-C",
               args.repository if args.repository is not None else "."]
        with read_only_index(git, env) as status_env:
            result = subprocess.run(
                git + ["status", "--porcelain=v1", "-z", "--untracked-files=all",
                       "--ignore-submodules=none"],
                env=status_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                check=False)
        if result.returncode:
            print("error: Git status failed; the directory must be an accessible "
                  "Git working repository.", file=sys.stderr)
            return 1
        if result.stderr:
            # Successful status can still omit unreadable directories. Avoid
            # matching localized diagnostics or exposing their raw path text.
            print("warning: Git status reported diagnostics; the scope report "
                  "may be incomplete.", file=sys.stderr)
        report = render_report(parse_status(result.stdout))
    except (OSError, ValueError) as error:
        print("error: {}".format(error), file=sys.stderr)
        return 1
    return write_stdout(report)


if __name__ == "__main__":
    sys.exit(main())
