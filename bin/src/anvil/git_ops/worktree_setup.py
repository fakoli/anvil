"""Bootstrap a freshly created worktree from the main checkout.

A new worktree holds tracked files only. ``worktree_setup`` (config.yaml)
copies untracked config, links dependency directories and runs setup commands
so the worktree is usable before work starts. Used by ``anvil claim`` after
the claim is durable, and by ``merge-check --run-checks`` for its throwaway
worktree.

Trust rules enforced here (the lexical half lives in ``anvil.config``):

* ``commands`` never come from a git-tracked project config (dropped at load).
* A ``copy``/``link`` source must resolve, symlinks included, to a path inside
  the main checkout, outside ``.git`` and the anvil state directory.
* A destination is created only where nothing exists, never below a symlinked
  parent, and only when git itself reports the path as ignored in the new
  worktree. That single rule keeps the task branch free of diffs and untracked
  files, so a plain ``git worktree remove`` still works afterwards.
* Nothing here raises: every refusal is a reported skip; a copy or link that
  breaks on an I/O error and every command failure (an interrupt or a SIGTERM
  included) is a reported failure.
* Command strings and captured output are redacted before they are reported.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any

from anvil.config import Config, worktree_setup_commands_hint
from anvil.git_ops.branch import _GIT_TIMEOUT_SECONDS
from anvil.git_ops.worktree import _git_common_dir, _run_git, canonical_git_root
from anvil.redaction import redact_secrets

__all__ = [
    "MISSING_SOURCE",
    "apply_worktree_setup",
    "setup_source_root",
    "worktree_setup_lines",
]

# ponytail: one fixed ceiling per setup command (10 minutes, the same budget
# merge-check gives a verification command). Add a `worktree_setup` timeout
# key if a real install needs longer.
SETUP_COMMAND_TIMEOUT_SECONDS = 600
# Tail of a failed command's combined output kept in the report, and the
# larger tail that is redacted before that cut is made.
_OUTPUT_EXCERPT_CHARS = 4000
_REDACTION_WINDOW_BYTES = 64 * 1024
_WINDOWS = os.name == "nt"
# The one copy/link skip that is expected (an optional file that is not there);
# callers warn about every other one.
MISSING_SOURCE = "source does not exist in the main checkout"


class _Terminated(KeyboardInterrupt):
    """SIGTERM during setup: handled like Ctrl-C, reported apart from it."""


def _on_sigterm(signum: int, frame: object) -> None:
    # A second SIGTERM must not interrupt the cleanup the first one started.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise _Terminated


def apply_worktree_setup(
    config: Config | None,
    *,
    main_root: Path,
    worktree: Path,
    state_dir: Path | None = None,
    skip_reason: str | None = None,
) -> dict[str, Any] | None:
    """Apply ``config.worktree_setup`` to *worktree*; never raises.

    Returns ``None`` when nothing is configured (callers then emit nothing at
    all), otherwise a plain record::

        {"copied": [path], "linked": [path], "ran": [command],
         "skipped": [{"step", "entry", "reason"}],
         "failed": [{"command", "status", "exit_code", "output"}]}

    ``copy`` and ``link`` run first, then ``commands`` in order from the
    worktree root, stopping at the first command that fails. ``skipped[].step``
    is ``copy``, ``link``, ``command`` or ``setup`` (the whole setup was not
    applied). ``failed[].status`` is ``exit N``, ``timeout``, ``could not
    start``, ``interrupted`` (Ctrl-C), ``terminated`` (SIGTERM), ``error``, or
    ``could not copy`` / ``could not link`` (an I/O error; ``command`` is then
    ``copy <path>`` or ``link <path>``). A copy or link problem does not stop
    the other entries or the commands.

    With *skip_reason* nothing is touched: the record (still ``None`` when
    nothing is configured) holds that one ``setup`` entry.
    """
    if config is None:
        return None
    setup = config.worktree_setup
    hint = worktree_setup_commands_hint(config)
    if not (setup.copy or setup.link or setup.commands or hint):
        return None
    result: dict[str, Any] = {
        "copied": [],
        "linked": [],
        "ran": [],
        "skipped": [],
        "failed": [],
    }
    if skip_reason is not None:
        result["skipped"].append(
            {"step": "setup", "entry": "worktree_setup", "reason": skip_reason}
        )
        return result
    if hint:
        result["skipped"].append(
            {"step": "command", "entry": "worktree_setup.commands", "reason": hint}
        )
    current = "(worktree setup)"  # what a failure outside a command is filed under
    remaining = list(setup.commands)
    not_run = "not run: an earlier setup command failed"
    # A harness that times a tool call out sends SIGTERM, not Ctrl-C: treat it
    # the same way while setup runs. POSIX main thread only (a handler cannot
    # be installed from another thread and is never called on Windows), and
    # only in place of the default action: an inherited "ignore" or a host's
    # own handler stays in charge.
    handles_sigterm = False
    try:
        if (
            not _WINDOWS
            and threading.current_thread() is threading.main_thread()
            and signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
        ):
            signal.signal(signal.SIGTERM, _on_sigterm)
            handles_sigterm = True
        entries = [("copy", rel) for rel in setup.copy]
        entries += [("link", rel) for rel in setup.link]
        main_ok = bool(entries) and _is_work_tree_root(main_root)
        for step, rel in entries:
            try:
                reason = (
                    _place(step, rel, main_root, worktree, state_dir)
                    if main_ok
                    else "the main checkout could not be verified as a Git work tree"
                )
            except (OSError, NotImplementedError) as exc:
                # Not a refusal: the worktree is missing something it was
                # meant to get (disk full, no symlink privilege on Windows).
                result["failed"].append(
                    {
                        "command": f"{step} {rel}",
                        "status": f"could not {step}",
                        "exit_code": None,
                        "output": str(exc),
                    }
                )
                continue
            if reason is None:
                result["copied" if step == "copy" else "linked"].append(rel)
            else:
                result["skipped"].append({"step": step, "entry": rel, "reason": reason})
        while remaining:
            command = remaining.pop(0)
            # A command line can carry a credential; report the redacted form.
            current = redact_secrets(command)
            failure = _run_command(command, worktree)
            if failure is not None:
                result["failed"].append({"command": current, **failure})
                break
            result["ran"].append(current)
    except KeyboardInterrupt as exc:
        # The lease is already held and _run_command has killed the command:
        # hand back what was done so the caller can still report the claim.
        status = "terminated" if isinstance(exc, _Terminated) else "interrupted"
        result["failed"].append(
            {"command": current, "status": status, "exit_code": None, "output": ""}
        )
        not_run = "not run: setup was interrupted"
    except Exception as exc:  # noqa: BLE001 — the lease is already held: report, never raise
        result["failed"].append(
            {
                "command": current,
                "status": "error",
                "exit_code": None,
                "output": f"{type(exc).__name__}: {exc}",
            }
        )
    finally:
        if handles_sigterm:
            signal.signal(signal.SIGTERM, signal.SIG_DFL)  # as it was
    result["skipped"].extend(
        {"step": "command", "entry": redact_secrets(later), "reason": not_run}
        for later in remaining
    )
    return result


def worktree_setup_lines(result: dict[str, Any] | None) -> list[str]:
    """Human-readable rendering of a setup record (``[]`` for ``None``)."""
    if result is None:
        return []
    lines = ["  Worktree setup:"]
    for key in ("copied", "linked", "ran"):
        lines += [f"    {key + ':':<9}{item}" for item in result[key]]
    lines += [
        f"    skipped: {item['step']} {item['entry']} — {item['reason']}"
        for item in result["skipped"]
    ]
    for item in result["failed"]:
        lines.append(f"    FAILED:  {item['command']} ({item['status']})")
        lines += [f"      | {line}" for line in item["output"].splitlines()]
    return lines


def setup_source_root(caller: Path) -> Path:
    """The checkout ``copy`` and ``link`` read from, for a command run in *caller*.

    The main checkout. Where the repository is known by its Git directory,
    which holds none of the files (``git init --separate-git-dir``), the
    caller's own checkout is the source, as it is for a claim.
    """
    canonical = canonical_git_root(caller)
    if canonical is not None and _is_work_tree_root(canonical):
        return canonical
    top = _run_git(["rev-parse", "--show-toplevel"], caller)
    if top is not None and top.returncode == 0 and top.stdout.strip():
        return Path(top.stdout.strip())
    return canonical or caller


def _is_work_tree_root(main_root: Path) -> bool:
    """True when *main_root* is the top level of a Git work tree (not a git dir)."""
    top = _run_git(["rev-parse", "--show-toplevel"], main_root)
    if top is None or top.returncode != 0:
        return False
    try:
        return os.path.samefile(top.stdout.strip(), main_root)
    except OSError:
        return False


def _within(path: Path, container: Path) -> bool:
    """True when resolved *path* is *container* or below it.

    Compared by file identity, so a case-insensitive filesystem or an
    alternate spelling of a directory name cannot alias past the check.
    """
    for candidate in (path, *path.parents):
        try:
            if os.path.samefile(candidate, container):
                return True
        except OSError:
            continue
    return False


def _ignored(rel: str, worktree: Path) -> bool:
    """True when a non-negated rule makes git ignore *rel* in *worktree*.

    The exit status alone is not trusted: git before 2.26 exits 0 for a path
    whose deciding rule is a negation (``!.env``), one that is explicitly NOT
    ignored. The verbose form names the deciding pattern, and ``-z`` (which
    needs ``--stdin``) makes it exact: source, line, pattern and path, each
    NUL-terminated. Tracked paths never match. The path is taken literally,
    and any error (a path beyond a symbolic link) counts as not ignored.
    """
    query = rel.encode()
    try:
        result = subprocess.run(  # noqa: S603 — fixed argv, no shell
            ["git", "check-ignore", "-v", "-z", "--stdin"],
            cwd=str(worktree),
            input=query + b"\0",
            capture_output=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    fields = result.stdout.split(b"\0")
    return (
        result.returncode == 0
        and len(fields) == 5
        and fields[3] == query
        and fields[2] != b""
        and not fields[2].startswith(b"!")
    )


def _place(
    step: str, rel: str, main_root: Path, worktree: Path, state_dir: Path | None
) -> str | None:
    """Copy or link one entry; return the reason it was refused, else ``None``.

    An ``OSError`` from the copy or the link itself is left to the caller.
    """
    parts = rel.split("/")
    source = main_root.joinpath(*parts)
    if not os.path.lexists(source):
        return MISSING_SOURCE
    try:
        # strict: a dangling or self-referencing link has no real path.
        real = Path(os.path.realpath(source, strict=True))
        info = os.lstat(real)
    except OSError:
        return "source is a broken or looping symbolic link"
    if not _within(real, main_root):
        return "source resolves outside the main checkout"
    # Neither inside the protected directories nor a directory holding one
    # (a link to the checkout root would expose both through the worktree).
    # The Git directory is asked for as well: it can sit in the checkout
    # under another name (``git init --separate-git-dir``).
    protected = [
        main_root / ".git",
        *(item for item in (_git_common_dir(main_root), state_dir) if item is not None),
    ]
    if any(_within(real, item) or _within(item, real) for item in protected):
        return (
            "source resolves to, or contains, Git metadata or the anvil state "
            "directory"
        )
    if step == "copy" and not stat.S_ISREG(info.st_mode):
        return "source is not a regular file (copy takes files only; use link)"

    dest = worktree.joinpath(*parts)
    # realpath of the (possibly missing) parent equals its lexical spelling
    # only when no component below the worktree root is a link or junction.
    lexical_parent = os.path.join(os.path.realpath(worktree), *parts[:-1])
    if os.path.normcase(os.path.realpath(dest.parent)) != os.path.normcase(
        lexical_parent
    ):
        return "destination parent is a symbolic link"
    if os.path.lexists(dest):
        return "destination already exists in the worktree"
    if not _ignored(rel, worktree):
        if _ignored(rel + "/", worktree):
            return (
                "destination is ignored only as a directory: a .gitignore "
                "pattern ending in '/' does not match a file or symbolic link, "
                "so it would show up as untracked; add the pattern without the "
                "trailing slash"
            )
        return (
            "destination is not git-ignored in the worktree (setup must not "
            "add untracked or modified files to the task branch)"
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    if step == "link":
        # Fails if anything already exists at dest; needs a privilege on Windows.
        os.symlink(real, dest, target_is_directory=stat.S_ISDIR(info.st_mode))
    else:
        _copy_file(real, dest)
    return None


def _copy_file(source: Path, dest: Path) -> None:
    """Copy one regular file with its mode; never follow or overwrite *dest*."""
    flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    # O_NONBLOCK: a FIFO swapped in after the checks cannot hang the claim.
    nonblock = getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(source, os.O_RDONLY | flags | nonblock), "rb") as reader:
        info = os.fstat(reader.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise OSError("source is not a regular file")
        mode = stat.S_IMODE(info.st_mode)
        # O_EXCL: created here or not at all, even if a link appears at dest.
        # 0o600 until the bytes are in, then the source mode exactly.
        target = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | flags, 0o600)
        try:
            with os.fdopen(target, "wb") as writer:
                shutil.copyfileobj(reader, writer)
                writer.flush()
                # On the descriptor where the platform allows it: whatever is
                # at the path by now, only the file created above is changed.
                if hasattr(os, "fchmod"):
                    os.fchmod(writer.fileno(), mode)
                else:
                    os.chmod(dest, mode)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(dest)  # no half-written secret file left behind
            raise


def _run_command(command: str, worktree: Path) -> dict[str, Any] | None:
    """Run one setup command from the worktree root; ``None`` on exit 0.

    Same shell semantics as merge-check's verification commands
    (``shell=True``). stdin is the null device and, on POSIX, the command gets
    its own session: no terminal to prompt on, and a timeout or an interrupt
    kills the whole process group instead of only the shell. A process that
    leaves that group (``setsid``) is not reached. A failure is returned
    as ``{"status", "exit_code", "output"}``.
    """
    with tempfile.TemporaryFile() as spool:
        process: subprocess.Popen[bytes] | None = None
        exit_code: int | None = None
        try:
            # The command can be running before Popen has handed its process
            # back: an interrupt raised in there would lose the only reference
            # to it. It is raised on leaving the block instead.
            with _signals_held():
                process = subprocess.Popen(  # noqa: S602 — operator-only commands
                    command,
                    shell=True,
                    cwd=str(worktree),
                    env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
                    stdin=subprocess.DEVNULL,
                    stdout=spool,
                    stderr=subprocess.STDOUT,
                    start_new_session=not _WINDOWS,
                )
            exit_code = process.wait(timeout=SETUP_COMMAND_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            pass
        except (OSError, ValueError) as exc:
            if process is None:
                return {"status": "could not start", "exit_code": None, "output": str(exc)}
            raise
        finally:
            # timeout, or an interrupt on its way up; a second interrupt
            # waits until the kill is done.
            if process is not None and process.poll() is None:
                with _signals_held():
                    _kill(process)
        if exit_code == 0:
            return None
        return {
            "status": "timeout" if exit_code is None else f"exit {exit_code}",
            "exit_code": exit_code,
            "output": _output_excerpt(spool),
        }


def _restore_signals(items: list[tuple[int, Any]]) -> None:
    """Restore saved signal handlers one by one even if an exception arrives mid-way."""
    if not items:
        return
    signum, handler = items[0]
    try:
        signal.signal(signum, handler)
    finally:
        _restore_signals(items[1:])


@contextlib.contextmanager
def _signals_held() -> Iterator[None]:
    """Hold SIGINT and SIGTERM back until the block is left, then raise them.

    Main thread only: Python runs signal handlers nowhere else, and only
    there can one be installed.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    seen: list[int] = []
    previous: dict[int, Any] = {}
    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            handler = signal.getsignal(signum)
            # None: installed by something other than Python. An ignored
            # signal raises nothing, and a handler in its place would turn
            # "ignore" into the default action for a command started now.
            if handler is None or handler == signal.SIG_IGN:
                continue
            signal.signal(signum, lambda number, _frame: seen.append(number))
            previous[signum] = handler
        yield
    finally:
        _restore_signals(list(reversed(list(previous.items()))))
        for signum in seen:
            signal.raise_signal(signum)


