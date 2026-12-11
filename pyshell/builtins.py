"""Shell built-in commands and Python-builtin helpers.

Provides run_* implementations for mkdir, cat, echo, ls/dir (Windows),
make_builtins() for the Python namespace, and run_builtin_command() for
shell-invoked builtins. BUILTIN_HELP and EXTENDED_HELP drive the help command.
"""

import errno
import os
import subprocess
import sys
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable

from pyshell.subprocess_env import subprocess_env

if TYPE_CHECKING:
    from pyshell.shell import Shell

def update_pwd_env() -> None:
    """Sync $PWD with the real working directory (bash updates PWD on cd).

    Called after every chdir (cd, pushd, popd) and once at shell startup, so
    ``cd d1; echo $PWD`` shows the new directory instead of a stale one. The
    value is the physical path from getcwd() (symlinks resolved), matching
    how the prompt renders {cwd}.
    """
    try:
        os.environ["PWD"] = os.getcwd()
    except OSError:  # pragma: no cover - cwd vanished mid-command
        pass


# One-line description for every builtin (shell command or Python callable)
BUILTIN_HELP: dict[str, str] = {
    "alias": "List or define command aliases. alias, alias name=value, alias name",
    "bg": "Resume a stopped job in the background. bg [%jobid]",
    "cd": "Change current directory. No args = home; '-' = previous (OLDPWD).",
    "dirs": "Print the directory stack (cwd and pushd stack).",
    "env": "Print environment variables.",
    "exit": "Exit the shell with an optional code.",
    "export": "Export variables to child processes. export NAME=value, export NAME, export -n NAME, export (list). Python: os.environ[NAME] = value",
    "fg": "Bring a background job to the foreground.",
    "help": "List builtins or show help for a builtin. help [topic]",
    "history": "Show command history.",
    "jobs": "List background/stopped jobs (id, pid, status, cmd).",
    "popd": "Pop directory from stack and cd to it.",
    "prompt": "Set the REPL prompt. Use {cwd}, {base}, {user}, {hostname}, {time}, {exit}, {jobs}. prompt() = default.",
    "pushd": "Push cwd onto stack and cd to dir; no arg = swap cwd with top.",
    "pwd": "Print working directory.",
    "run": "Run an external command from Python. run(cmd, *args) -> exit code.",
    "run_capture": "Run command and return (stdout, stderr, returncode).",
    "source": "Run a script in the current shell. source file or . file",
    "type": "Show whether a name is an alias, builtin, or path. type name [...]",
    "unalias": "Remove an alias. unalias name",
    "which": "Print path or builtin/alias for a command. which name [...]",
}
# Windows-only: ls, dir, cat, echo (Unix uses external)
if os.name == "nt":
    BUILTIN_HELP["dir"] = "List directory contents. dir [path...] [-l] [-a] (Windows builtin)."
    BUILTIN_HELP["ls"] = "List directory contents. ls [path...] [-l] [-a] (Windows builtin)."
    BUILTIN_HELP["cat"] = "Print file contents. cat [file...] (Windows builtin)."
    BUILTIN_HELP["echo"] = "Print arguments. echo [-n] [arg...] (Windows builtin)."

BUILTIN_HELP["true"] = "Do nothing; exit with code 0."
BUILTIN_HELP["false"] = "Do nothing; exit with code 1."
BUILTIN_HELP["mkdir"] = (
    "Create directory. mkdir [-p] [-v] [-m MODE] [--] path... "
    "(-p: parents, -v: verbose, -m: octal mode)."
)
BUILTIN_HELP["kill"] = "Send signal to process or job. kill [-signal] pid | %jobid [...]. Default: SIGTERM."

