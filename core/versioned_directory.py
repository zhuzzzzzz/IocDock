import fcntl
import os
import re
import shutil
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime
from enum import Enum

from core.exceptions import (
    GitTimeoutError,
    RepositoryExistsError,
    UncommittedChangesError,
    VersionedDirectoryError,
)
from core.utils import preserve_error

DEFAULT_HISTORY_LIMIT = 100


class DirectoryState(str, Enum):

    NO_DIRECTORY = "no_directory"  # the directory is not there, or is not a directory
    NO_GIT = "no_git"  # git is not installed, or not in PATH
    IO_ERROR = "io_error"  # a filesystem error is not evidence of repository damage
    NO_REPOSITORY = "no_repository"  # there is no .git in the directory
    UNREADABLE = "unreadable"  # there is, but git says it cannot read it
    TIMEOUT = "timeout"  # git did not answer in time: nothing is known about it
    NO_COMMIT = "no_commit"  # a repository that has not recorded anything yet
    OK = "ok"  # it has a latest commit, and what differs from it is known


_UNKNOWN_STATES = (
    DirectoryState.NO_DIRECTORY,
    DirectoryState.NO_GIT,
    DirectoryState.IO_ERROR,
    DirectoryState.TIMEOUT,
)


# A commit id as callers write it: 4 to 64 lowercase hex digits, a shortened or a
# full id. Nothing else is handed to git as a commit: no branch name, option or range.
_COMMIT_ID_PATTERN = re.compile(r"[0-9a-f]{4,64}")

# the git commands that take the lock on the index (.git/index.lock)
_INDEX_WRITERS = ("add", "commit", "checkout", "read-tree")


