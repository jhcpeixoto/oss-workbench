# oss-workbench

`change_report.py` prints a read-only Markdown summary of local Git work using
Python 3.7+ and Git. It uses only the Python standard library.

```sh
python3 change_report.py
python3 change_report.py /path/to/repository
python3 -B -m unittest -v
```

An explicit repository path (including `.`) takes precedence over inherited
repository-specific Git environment variables, such as a hook's `GIT_DIR`,
`GIT_WORK_TREE`, or `GIT_INDEX_FILE`. With no argument, Git's inherited
repository selection is preserved. Normal Git configuration is retained in
both cases, except for submodule ignore settings as described below.
An explicitly empty repository argument (`""`) is rejected with an error on
stderr, a nonzero exit code, and no report. Whitespace in repository paths is
preserved. Repository paths containing symlinks and `..` follow Git's filesystem
resolution, including when preparing a split-index snapshot.

The report groups conflicts, staged, unstaged, and untracked paths. Unresolved
paths appear once in Conflicts with their original Git `XY` status; all seven
unmerged states (`DD`, `AU`, `UD`, `UA`, `DU`, `AA`, `UU`) are recognized.
Ordinary mixed changes appear in both relevant groups with their full Git `XY`
status (index, worktree). Rename detection follows Git configuration; with
`status.renames=false`, staged moves appear as separate additions and deletions.
Detected renames show `source -> destination`. Paths are repository-root-relative, JSON-escaped,
and protected as Markdown code spans, so spaces, control characters, Unicode,
and literal backticks remain unambiguous. Untracked directories are expanded to
individual files; ignored untracked files are excluded.

Submodules are reported by their submodule path only, without listing nested
files or their contents. The report uses `--ignore-submodules=none` so changed
commits, modified tracked files, and untracked files in submodules remain visible
regardless of `diff.ignoreSubmodules` or per-submodule ignore settings. This
deliberately favors a complete local scope summary over configured hiding of
submodule changes.

The CLI parses NUL-separated Git porcelain records, including the separate
rename source field. It never outputs file contents, changes Git configuration,
or stages changes; optional Git index writes are disabled. A directory outside
a working repository produces an error on stderr and a nonzero exit code.
For a split index, the CLI expands a temporary copy into a standalone index
before running status, preserving the original index and shared index contents
and modification times. The temporary index retains the original index timestamp
so Git still checks for same-size worktree edits with matching file timestamps.
Temporary index files are removed after the report.
When no index exists, index preparation is skipped; reporting such a repository
does not require permission to list its Git directory.
If Git status succeeds but emits diagnostics (for example, because an unreadable
directory hides untracked files), the CLI still prints the report and exits zero,
but warns on stderr that the scope report may be incomplete. Diagnostics are
not matched by language or printed verbatim. A normal clean report leaves stderr
empty.
If a downstream pipe reader closes early, the CLI exits with status 1 without
a traceback or shutdown diagnostic. This applies to reports and `-h` / `--help`
output, with buffered or unbuffered Python. Other stdout write errors are not
suppressed.
The report describes scope only: it does not establish that files are safe to
share or inspect their contents for secrets. Like `git status`, it is a snapshot
and may become stale if files change concurrently.

Tests use disposable repositories and isolated Git settings; the local-only
submodule fixture creates commits exclusively inside temporary repositories.
Integration coverage checks mixed changes, deletion, ignored and untracked
paths, all seven unmerged states using real Git index stages, unusual filenames,
subdirectory invocation, index preservation (including clean and dirty split
indexes and an alternate split index in a linked worktree), explicit targets under hook
environments with an alternate index, inherited defaults, Git configuration, and
nonrepository errors. Submodule coverage checks tracked and untracked dirtiness
under diff and per-submodule ignore settings. Rename coverage checks default,
enabled, and disabled detection with explicit and inherited repository selection,
as well as parser unit tests for rename records.