# Extended help for documentation topics (help('prompt'), help('quoting'), help('multiline'), help('windows'))
EXTENDED_HELP: dict[str, str] = {
    "prompt": """Prompt placeholders (use in prompt("...") or the prompt command):

  {cwd}      Full path of current directory (resolved; symlinks show target name)
  {base}     Last component of current directory (e.g. project name; resolved if symlink)
  {user}     Username (USER or USERNAME env)
  {hostname} Machine hostname
  {time}     Current time (HH:MM:SS)
  {exit}     Last command exit code
  {jobs}     Number of background jobs

Examples:
  prompt("{base} $ ")
  prompt("[{user}@{hostname} {base}] $ ")
  prompt("[{time}] {cwd} >>> ")
  prompt()   restores the default ([{base}] >>> )""",
    "quoting": """Quoting and expansion in command lines:

  • Single quotes ('...') make everything inside literal: no $VAR, ~, or
    glob expansion (e.g. awk '{print $1}').
  • Double quotes ("...") allow $VAR / ${VAR} expansion but not globs or ~.
  • Backslash (\\) escapes the next character outside single quotes
    (including newline for line continuation); \\$ and \\~ stay literal.
  • After splitting, $VAR, ${VAR}, and $? (the last exit code) are
    expanded per the rules above; ~ and ~user expand to home directories
    in unquoted words.
  • Redirect paths and here-strings (<<<) also get expansion (quote-aware).
  • A # that starts a word begins a comment; the rest of the line is ignored.""",
    "multiline": """Multiline input at the REPL:

  pyshell reads one logical line per command. Press Enter to submit each
  physical line; the REPL keeps prompting until the line is complete.

  Pure Python (for/def/if/while/with/try ending in :):
    Automatic ... prompt for the body — usually no backslash needed.
    The block ends at a blank line or at your first line typed back at
    the header's indentation (e.g. your next command).

  Unclosed quotes or brackets:
    Automatic ... until delimiters balance.

  Explicit split:
    End a line with \\ to continue on the next line (... prompt).

  Shell command | multiline Python:
    Because the line is a pipeline, use \\ at the end of EVERY line until
    the full pipeline is typed (including right after |). Prior stage stdout
    is available on sys.stdin in Python stages.

  Example:
    cat README.md | \\
    x = 0 \\
    for f in sys.stdin: \\
        x = x + len(f.split(' ')) \\
    print(x)

  Up-arrow history with embedded newlines is submitted as one block.""",
    "windows": """Windows vs Unix:

  • Line editing: **prompt_toolkit** provides readline-style editing (Emacs keys,
    history, tab completion) on all platforms including macOS and Windows.
  • History: Command history is saved to ~/.pyshell_history on exit and loaded
    at startup (same path on Windows: your user profile directory).
  • Commands: On Windows, ls, dir, cat, and echo are built in when not on PATH.
    On Unix they are run from PATH. mkdir -p is built in on all platforms.""",
    "shell": """Script API: the `shell` object (use from Python or scripts):

  Running commands:
    shell.run(cmd)              Run one shell command line; returns exit code.
    shell.run(cmd, background=True)  Run in background (adds to job list).
    shell.capture(cmd)           Run and capture stdout; returns (output_str, exit_code).

  Directories:
    shell.cd(path), shell.pwd(), shell.pushd(path), shell.popd(), shell.dirs()

  Jobs and job control:
    shell.jobs()                List of dicts: id, cmd, status ('running'|'stopped'|'done'), pid.
    shell.fg()                  Bring most recent job to foreground; blocks until it finishes.
    shell.fg('%1')              Bring job 1 to foreground.
    shell.bg()                  Resume most recent stopped job in background.
    shell.bg('%1')              Resume job 1 in background.
    shell.kill('%1')            Send SIGTERM to job 1.
    shell.kill('-9', '%1')      Send SIGKILL to job 1.
    shell.kill('12345')         Send SIGTERM to process 12345.

  Other:
    shell.exit_code()           Last command/pipeline exit code.
    shell.prompt()              Current prompt string.
    shell.prompt(template)      Set prompt; placeholders: {cwd}, {base}, {user}, {exit}, {jobs}, etc.

  Example (script):
    shell.run('sleep 10', background=True)
    print(shell.jobs())
    shell.fg()""",
}


def _parse_mkdir_mode(spec: str) -> int | None:
    """An octal mode for ``mkdir -m`` (e.g. 755, 0700); None if not octal."""
    try:
        mode = int(spec, 8)
    except ValueError:
        return None
    return mode if 0 <= mode <= 0o7777 else None


def _mkdir_announce(path: str) -> None:
    """``mkdir -v`` output in the platform mkdir's own format."""
    if sys.platform.startswith("linux") or os.name == "nt":
        print(f"mkdir: created directory '{path}'")  # GNU coreutils
    else:
        print(path)  # BSD / macOS