class VersionedDirectory:
    """The version history of one directory, kept by git in the .git inside it.

    It can be used on any directory. It is deliberately narrow: local only, one
    branch (main), always the same author. It is not a general wrapper of git.

    Isolation:
        git is run on exactly this directory, and never looks for a repository
        above it. The user's own git configuration is not read (a global hook,
        signing, line-ending or ignore setting changes nothing here), and neither
        are the GIT_* variables of the process. The hooks of the repository, and
        programs set in its own config, are not run. A name given to git is the
        name of a file, never a pattern.

    Errors:
        A failing git command raises VersionedDirectoryError with what git
        printed. A directory that is not there, or is not a directory, raises
        FileNotFoundError or NotADirectoryError, as the os functions do. check()
        is the exception: it never raises, it answers with a DirectoryState.

    Locking:
        commit(), restore() and restore_file() change the history. They wait for
        each other, in threads and in processes, with a lock in the .git directory:
        two of them at the same time are done one after the other, and neither
        fails. What only looks (head(), history(), status(), diff(), ...) takes no
        lock and never waits. repair() takes none either: it is for a repository
        that cannot be read.

    Time limits:
        A git command that only looks gets `timeout` seconds. One that writes (add,
        commit, ...) gets `write_timeout`, which is also how long a write waits for
        the lock. A git that is killed for taking longer leaves .git/index.lock
        behind, which would stop every later commit: the lock is removed again."""

    # ---- setting up ------------------------------------------------------------------

    def __init__(self, path, timeout=10, write_timeout=60):
        """Bind to the directory at `path`. Nothing is read or made yet.

        `timeout` is how many seconds a git command that only looks may take.
        `write_timeout` is how many one that writes may take, and how long a write
        waits for the lock."""
        self.path = os.path.abspath(path)
        self.timeout = timeout
        self.write_timeout = write_timeout

    def is_initialized(self):
        """Whether the directory has a .git in it, that is, init() was done.

        Only the presence of the .git directory is looked at. Whether it works is
        another matter: see check()."""
        return os.path.isdir(os.path.join(self.path, ".git"))

    def init(self, ignore=()):
        """Make the directory a repository, with no commit in it yet.

        `ignore` are .gitignore patterns for what is not to be tracked (build output,
        ...). They replace the .gitignore the directory already has.

        Raises:
            FileNotFoundError        the directory is not there
            NotADirectoryError       the path is there, but is not a directory
            RepositoryExistsError    there is a repository in it already

        Note: names like .git.broken-* are never recorded. repair() renames a broken
        .git to one, and it is a repository of its own, not part of this one."""
        self._check_directory()
        if self.is_initialized():
            raise RepositoryExistsError(f"there is a repository in {self.path} already")
        self._git("init", "--quiet", "--initial-branch=main", ".")
        # written here, not in repair(): a repository made again by hand needs it too
        exclude = os.path.join(self.path, ".git", "info", "exclude")
        os.makedirs(os.path.dirname(exclude), exist_ok=True)
        with open(exclude, "a", encoding="utf-8") as f:
            f.write("\n.git.broken-*\n")
        if ignore:
            with open(
                os.path.join(self.path, ".gitignore"), "w", encoding="utf-8"
            ) as f:
                f.write("".join(f"{pattern}\n" for pattern in ignore))

    # ---- where it stands -------------------------------------------------------------

    def check(self):
        """Say how the directory stands. It never raises.

        Returns a dict:
            state    a DirectoryState
            head     the id of the latest commit, None when there is none
            branch   the branch HEAD is on: "main" as this class makes it, "(detached)"
                     when HEAD points to a commit directly. None when git could not be
                     asked, or there is no repository. It is only told, not judged: a
                     branch other than main changes no state
            changes  what status() says; empty when git could not be asked
            error    what went wrong when git could not be asked or cannot read the
                     repository, "" otherwise

        It asks, in this order: is the directory there, can git be run, is there a
        repository, can git read it (and answer in time), is there a commit. The first
        question answered no gives the state. Even a repository that git cannot read is
        just an answer (UNREADABLE).

        With no commit yet (NO_COMMIT), `changes` lists every file as added. What to
        make of that is for the caller to say.

        The latest commit and the changes come from one git command, so they are about
        the same commit, even when another process makes a commit meanwhile."""
        try:
            self._check_directory()
        except (FileNotFoundError, NotADirectoryError) as e:
            return self._report(DirectoryState.NO_DIRECTORY, error=str(e))
        except OSError as e:
            return self._report(DirectoryState.IO_ERROR, error=str(e))
        if shutil.which("git") is None:
            return self._report(
                DirectoryState.NO_GIT, error="git is not installed or not in PATH"
            )
        if not self.is_initialized():
            return self._report(DirectoryState.NO_REPOSITORY)
        try:
            head, branch, changes = self.read_state()
        except GitTimeoutError as e:
            return self._report(DirectoryState.TIMEOUT, error=str(e))
        except OSError as e:
            return self._report(DirectoryState.IO_ERROR, error=str(e))
        except VersionedDirectoryError as e:
            return self._report(DirectoryState.UNREADABLE, error=str(e))
        state = DirectoryState.OK if head is not None else DirectoryState.NO_COMMIT
        return self._report(state, head=head, branch=branch, changes=changes)

    @staticmethod
    def _report(state, head=None, branch=None, changes=None, error=""):
        """Build the dict that check() returns."""
        if changes is None:
            changes = {"modified": [], "added": [], "deleted": []}
        return {
            "state": state,
            "head": head,
            "branch": branch,
            "changes": changes,
            "error": error,
        }

    def read_state(self):
        """Read the latest commit and changes, propagating errors to the caller.

        Returns (head, branch, changes), all from one git command, so that they are
        about the same commit. See _get_status_with_head().

        Raises:
            VersionedDirectoryError  git cannot read the repository. Also when it knows
                                     of no commit but the log of HEAD (.git/logs/HEAD,
                                     which a new repository does not have) remembers
                                     some: the branch is lost, and to look like a new
                                     repository would be wrong.
            GitTimeoutError          git did not answer in time. That says nothing about
                                     damage."""
        if not self.is_initialized():
            raise VersionedDirectoryError(f"no git repository in {self.path}")
        head, branch, changes = self._get_status_with_head()
        if head is None:
            remembered = self._get_last_logged_commit()
            if remembered is not None:
                raise VersionedDirectoryError(
                    f"{self.path}: main points to no commit, but the log of HEAD remembers "
                    f"commits (the newest that is still there: {remembered[:8]}): "
                    "repair() points main there again"
                )
        return head, branch, changes

    def _get_last_logged_commit(self):
        """Find the newest commit that the log of HEAD names and that is still there.

        Returns its id, or None when there is none. A repository that never had a
        commit has no such log. Only the last 50 entries of it are looked at."""
        try:
            with open(os.path.join(self.path, ".git", "logs", "HEAD"), "rb") as f:
                lines = f.read().decode("utf-8", "replace").split("\n")
        except FileNotFoundError:
            return None
        for line in reversed([line for line in lines if line.strip()][-50:]):
            fields = line.split(" ", 2)  # <old id> <new id> <who and when>	<what>
            if len(fields) < 2 or not _COMMIT_ID_PATTERN.fullmatch(fields[1]):
                continue
            if (
                self._git(
                    "cat-file", "-e", f"{fields[1]}^{{commit}}", check=False
                ).returncode
                == 0
            ):
                return fields[1]
        return None

    def head(self):
        """Give the id of the latest commit, or None when there is none yet.

        Returns the full id. It is what HEAD ends at: HEAD points to main, and main to
        the latest commit.

        Raises VersionedDirectoryError when git cannot read the repository."""
        result = self._git("rev-parse", "--verify", "--quiet", "HEAD", check=False)
        if result.returncode not in (0, 1):  # 1 is "there is no such commit"
            raise VersionedDirectoryError(
                f"git rev-parse failed in {self.path}: {result.stderr.strip()}"
            )
        return result.stdout.strip() or None

    def status(self):
        """List what differs from the latest commit.

        Returns a dict that always has these three keys, each a list of paths:
            modified  files that are in the latest commit, and differ now (content
                      or permissions)
            added     files that are not in the latest commit: new files, also those
                      git does not know yet
            deleted   files that are in the latest commit, and are gone now
        A path is relative to the directory and written with "/". Each list is sorted,
        and empty when there is nothing to put in it. For example:
            {"modified": ["ioc-config.yaml"], "added": ["src/new.db"], "deleted": []}
        Only the names of files are listed, not what changed inside them (diff() tells
        that), and never directories.

        Which file goes where:
            - A file that was changed and then changed back is not listed. What was
              staged by hand makes no difference: the latest commit and the directory
              are what is compared. So a file staged as new and then deleted is not
              listed, and one taken out of the index but still in the directory is
              modified, not both deleted and added.
            - A rename shows up as a delete of the old name and an add of the new one.
            - With no commit yet, every file is added.
            - Files matched by .gitignore are not looked at.
            - A name that is not valid UTF-8 comes back as os.listdir() gives it (see
              _git())."""
        return self._get_status_with_head()[2]

    def _get_status_with_head(self):
        """Ask git for the latest commit and what differs from it, in one command.

        Returns (head, branch, changes):
            head     the id of the latest commit, None when there is none yet
            branch   the branch HEAD is on (the name of one that has no commit yet too),
                     "(detached)" when HEAD points to a commit directly
            changes  {"modified": [...], "added": [...], "deleted": [...]}: each a
                     sorted list of the paths of files, names only, not what changed
                     in them. It is what status() returns: see there for what each
                     list holds
        One git command gives both, so they are about the same commit, even when
        another process makes a commit meanwhile.

        What git prints is one entry for each thing it has to say, ended by a NUL:
            # branch.oid <id>       the latest commit, or (initial) when there is none
            # branch.head <name>    the branch HEAD is on, or (detached)
            ? <path>                a file git does not know yet: added
            1 <XY> ... <path>       a file that differs. X is the state in the index
                                    (what was staged), Y the state in the directory,
                                    each a letter, or "." for no change. An A in XY
                                    is added, a D deleted, any other letter modified.
                                    AD is nothing: added to the index, then deleted
            u ... <path>            a conflict: modified"""
        out = self._git(
            "status",
            "--porcelain=v2",
            "--branch",
            "-z",
            "--no-renames",
            "--untracked-files=all",
        ).stdout
        head = None
        branch = None
        changes = {"modified": [], "added": [], "deleted": []}
        for entry in out.split("\0"):
            if entry.startswith("# branch.oid "):
                oid = entry[len("# branch.oid ") :]
                head = None if oid == "(initial)" else oid
            elif entry.startswith("# branch.head "):
                branch = entry[len("# branch.head ") :]
            elif entry.startswith("? "):  # ? <path>: git does not know the file yet
                changes["added"].append(entry[2:])
            elif entry.startswith("1 "):  # 1 <XY> <sub> <mH> <mI> <mW> <hH> <hI> <path>
                fields = entry.split(" ", 8)
                code, path = fields[1], fields[8]
                if code == "AD":
                    pass  # staged as new, then deleted: not in the latest commit, nor here
                elif "A" in code:
                    changes["added"].append(path)
                elif "D" in code:
                    changes["deleted"].append(path)
                else:
                    changes["modified"].append(path)
            elif entry.startswith("u "):  # unmerged: ten fields, then <path>
                changes["modified"].append(entry.split(" ", 10)[10])
        # taken out of the index by hand, but still in the directory: git says that it is
        # deleted, and that a file of that name is new. It is in the latest commit and in
        # the directory, so it is neither.
        both = set(changes["added"]) & set(changes["deleted"])
        if both:
            changes["added"] = [p for p in changes["added"] if p not in both]
            changes["deleted"] = [p for p in changes["deleted"] if p not in both]
            changes["modified"].extend(both)
        return head, branch, {kind: sorted(paths) for kind, paths in changes.items()}

    def show_status(self):
        """Print status() to the terminal, one changed file to a line.

        A line is what happened to the file, then its path. A name that is not valid
        UTF-8 is shown as \\xNN. Prints "No changes." when nothing differs."""
        changes = self.status()
        if not any(changes.values()):
            print("No changes.")
            return
        for kind in ("modified", "added", "deleted"):
            for path in changes[kind]:
                shown = path.encode("utf-8", "surrogateescape").decode(
                    "utf-8", "backslashreplace"
                )
                print(f"{kind:<8}  {shown}")

    def is_clean(self):
        """Whether nothing differs from the latest commit (status() is empty)."""
        return not any(self.status().values())

    # ---- the history -----------------------------------------------------------------

    def history(self, limit=None):
        """List the commits made so far, newest first.

        Returns a list of dicts, empty when there is no commit yet:
            id       the full commit id
            time     when it was made: a datetime in local time, to the second
            message  the first line of its message

        Only the newest `limit` are given: that many for a whole number of 1 or more,
        DEFAULT_HISTORY_LIMIT for None. The list does not say whether older commits
        were left out.

        Raises ValueError for any other `limit`."""
        limit = self._limit_of(limit)
        if self.head() is None:  # git log fails when there is nothing to show
            return []
        out = self._git("log", "--format=%H %ct %s", f"--max-count={limit}").stdout
        logs = []
        # split on "\n" only: str.splitlines() would also cut a message at characters
        # like U+2028
        for line in out.split("\n"):
            if not line:
                continue
            commit_id, timestamp, message = line.split(" ", 2)
            logs.append(
                {
                    "id": commit_id,
                    "time": datetime.fromtimestamp(int(timestamp)),
                    # a message is made to be text that can be stored (see _git())
                    "message": message.encode("utf-8", "surrogateescape").decode(
                        "utf-8", "replace"
                    ),
                }
            )
        return logs

    def show_history(self, limit=None):
        """Print history() to the terminal, one commit to a line.

        A line is its time, the first 8 characters of its id (enough for restore()) and
        its message. Prints "No commits yet." when there is none, and a last line when
        commits older than the `limit` newest were left out. `limit` is as for
        history()."""
        limit = self._limit_of(limit)
        commits = self.history(
            limit + 1
        )  # one more than will be shown: are there older ones?
        if not commits:
            print("No commits yet.")
            return
        for entry in commits[:limit]:
            print(
                f"{entry['time']:%Y-%m-%d %H:%M:%S}  {entry['id'][:8]}  {entry['message']}"
            )
        if len(commits) > limit:
            print(f"... older commits not shown (the newest {limit} are listed)")

    @staticmethod
    def _limit_of(limit):
        """Turn the `limit` of history() into a number of commits.

        Returns DEFAULT_HISTORY_LIMIT for None, else `limit` itself. Raises ValueError
        unless `limit` is None or a whole number of 1 or more."""
        if limit is None:
            return DEFAULT_HISTORY_LIMIT
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError(
                f"limit is a whole number of 1 or more, or None, got {limit!r}"
            )
        return limit

    def changed_files(self, commit):
        """List what the commit `commit` changed, against the commit before it.

        Returns {"modified": [...], "added": [...], "deleted": [...]} as status() does,
        each list sorted. The first commit has nothing before it, so all its files are
        added.

        `commit` is a full or shortened id.

        Raises:
            ValueError               `commit` is not written like an id
            VersionedDirectoryError  there is no such commit"""
        full = self._resolve(commit)
        out = self._git(
            "diff-tree",
            "--root",
            "--no-commit-id",
            "--name-status",
            "-r",
            "--no-renames",
            "-z",
            full,
        ).stdout
        tokens = out.split("\0")  # a letter, then the path, each ended by a NUL
        changes = {"modified": [], "added": [], "deleted": []}
        for code, path in zip(tokens[0::2], tokens[1::2]):
            kind = "added" if code == "A" else "deleted" if code == "D" else "modified"
            changes[kind].append(path)
        return {kind: sorted(paths) for kind, paths in changes.items()}

    def diff(self, commit=None, ref_commit=None, max_bytes=1_000_000):
        """Show what changed, as the text of a unified diff, for a person to read.

        对比模式:
          - 都不传:         HEAD vs 工作区
          - 只传 commit:    commit vs 工作区
          - 都传:           ref_commit vs commit  (两个历史版本之间)

        A diff longer than `max_bytes` (None: no limit) is cut at the end of a line, and
        a last line says how much was left out. A byte that is not valid UTF-8 is
        replaced.

        Raises:
            ValueError               `max_bytes` is not None or a whole number of 1 or
                                     more, or `commit` / `ref_commit` is not written
                                     like an id
            VersionedDirectoryError  there is no such commit"""
        if max_bytes is not None and (
            isinstance(max_bytes, bool)
            or not isinstance(max_bytes, int)
            or max_bytes < 1
        ):
            raise ValueError(
                f"max_bytes is a whole number of 1 or more, or None, got {max_bytes!r}"
            )
        options = ["--no-renames", "--no-ext-diff", "--no-textconv", "--no-color"]
        if ref_commit is not None:
            full_ref = self._resolve(ref_commit)
            full_obj = self._resolve(commit) if commit else self.head()
            if full_obj is None:
                return ""
            out = self._git("diff", *options, full_ref, full_obj).stdout
        elif commit is None:
            if self.head() is None:
                return ""
            out = self._git("diff", *options, "HEAD").stdout
        else:
            full = self._resolve(commit)
            out = self._git("diff", *options, full).stdout
        text = out.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
        data = text.encode("utf-8")
        if max_bytes is None or len(data) <= max_bytes:
            return text
        cut = data[:max_bytes]
        newline = cut.rfind(b"\n")
        if newline != -1:
            cut = cut[: newline + 1]
        shown = cut.decode("utf-8", "ignore")  # ignore: a character cut in the middle
        if shown and not shown.endswith("\n"):
            shown += "\n"
        return (
            shown
            + f"... diff cut at {len(cut)} bytes of {len(data)}: raise max_bytes to see more\n"
        )

    def read_file(self, commit, path):
        """Read the file `path` as it was at the commit `commit`.

        Returns its content as bytes (a database file need not be text). `path` is
        relative to the directory. `commit` is a full or shortened id.

        Raises:
            ValueError               `path` is not a path in the directory (outside it,
                                     or in .git), or `commit` is not written like an id
            VersionedDirectoryError  there is no such commit, or the file was not there
                                     at that commit (a directory is not a file)"""
        full = self._resolve(commit)
        name = self._relative(path)
        result = self._git("cat-file", "blob", f"{full}:{name}", check=False)
        if result.returncode != 0:
            raise VersionedDirectoryError(
                f"{name} is not a file in commit {full[:8]} of {self.path}"
            )
        # the bytes git printed come back as they were (see _git())
        return result.stdout.encode("utf-8", "surrogateescape")

    def verify(self, timeout=60):
        """Look for damage in the repository itself, as git fsck does.

        What is checked is the stored commits and what they refer to, not the files of
        the directory.

        Returns what was found, as a list of lines: empty when the repository is sound.
        A .git that git cannot read is found damaged.

        Raises VersionedDirectoryError when the directory has no .git.

        Note: it reads everything, so with a long history it is slow. It gets `timeout`
        seconds (60) instead of self.timeout, and it is not for every check()."""
        if not self.is_initialized():
            raise VersionedDirectoryError(f"there is no repository in {self.path}")
        result = self._git(
            "fsck", "--no-dangling", "--no-progress", check=False, timeout=timeout
        )
        if result.returncode == 0:
            return []
        text = (result.stderr + "\n" + result.stdout).encode("utf-8", "surrogateescape")
        lines = [
            line for line in text.decode("utf-8", "replace").split("\n") if line.strip()
        ]
        return lines or [f"git fsck failed with exit code {result.returncode}"]

    # ---- changing it -----------------------------------------------------------------

    def commit(self, message):
        """Record the directory as it is now, and return the id of the commit.

        When nothing changed since the latest commit, no commit is made and the id of
        that commit is returned. The first commit is made even when the directory is
        empty.

        Raises ValueError when `message` is not text, or has nothing but white space in
        it. That is looked at first, before anything is done, whether something changed
        or not.

        Note: it takes the lock of the directory."""
        if not isinstance(message, str) or not message.strip():
            raise ValueError(
                f"a commit needs a message that is not empty, got {message!r}"
            )
        with self._writing():
            return self._commit(message)

    def _commit(self, message):
        """Do what commit() does, without the lock and without looking at `message`.

        For what holds the lock already, such as restore()."""
        self._git("add", "--all", timeout=self.write_timeout)
        head = self.head()
        if (
            head is not None
            and self._git("diff", "--cached", "--quiet", check=False).returncode == 0
        ):
            return head
        args = ["commit", "--quiet", "--no-verify", "-m", message]
        if head is None:
            args.append("--allow-empty")
        self._git(*args, timeout=self.write_timeout)
        return self.head()

    def restore(self, commit, force=False):
        """Make the directory what it was at `commit`, and record that as a new commit.

        Changed files are put back, deleted ones come back, files added since are
        removed (ignored ones stay). The history is kept: nothing is rewritten, a new
        commit is added.

        Returns the id of that new commit, or of the latest commit when nothing had to
        change.

        Changes that were not committed (see status()) would be lost with that. So when
        there are any, UncommittedChangesError is raised and nothing is touched.
        force=True throws them away. restore(head(), force=True) throws away the
        uncommitted changes and does nothing else.

        Raises:
            ValueError               `commit` is not written like an id
            VersionedDirectoryError  there is no such commit
            UncommittedChangesError  see above

        Note: it takes the lock. If it fails halfway (a timeout, ...) the directory is
        left half restored, and differs from the latest commit: do it again, with
        force=True."""
        full = self._resolve(commit)
        with self._writing():
            if not force:
                changes = self.status()
                if any(changes.values()):
                    raise UncommittedChangesError(
                        self._uncommitted_message(changes), changes
                    )
            self._git("read-tree", "--reset", "-u", full, timeout=self.write_timeout)
            self._git("clean", "--force", "-d", timeout=self.write_timeout)
            return self._commit(f"restore {full[:8]}")

    def list_files(self, commit, directory):
        """列出指定提交中目录下的文件，路径相对于仓库根目录。"""
        full = self._resolve(commit)
        prefix = self._relative(directory) + "/"
        out = self._git("ls-tree", "-r", "-z", "--name-only", full, "--", prefix).stdout
        return [path for path in out.split("\0") if path]

    def restore_file(self, commit, path, force=False):
        """Make the file `path` what it was at `commit`, and nothing else.

        The other files stay as they are, changed or not. The result is recorded as a
        new commit of that file alone.

        Returns the id of that commit, or of the latest commit when the file was like
        that already.

        Changes to the file that were not committed would be lost with that. So when it
        is modified, or is a new file, UncommittedChangesError is raised, with only this
        file in `changes`, and nothing is touched. force=True throws them away. A file
        that was deleted comes back without force: there is nothing in it to lose.

        Raises:
            ValueError               `path` or `commit` is not written as for
                                     read_file()
            VersionedDirectoryError  there is no such commit, or the file was not there
                                     at that commit, or is a directory (deleting is not
                                     what this is for)
            UncommittedChangesError  see above

        Note: it takes the lock."""
        return self.restore_files(commit, [path], force=force)

    def restore_files(self, commit, paths, force=False):
        """先检查所有目标文件，再一次检出并单独提交，保留其他文件的改动。"""
        full = self._resolve(commit)
        names = dict.fromkeys(self._relative(path) for path in paths)
        if not names:
            raise ValueError("no files to restore")
        # ls-tree -z 每条记录为 "mode type id\tpath\0"，文件名本身也可能含制表符。
        out = self._git("ls-tree", "-z", full, "--", *names).stdout
        blobs = set()
        for entry in out.split("\0"):
            metadata, sep, name = entry.partition("\t")
            if sep and metadata.split()[1] == "blob":
                blobs.add(name)
        for name in names:
            if name not in blobs:
                raise VersionedDirectoryError(
                    f"{name} is not a file in commit {full[:8]} of {self.path}"
                )
        with self._writing():
            if not force:
                status = self.status()
                changes = {
                    "modified": [p for p in status["modified"] if p in names],
                    "added": [p for p in status["added"] if p in names],
                    "deleted": [],
                }
                if changes["modified"] or changes["added"]:
                    raise UncommittedChangesError(
                        self._uncommitted_message(changes), changes
                    )
            # into the directory and into the index
            self._git("checkout", full, "--", *names, timeout=self.write_timeout)
            if (
                self._git(
                    "diff", "--cached", "--quiet", "--", *names, check=False
                ).returncode
                == 0
            ):
                return self.head()  # it was like that already
            self._git(
                "commit",
                "--quiet",
                "--no-verify",
                "-m",
                f"restore {', '.join(names)} from {full[:8]}",
                "--only",
                "--",
                *names,
                timeout=self.write_timeout,
            )
            return self.head()

    # ---- mending it ------------------------------------------------------------------

    def repair(self):
        """Get a repository that git cannot read to work again.

        Returns {"restarted": bool, "moved_to": path or None, "commit": id}.

        The gentle way is tried first. If the damage is in the pointers only, they are
        mended and the history is kept: HEAD is made to point to main again, and main to
        the newest commit that the log of HEAD (.git/logs/HEAD) names and that is still
        in the repository. Then restarted is False, moved_to is None, and commit is that
        commit. Commits newer than that, whose objects are lost, stay lost. Whether the
        rest of the history is sound is for verify() to say.

        If that does not make it work, the history starts again, and restarted is True:
            - the old .git is renamed to .git.broken-<date>-<time>, in the directory. It
              is not deleted, and git leaves such names alone (see init())
            - the directory gets a new repository, as init() makes it, and its files, as
              they are now, are recorded as its first commit
            - moved_to is where the old .git is now, commit is that first commit
        The old history is not part of the new one: it is not in history() and cannot
        be restored, only taken out of the renamed directory by hand. If making the new
        repository fails, what was done is undone and the old .git is back.

        Raises VersionedDirectoryError, and changes nothing, unless check() says
        UNREADABLE (git itself says it cannot read the repository). So: not when there
        is no repository (init() makes one), not when it works, and not when git could
        not tell (NO_DIRECTORY, NO_GIT, IO_ERROR, TIMEOUT), which is no proof of damage.

        Note: it takes no lock, and is for one person at a time."""
        report = self.check()
        state = report["state"]
        if state is DirectoryState.NO_REPOSITORY:
            raise VersionedDirectoryError(
                f"there is no repository in {self.path} to repair, init() makes one"
            )
        if state is DirectoryState.TIMEOUT:
            raise GitTimeoutError(report["error"])
        if state in _UNKNOWN_STATES:
            raise VersionedDirectoryError(
                f"git could not tell whether the repository in {self.path} is broken "
                f"({state}: {report['error']}), so nothing is changed"
            )
        if state is not DirectoryState.UNREADABLE:
            raise VersionedDirectoryError(
                f"the repository in {self.path} is not broken ({state}), there is nothing to repair"
            )
        mended = self._mend_pointers()
        if mended is not None:
            return {"restarted": False, "moved_to": None, "commit": mended}
        git_dir = os.path.join(self.path, ".git")
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        moved = f"{git_dir}.broken-{stamp}"
        number = 1
        while os.path.exists(moved):
            number += 1
            moved = f"{git_dir}.broken-{stamp}-{number}"
        os.rename(git_dir, moved)
        try:
            self.init()
            commit = self._commit(
                f"repair: the history starts again, the old one is in {os.path.basename(moved)}"
            )
        except BaseException as error:
            with preserve_error(error, f"清理未完成的 Git 仓库 {git_dir}"):
                if os.path.isdir(git_dir):
                    shutil.rmtree(git_dir)
            with preserve_error(error, f"从 {moved} 恢复原 Git 仓库"):
                os.rename(moved, git_dir)
            raise
        return {"restarted": True, "moved_to": moved, "commit": commit}

    def _mend_pointers(self):
        """The gentle way of repair(): point HEAD to main, and main to the newest commit
        that the log of HEAD names and that is still there.

        Returns that commit. When that does not make the repository work, HEAD is put
        back as it was and None is returned. When git cannot be asked in the course of
        it (check() says so), HEAD is put back too, and VersionedDirectoryError is
        raised."""
        head_file = os.path.join(self.path, ".git", "HEAD")
        try:
            with open(head_file, "rb") as f:
                before = f.read()
        except FileNotFoundError:
            before = None
        report = None
        try:
            with open(head_file, "wb") as f:
                f.write(b"ref: refs/heads/main\n")
            report = self.check()
            if report["state"] is DirectoryState.UNREADABLE:
                remembered = self._get_last_logged_commit()
                if remembered is not None:
                    self._git("update-ref", "refs/heads/main", remembered)
                    report = self.check()
            if report["state"] is DirectoryState.OK:
                return report["head"]
            if report["state"] is DirectoryState.TIMEOUT:
                raise GitTimeoutError(report["error"])
        except (OSError, GitTimeoutError) as error:
            with preserve_error(error, f"恢复 {head_file}"):
                self._put_back(head_file, before)
            raise
        except VersionedDirectoryError:
            # The damaged pointers could not be repaired. Try rebuilding the repository.
            pass
        self._put_back(head_file, before)
        if report is not None and report["state"] in _UNKNOWN_STATES:
            raise VersionedDirectoryError(
                f"git could not be asked, nothing is changed: {report['error']}"
            )
        return None

    @staticmethod
    def _put_back(path, content):
        """Restore the original HEAD, or remove it when originally missing."""
        if content is None:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
        else:
            with open(path, "wb") as f:
                f.write(content)

    # ---- what the rest stands on -----------------------------------------------------

    def _resolve(self, commit):
        """Turn a full or shortened commit id into the full id.

        `commit` is 4 to 64 lowercase hex digits. A branch name, an option, HEAD~1 and
        the like are not accepted: nothing but a commit id gets to git.

        Raises:
            ValueError               `commit` is not written like an id
            VersionedDirectoryError  there is no such commit"""
        if not isinstance(commit, str) or not _COMMIT_ID_PATTERN.fullmatch(commit):
            raise ValueError(f"not a commit id: {commit!r}")
        full = self._git(
            "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}", check=False
        )
        if full.returncode != 0:
            raise VersionedDirectoryError(f"no such commit in {self.path}: {commit}")
        return full.stdout.strip()

    @staticmethod
    def _relative(path):
        """Tidy up `path`, a file of the directory: ./a/../b becomes b.

        Raises ValueError unless it is text, relative to the directory, inside it and
        not in .git."""
        if not isinstance(path, str) or not path or "\0" in path:
            raise ValueError(f"not a path in the directory: {path!r}")
        name = os.path.normpath(path)
        if (
            os.path.isabs(name)
            or name in (".", "..", ".git")
            or name.startswith(("../", ".git/"))
        ):
            raise ValueError(f"not a path in the directory: {path!r}")
        return name

    def _uncommitted_message(self, changes):
        """Build the message of an UncommittedChangesError for `changes`.

        It names the first 5 files and says how many more there are, and what to do."""
        paths = [
            path for kind in ("modified", "added", "deleted") for path in changes[kind]
        ]
        # a name that is not valid UTF-8 is shown as \xNN: a message is text that can be stored
        shown = ", ".join(
            path.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")
            for path in paths[:5]
        )
        if len(paths) > 5:
            shown += f", and {len(paths) - 5} more"
        return (
            f"{self.path} has changes that are not committed ({shown}): "
            "commit them first, or use force=True to throw them away"
        )

    @contextmanager
    def _writing(self):
        """Hold the lock of the directory while a write is done.

        The lock is a flock on .git/iocdock.lock. It is let go when the file is closed,
        so also when the process dies. It waits for it for at most `write_timeout`
        seconds, as long as what holds it may take; then VersionedDirectoryError is
        raised.

        Note: it keeps commit(), restore() and restore_file() apart, not a git that
        somebody runs by hand. A directory without a repository has nothing to lock:
        git is left to say so."""
        if not self.is_initialized():
            yield
            return
        lock_path = os.path.join(self.path, ".git", "iocdock.lock")
        with open(lock_path, "a") as lock:
            deadline = time.monotonic() + self.write_timeout
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise VersionedDirectoryError(
                            f"{self.path} is in use by another commit or restore "
                            f"(waited {self.write_timeout}s)"
                        ) from None
                    time.sleep(0.02)
            yield

    def _check_directory(self):
        """Check that the directory is there, and is a directory.

        Raises FileNotFoundError when it is not there, NotADirectoryError when the
        path is there but is not a directory."""
        if os.path.isdir(self.path):
            return
        if os.path.lexists(self.path):
            raise NotADirectoryError(f"not a directory: {self.path}")
        raise FileNotFoundError(f"no such directory: {self.path}")

    def _git(self, *args, check=True, timeout=None):
        """Run git on the directory and return the finished process.

        `args` is what comes after `git`. The returned process has its stdout and stderr
        as text. With `check` a non-zero exit raises VersionedDirectoryError with what
        git printed; with check=False the caller looks at the return code. `timeout`
        replaces self.timeout for this command.

        Raises:
            FileNotFoundError        the directory is not there
            NotADirectoryError       the path is there, but is not a directory
            GitTimeoutError          the command took longer than it was given
            VersionedDirectoryError  git is not installed, or (with `check`) git failed

        Note: how git is kept apart from the machine is told in the class, and below."""
        limit = self.timeout if timeout is None else timeout
        git_dir = os.path.join(self.path, ".git")
        # --git-dir and --work-tree stop git from using a repository above this directory
        command = [
            "git",
            f"--git-dir={git_dir}",
            f"--work-tree={self.path}",
            # looking (status) must not take locks nobody asked for: it runs all the
            # time, and a person's add or commit may be in the middle of its own
            "--no-optional-locks",
            # a name handed to git is the name of a file, not a pattern: a file called
            # x[12].db is that one file, and not also x1.db and x2.db
            "--literal-pathspecs",
            "-c",
            "user.name=iocdock",
            "-c",
            "user.email=iocdock@localhost",
            "-c",
            "core.quotepath=off",
            # the user's global ignore and attributes files (~/.config/git/) are files of
            # their own that GIT_CONFIG_GLOBAL does not reach: what is tracked is to be
            # decided by the .gitignore of the directory alone
            "-c",
            f"core.excludesFile={os.devnull}",
            "-c",
            f"core.attributesFile={os.devnull}",
            # what the repository itself holds does not run either: a hook (.git/hooks)
            # or a program set in its own config (core.fsmonitor) would run with the
            # rights of this process, and a directory may have come from anywhere
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            "core.fsmonitor=false",
            "-c",
            f"safe.directory={self.path}",
            *args,
        ]
        # What git needs to run (PATH, TMPDIR, TZ, ...) is taken over from this process,
        # its GIT_* variables are not: GIT_AUTHOR_NAME, GIT_INDEX_FILE and the like
        # would change what git does here
        env = {
            **{
                name: value
                for name, value in os.environ.items()
                if not name.startswith("GIT_")
            },
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "LC_ALL": "C",
        }
        started = time.time()
        try:
            result = subprocess.run(
                command,
                cwd=self.path,
                env=env,
                capture_output=True,
                timeout=limit,
            )
        except (FileNotFoundError, NotADirectoryError) as e:
            # also what is raised when the directory to run in is not there, or is not one
            self._check_directory()
            raise VersionedDirectoryError(
                f"git is not installed or not in PATH ({e})"
            ) from e
        except subprocess.TimeoutExpired as e:
            if args[0] in _INDEX_WRITERS:
                self._remove_stale_index_lock(started)
            raise GitTimeoutError(
                f"git {args[0]} took longer than {limit}s in {self.path}"
            ) from e
        # A path git prints is the bytes of a name somebody gave a file, which need not
        # be UTF-8. They stay in stdout the way os.listdir() gives them (the bytes that
        # are not UTF-8 are lone surrogates, which the os functions turn back into those
        # bytes), so that the caller can tell. A message is made to be text that can
        # be stored.
        stdout = result.stdout.decode("utf-8", "surrogateescape")
        stderr = result.stderr.decode("utf-8", "replace")
        if check and result.returncode != 0:
            printed = stdout.encode("utf-8", "surrogateescape").decode(
                "utf-8", "replace"
            )
            raise VersionedDirectoryError(
                f"git {args[0]} failed in {self.path}: {stderr.strip() or printed.strip()}"
            )
        return subprocess.CompletedProcess(command, result.returncode, stdout, stderr)

    def _remove_stale_index_lock(self, started):
        """Remove the lock that a git killed for taking too long left behind.

        A killed git leaves .git/index.lock, and no git can write the index after that.
        A lock made since the command began (`started`, a second before for file
        systems that keep time coarsely) is the killed git's, and is removed. An older
        one is somebody else's, and is left alone. Only called for the commands that
        take that lock: one that ran that long was holding it."""
        lock = os.path.join(self.path, ".git", "index.lock")
        try:
            if os.stat(lock).st_mtime >= started - 1:
                os.remove(lock)
        except OSError:
            pass  # there is none, or it cannot be removed: nothing more to do