def _kill(process: subprocess.Popen[bytes]) -> None:
    """Kill *process* with its process group (Windows: its tree), then reap it."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        if _WINDOWS:
            # /T: the whole tree, or the shell's children would outlive it.
            subprocess.run(  # noqa: S603 — fixed argv, no shell
                ["taskkill", "/T", "/F", "/PID", str(process.pid)],
                capture_output=True,
                timeout=30,
                check=False,
            )
        else:
            os.killpg(process.pid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        process.kill()  # the shell itself, if the group or tree kill did not land
    process.wait()


def _output_excerpt(spool: IO[bytes]) -> str:
    """Bounded, redacted tail of a command's output, safe to print."""
    size = spool.seek(0, os.SEEK_END)
    spool.seek(max(0, size - _REDACTION_WINDOW_BYTES))
    # Collapse Windows CRLF line endings before control-char filtering so
    # cmd.exe / Windows stdout lines don't end with '?' or inflate excerpt cuts;
    # lone '\r' overwrites remain masked to '?'.
    text = spool.read().decode("utf-8", errors="replace").replace("\r\n", "\n")
    if size > _REDACTION_WINDOW_BYTES:
        text = text.partition("\n")[2] or text  # the window starts mid-line
    # Install scripts are third-party text: keep it from driving the terminal.
    text = "".join(ch if ch.isprintable() or ch in "\n\t" else "?" for ch in text)
    # Redact before the final cut: a secret that straddles the cut would lose
    # the key that marks it as one and survive as plain text.
    text = redact_secrets(text).strip()
    truncated = size > _REDACTION_WINDOW_BYTES or len(text) > _OUTPUT_EXCERPT_CHARS
    if len(text) > _OUTPUT_EXCERPT_CHARS:
        text = text[-_OUTPUT_EXCERPT_CHARS:]
        text = text.partition("\n")[2] or text  # drop the partial first line
    return ("[output truncated]\n" if truncated else "") + text