def run_mkdir(argv: list[str]) -> bool:
    """Create directories (built in on every platform).

    Options (the common GNU/BSD subset): -p/--parents creates missing
    parents and accepts an existing directory; -v/--verbose prints each
    directory created; -m MODE/--mode=MODE gives the new directory an octal
    MODE exactly (not masked by the umask; with -p only the last component
    gets it, like mkdir); ``--`` ends the options. Short flags combine
    (-pv, -pm 755, -m755).

    Args:
        argv: [ "mkdir", options..., path, ... ].

    Returns:
        True if all directories were created or already existed (-p); False
        on error (unknown option, bad mode, missing operand, or a directory
        that could not be created — all reported on stderr).
    """
    args = argv[1:]
    parents = False
    verbose = False
    mode: int | None = None
    paths: list[str] = []

    def set_mode(spec: str | None) -> bool:
        nonlocal mode
        if spec is None:
            print("mkdir: option requires an argument -- m", file=sys.stderr)
            return False
        parsed = _parse_mkdir_mode(spec)
        if parsed is None:
            print(f"mkdir: invalid mode: {spec}", file=sys.stderr)
            return False
        mode = parsed
        return True

    i = 0
    options_done = False
    while i < len(args):
        a = args[i]
        i += 1
        if options_done or not a.startswith("-") or a == "-":
            paths.append(a)
        elif a == "--":
            options_done = True
        elif a == "--parents":
            parents = True
        elif a == "--verbose":
            verbose = True
        elif a.startswith("--mode="):
            if not set_mode(a[len("--mode="):]):
                return False
        elif a == "--mode":
            spec = args[i] if i < len(args) else None
            i += 1
            if not set_mode(spec):
                return False
        elif a.startswith("--"):
            print(f"mkdir: unrecognized option: {a}", file=sys.stderr)
            return False
        else:
            for j, c in enumerate(a[1:], start=1):
                if c == "p":
                    parents = True
                elif c == "v":
                    verbose = True
                elif c == "m":
                    # The mode is the rest of the cluster or the next word.
                    spec = a[j + 1:]
                    if not spec:
                        spec = args[i] if i < len(args) else None
                        i += 1
                    if not set_mode(spec):
                        return False
                    break
                else:
                    print(f"mkdir: unrecognized option: {a}", file=sys.stderr)
                    return False
    if not paths:
        print("mkdir: missing operand", file=sys.stderr)
        return False
    ok = True
    for path in paths:
        path = os.path.expanduser(path)
        try:
            if parents:
                created = _mkdir_parents(path)
            else:
                os.mkdir(path)
                created = [path]
            if mode is not None and created and created[-1] == path:
                os.chmod(path, mode)
        except OSError as e:
            # bash-style: plain strerror, not the raw errno repr
            # (bash: mkdir: cannot create directory 'md': File exists).
            print(
                f"mkdir: cannot create directory '{path}': {e.strerror or e}",
                file=sys.stderr,
            )
            ok = False
            continue
        if verbose:
            for p in created:
                _mkdir_announce(p)
    return ok


def _mkdir_parents(path: str) -> list[str]:
    """``mkdir -p``: create path and its missing parents; return the
    directories created, outermost first (empty when path already is a
    directory). An existing non-directory raises FileExistsError."""
    norm = path.rstrip("/" + (os.path.altsep or "")) or path
    if os.path.isdir(norm):
        return []
    missing: list[str] = []
    cur = norm
    while cur and not os.path.exists(cur):
        missing.append(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    if not missing:
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), path)
    created: list[str] = []
    for d in reversed(missing):
        try:
            os.mkdir(d)
        except FileExistsError:
            if not os.path.isdir(d):
                raise
            continue  # created concurrently
        created.append(d)
    if created and created[-1] == norm:
        created[-1] = path  # report the operand as typed
    return created


def run_cat(argv: list[str]) -> tuple[str, int]:
    """Print file contents (Windows builtin when cat not on PATH).

    Args:
        argv: [ "cat", path, ... ]. path "-" means stdin.

    Returns:
        (Concatenated file contents, exit code). Exit code is 1 when any
        file could not be read (bash: cat exits 1 on a read error); error
        messages go to stderr, contents to the returned string.
    """
    lines: list[str] = []
    failed = False
    for path in argv[1:] or ["-"]:
        if path == "-":
            lines.append(sys.stdin.read())
            continue
        path = os.path.expanduser(path)
        try:
            with open(path, encoding="utf-8") as f:
                lines.append(f.read())
        except OSError as e:
            # Plain strerror, not the errno repr (bash: "cat: x: No such file...").
            detail = e.strerror if e.strerror else str(e)
            print(f"cat: {path}: {detail}", file=sys.stderr)
            failed = True
        except Exception as e:
            print(f"cat: {path}: {e}", file=sys.stderr)
            failed = True
    return "".join(lines), 1 if failed else 0


def run_echo(argv: list[str]) -> str:
    """Print arguments (Windows builtin). -n suppresses trailing newline.

    Args:
        argv: [ "echo", "-n"?, arg, ... ].

    Returns:
        Arguments joined by space, with or without trailing newline.
    """
    args = argv[1:]
    no_newline = False
    if args and args[0] == "-n":
        no_newline = True
        args = args[1:]
    s = " ".join(args)
    return s + ("" if no_newline else "\n")


def _ls_fallback_via_cmd(
    list_path: str,
    show_all: bool,
    long_fmt: bool,
    one_per_line: bool,
    path: str,
    paths: list[str],
    lines: list[str],
) -> bool:
    """On Windows, when Python cannot list the directory (e.g. symlink/junction like
    Application Data, or restricted/hidden entries), run cmd /c dir. Returns True on success.
    """
    try:
        # /a = show all (including hidden/system); default dir hides hidden.
        r = subprocess.run(
            ["cmd", "/c", "dir", "/b", "/a", list_path] if show_all else ["cmd", "/c", "dir", "/b", list_path],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if r.returncode != 0:
        return False
    names = [n.strip() for n in r.stdout.splitlines() if n.strip() and n.strip() not in (".", "..")]
    if not show_all:
        names = [n for n in names if not n.startswith(".")]
    if path != "." and (len(paths) > 1 or long_fmt):
        lines.append(f"{path}:")
    if one_per_line or long_fmt:
        for n in names:
            lines.append(n)
    else:
        col_width = max(len(n) for n in names) + 2 if names else 0
        try:
            term_width = os.get_terminal_size().columns
        except OSError:
            term_width = 80
        ncols = max(1, term_width // col_width) if col_width else 1
        row = []
        for i, n in enumerate(names):
            row.append(n.ljust(col_width))
            if (i + 1) % ncols == 0 or i == len(names) - 1:
                lines.append("".join(row).rstrip())
                row = []
    if path != "." and len(paths) > 1 and names:
        lines.append("")
    return True


_LS_USAGE = (
    "Usage: ls [path...] [-l] [-a] [-1] [--all]\n"
    "  -l long format, -a include dotfiles, -1 one entry per line."
)


def run_ls_dir(argv: list[str]) -> tuple[str, int]:
    """List directory contents like Unix ls (Windows builtin).

    Args:
        argv: [ "ls"|"dir", path?, -l?, -a|--all?, -1? ]. -l long, -a dotfiles, -1 one per line.

    Returns:
        (Formatted listing string, exit code). Error messages (missing files,
        permission denied, unrecognized options) go to stderr, not the
        listing; the exit code is 1 when any error was reported (bash: ls
        exits nonzero on any operand it could not list, and an unknown
        option produces usage and no listing at all).
    """
    paths: list[str] = []
    long_fmt = False
    show_all = False
    one_per_line = False
    args = argv[1:] if len(argv) > 1 else []
    i = 0
    while i < len(args):
        a = args[i]
        if a.startswith("--"):
            # Long options are matched as whole words: the "l" in "--all"
            # or "--help" must not enable long format via the char loop.
            if a == "--all":
                show_all = True
            elif a == "--help":
                return _LS_USAGE, 0
            else:
                # bash: an unrecognized option prints the error plus usage
                # to stderr and lists nothing.
                print(f"ls: unrecognized option '{a}'", file=sys.stderr)
                print(_LS_USAGE, file=sys.stderr)
                return "", 1
            i += 1
            continue
        if a.startswith("-") and a != "-":
            for c in a[1:]:
                if c == "l":
                    long_fmt = True
                elif c == "a":
                    show_all = True
                elif c == "1":
                    one_per_line = True
            i += 1
            continue
        paths.append(a)
        i += 1
    if not paths:
        paths = ["."]
    # When path args were split by the shell (e.g. "ls My Folder" unquoted), join them
    # so a single directory with spaces is listed (same idea as cd/pushd).
    if len(paths) > 1:
        joined = " ".join(paths)
        if os.path.exists(joined):
            paths = [joined]
    lines: list[str] = []
    failed = False
    for path in paths:
        path = os.path.expanduser(path)
        if not os.path.exists(path):
            # bash: the error goes to stderr; remaining operands still list.
            print(f"ls: {path}: No such file or directory", file=sys.stderr)
            failed = True
            continue
        if os.path.isfile(path):
            if long_fmt:
                st = os.stat(path)
                mtime = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
                size = st.st_size
                lines.append(f"{size:>12}  {mtime}  {path}")
            else:
                lines.append(path)
            continue
        # Directory: use absolute path for syscalls so Windows can list directories
        # whose path contains spaces or is a special folder (e.g. Application Data).
        list_path = os.path.abspath(path)
        entries: list[os.DirEntry | tuple[str, bool]] = []  # DirEntry or (name, is_dir)
        try:
            with os.scandir(list_path) as it:
                for e in it:
                    if not show_all and e.name.startswith("."):
                        continue
                    entries.append(e)
        except PermissionError:
            try:
                names = os.listdir(list_path)
            except OSError:
                # Python APIs denied: symlink/junction (e.g. Application Data → Roaming) or
                # restricted/hidden entries on Windows. Try system dir as fallback.
                if os.name == "nt" and _ls_fallback_via_cmd(list_path, show_all, long_fmt, one_per_line, path, paths, lines):
                    continue
                print(f"ls: {path}: Permission denied", file=sys.stderr)
                failed = True
                continue
            # Build minimal entries: (name, is_dir) for sorting/display
            for n in names:
                if not show_all and n.startswith("."):
                    continue
                try:
                    full = os.path.join(list_path, n)
                    entries.append((n, os.path.isdir(full)))
                except OSError:
                    entries.append((n, False))
        except OSError as err:
            detail = err.strerror if err.strerror else str(err)
            print(f"ls: {path}: {detail}", file=sys.stderr)
            failed = True
            continue
        # Sort: bash lists entries interleaved, all by name (no grouping).
        def sort_key(ent: os.DirEntry | tuple[str, bool]) -> str:
            return (ent[0] if isinstance(ent, tuple) else ent.name).lower()
        entries.sort(key=sort_key)
        if path != "." and len(paths) > 1:
            lines.append(f"{path}:")
        def ent_name(ent: os.DirEntry | tuple[str, bool]) -> str:
            return ent[0] if isinstance(ent, tuple) else ent.name
        def ent_isdir(ent: os.DirEntry | tuple[str, bool]) -> bool:
            return ent[1] if isinstance(ent, tuple) else ent.is_dir()
        if long_fmt or one_per_line:
            for e in entries:
                st = None
                if not isinstance(e, tuple):
                    try:
                        st = e.stat()
                    except OSError:
                        pass
                elif long_fmt:
                    try:
                        st = os.stat(os.path.join(list_path, ent_name(e)))
                    except OSError:
                        pass
                if long_fmt and st is not None:
                    mtime = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
                    size = 0 if ent_isdir(e) else st.st_size
                    kind = "d" if ent_isdir(e) else "-"
                    lines.append(f"{kind} {size:>12}  {mtime}  {ent_name(e)}")
                else:
                    lines.append(ent_name(e))
        else:
            # Columnar: fit names in ~80 cols (or 4 columns min)
            names = [ent_name(e) for e in entries]
            col_width = max(len(n) for n in names) + 2 if names else 0
            try:
                term_width = os.get_terminal_size().columns
            except OSError:
                term_width = 80
            ncols = max(1, term_width // col_width) if col_width else 1
            row = []
            for i, n in enumerate(names):
                row.append(n.ljust(col_width))
                if (i + 1) % ncols == 0 or i == len(names) - 1:
                    lines.append("".join(row).rstrip())
                    row = []
        if path != "." and len(paths) > 1 and entries:
            lines.append("")
    return "\n".join(lines), 1 if failed else 0


def make_builtins(
    exit_callback: Callable[[int], None],
    get_history: Callable[[], list[str]] | None = None,
    aliases: dict[str, str] | None = None,
    set_prompt: Callable[[str | None], None] | None = None,
    set_exit_code: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    """Build the namespace of shell builtins (for Python execution and commands).

    Args:
        exit_callback: Invoked by exit().
        get_history: Returns history lines for the history() builtin.
        aliases: Alias dict shared with the executor.
        set_prompt: Sets the REPL prompt.
        set_exit_code: Records the exit code of run()/run_capture() so that
            last_exit_code stays in sync (None to skip).
    """
    _aliases = aliases if aliases is not None else {}

    def cd(path: str = "") -> None:
        """Change current directory. No args = go to home. '-' = previous (OLDPWD)."""
        prev = os.getcwd()
        if path == "-":
            old = os.environ.get("OLDPWD")
            if not old:
                print("pyshell: cd: OLDPWD not set", file=sys.stderr)
                if set_exit_code:
                    set_exit_code(2)
                return
            os.chdir(old)
            os.environ["OLDPWD"] = prev
            update_pwd_env()
            return
        if path:
            os.chdir(os.path.expanduser(path))
        else:
            os.chdir(os.path.expanduser("~"))
        os.environ["OLDPWD"] = prev
        update_pwd_env()

    def pwd() -> str:
        """Return current working directory."""
        return os.getcwd()

    def exit(code: int = 0) -> None:
        """Exit the shell with the given code."""
        exit_callback(code)

    def env() -> dict[str, str]:
        """Return current environment as a dict (copy)."""
        return dict(os.environ)

    def run(*args: str) -> int:
        """Run an external command. Returns exit code. E.g. run('ls', '-la')."""
        if not args:
            print("run(cmd, *args): at least one argument required", file=sys.stderr)
            if set_exit_code:
                set_exit_code(1)
            return 1
        try:
            result = subprocess.run(list(args), env=subprocess_env())
        except FileNotFoundError:
            print(f"pyshell: run: command not found: {args[0]}", file=sys.stderr)
            if set_exit_code:
                set_exit_code(127)
            return 127
        except PermissionError:
            print(f"pyshell: run: permission denied: {args[0]}", file=sys.stderr)
            if set_exit_code:
                set_exit_code(126)
            return 126
        code = 0 if result.returncode is None else result.returncode
        if code < 0:
            # Killed by signal: report bash-style (128 + signum), not negative.
            code = 128 - code
        if set_exit_code:
            set_exit_code(code)
        return code

    def run_capture(*args: str) -> tuple[str, str, int]:
        """Run command and return (stdout, stderr, returncode)."""
        if not args:
            if set_exit_code:
                set_exit_code(1)
            return ("", "run_capture(cmd, *args): at least one argument required", 1)
        try:
            r = subprocess.run(
                list(args),
                capture_output=True,
                text=True,
                errors="replace",  # undecodable bytes must not crash the shell
                env=subprocess_env(),
            )
        except FileNotFoundError:
            msg = f"pyshell: run_capture: command not found: {args[0]}"
            print(msg, file=sys.stderr)
            if set_exit_code:
                set_exit_code(127)
            return ("", msg, 127)
        except PermissionError:
            msg = f"pyshell: run_capture: permission denied: {args[0]}"
            print(msg, file=sys.stderr)
            if set_exit_code:
                set_exit_code(126)
            return ("", msg, 126)
        code = 0 if r.returncode is None else r.returncode
        if code < 0:
            # Killed by signal: report bash-style (128 + signum), not negative.
            code = 128 - code
        if set_exit_code:
            set_exit_code(code)
        return (r.stdout or "", r.stderr or "", code)

    def history() -> list[str]:
        """Return the list of previously executed lines (command history)."""
        return list(get_history()) if get_history else []

    def alias(name: str | None = None, value: str | None = None) -> dict[str, str] | None:
        """alias() -> all aliases; alias('ll', 'ls -la') -> set; alias('ll') -> get value."""
        if name is None:
            return dict(_aliases)
        if value is None:
            return _aliases.get(name)
        _aliases[name] = value
        return None

    def unalias(name: str) -> None:
        """Remove an alias."""
        _aliases.pop(name, None)

    def prompt(s: str | None = None) -> None:
        """Set the REPL prompt. Placeholders: {cwd}, {base}, {user}, {hostname}, {time}, {exit}, {jobs}. prompt() = default."""
        if set_prompt:
            set_prompt(s)

    def help(topic: str = "") -> str:
        """Show help for builtins. help() or help('cd'). Extended: help('prompt'), help('quoting'), help('multiline'), help('windows')."""
        if not topic:
            lines = ["Builtins (use help('name') for details):"]
            for name in sorted(BUILTIN_HELP.keys()):
                lines.append(f"  {name:<12} {BUILTIN_HELP[name]}")
            lines.append("")
            lines.append("Extended docs: help('prompt'), help('quoting'), help('multiline'), help('windows'), help('shell')")
            lines.append("")
            lines.append("Python: expressions, print(), etc. shell.run(cmd), shell.capture(cmd), shell.jobs/fg/bg/kill, shell.cd/pwd/pushd/popd/dirs. help('shell') for script API.")
            lines.append("External commands: type name and args.")
            return "\n".join(lines)
        if topic in EXTENDED_HELP:
            return EXTENDED_HELP[topic].strip()
        if topic in BUILTIN_HELP:
            fn = {"cd": cd, "pwd": pwd, "exit": exit, "env": env, "run": run, "run_capture": run_capture, "history": history, "alias": alias, "unalias": unalias, "prompt": prompt, "help": help}.get(topic)
            return (fn.__doc__ or BUILTIN_HELP[topic]).strip()
        return f"Unknown builtin: {topic!r}"

    return {
        "cd": cd,
        "pwd": pwd,
        "exit": exit,
        "env": env,
        "run": run,
        "run_capture": run_capture,
        "history": history,
        "alias": alias,
        "unalias": unalias,
        "prompt": prompt,
        "help": help,
    }


def run_builtin_command(name: str, args: list[str]) -> str | int | None:
    """Run a builtin command by name (shell invocation).

    Args:
        name: Command name (e.g. "cd", "help").
        args: List of string arguments.

    Returns:
        Output string, exit code (int), or None if name is not a builtin.
    """
    if name == "cd":
        prev = os.getcwd()
        if not args:
            os.chdir(os.path.expanduser("~"))
            os.environ["OLDPWD"] = prev
            update_pwd_env()
            return ""
        # bash joins args WITHOUT stripping: trailing spaces are part of the
        # path (`cd "  "` fails like any other bad path).
        path = " ".join(args)
        if path == "-":
            # bash: cd - goes to OLDPWD and prints the new directory.
            old = os.environ.get("OLDPWD")
            if not old:
                print("pyshell: cd: OLDPWD not set", file=sys.stderr)
                return 2  # match bash
            os.chdir(old)
            os.environ["OLDPWD"] = prev
            update_pwd_env()
            return os.getcwd()
        if path == "":
            return ""  # bash: `cd ""` is a no-op with rc 0
        # No home fallback: a missing directory is an error (bash reports and
        # exits 1); dispatch turns the OSError into the bash-style message.
        os.chdir(os.path.expanduser(path))
        os.environ["OLDPWD"] = prev
        update_pwd_env()
        return ""

    if name == "pwd":
        return os.getcwd()

    if name == "exit":
        if not args:
            code = 0
        else:
            try:
                code = int(args[0])
            except ValueError:
                print(
                    f"pyshell: exit: numeric argument required: {args[0]}",
                    file=sys.stderr,
                )
                code = 2  # match bash
        raise SystemExit(code)

    if name == "env":
        for k, v in sorted(os.environ.items()):
            print(f"{k}={v}")
        return ""

    if name == "help":
        if not args:
            for bname in sorted(BUILTIN_HELP.keys()):
                print(f"  {bname:<12} {BUILTIN_HELP[bname]}")
            print("\nExtended docs: help prompt, help quoting, help multiline, help windows, help shell")
            print("Use help(name) for details. Python: expressions, print(), etc. Commands: name and args.")
        else:
            topic = args[0]
            if topic in EXTENDED_HELP:
                print(EXTENDED_HELP[topic])
            elif topic in BUILTIN_HELP:
                print(BUILTIN_HELP[topic])
            else:
                print(f"Unknown builtin: {topic!r}", file=sys.stderr)
                return 1  # bash: help with an unknown topic fails
        return ""

    return None
