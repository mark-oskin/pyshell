"""Main REPL and shell orchestration.

Entry point: main(). Shell runs the read-eval loop, line reading
(prompt_toolkit-based line editor), history load/save, and .pyshellrc. It
dispatches each logical line with AST-aware rules (Python vs shell) and uses
the executor to run Python or commands/pipelines.
"""

import ast
import os
import re
import subprocess
import sys
import threading
import time
from typing import Any
from pyshell.builtins import update_pwd_env
from pyshell.line_reader import LineEditor, word_at_cursor
from pyshell.parser import (
    parse_redirects,
    split_conditional,
    split_command_list,
    python_block_continuation_needed,
    is_complete_python,
    _split_pipeline,
)
from pyshell.tokenizer import (
    BACKGROUND,
    has_top_level_shell_op,
    is_operator,
    is_plain_word,
    tokenize,
)
from pyshell.executor import (
    Executor,
    BUILTIN_NAMES,
    Redirects,
    _apply_redirects,
    _exit_from_returncode,
    _report_redirect_error,
    _system_exit_code,
)
from pyshell.expansion import expand_redirect_path
from pyshell.command_resolve import lookup_command

# Characters that mark the first word of a line as Python syntax rather than
# a command name (os.path.basename("pyshell/x.py"), [x for x in xs], ...).
_PYTHON_SYNTAX_CHARS = frozenset("()[]{}\"'`,;")

# Characters that the tokenizer / expansion passes re-interpret as syntax.
# Command-substitution output containing one of these must not be spliced
# into the line verbatim (it would be re-parsed as operators, comments, or
# further expansions); it is quoted instead (see _protect_substitution_output).
_SUBST_SYNTAX_CHARS = frozenset(";'\"`()<>|&\\$#~")

# Recursion guard for command substitution nesting (bash nests arbitrarily;
# the guard only stops runaway recursion, and reports when it trips).
_SUBST_MAX_DEPTH = 20

# Head of a shell-side assignment word (NAME=). A $(...) or `...` substitution
# in the right-hand side of one is quoted as a single field — bash never
# word-splits assignment-RHS output, so `x=$(echo a b)` binds "a b" as one
# value (the executor's assignment split then stores it in the namespace).
_ASSIGN_HEAD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _quote_substitution_field(text: str) -> str:
    """Wrap substitution output as one single-quoted field (assignment RHS)."""
    return "'" + text.replace("'", "'\\''") + "'"


# Bash-only control-flow keywords. A line carrying one at a command position
# cannot parse as Python and would arrive shredded by the `;`/`|` splitters
# (per-fragment "command not found" / NameError); the shell reports the
# construct once instead, pointing at the Python equivalent (DESIGN.md §1.1
# rules 2-3). Python's if/while/for are NOT here: valid Python lines are
# owned by _wants_python, and a bash `for` loop is caught by its do/done.
_BASH_CONTROL_FLOW_KEYWORDS = frozenset({
    "if", "then", "else", "elif", "fi",
    "while", "until", "do", "done",
    "case", "esac",
})


def _bash_control_flow_keyword(line: str) -> str | None:
    """Return the first bash-only control-flow keyword at a command position.

    Command position means the first word of a `;`/`&`/`|`-separated segment,
    and the word must be unquoted — a quoted "if" is an argument, as in bash
    (`echo if then fi` keeps working). Comments are ignored by the splitters.
    Returns None when the line carries no such keyword.
    """
    for seg, _term in split_command_list(line):
        for stage in _split_pipeline(seg):
            words, _redirects, _bg = parse_redirects(stage)
            if words:
                w = words[0]
                text = str(w)
                if text in _BASH_CONTROL_FLOW_KEYWORDS and not getattr(w, "quote", ""):
                    return text
    return None


def _protect_substitution_output(text: str, in_dq: bool) -> str:
    """Return command-substitution output in a form that survives re-tokenization.

    Inside double quotes, escape the four characters the tokenizer acts on
    (``\\``, ``"``, ``$``, backtick); everything else there is already literal.
    Outside double quotes, bash field-splits the output and expands each word
    separately, so protection is per word: the output is split on IFS
    whitespace and each field containing a shell syntax character is wrapped
    in single quotes (with the ``'\\''`` trick for embedded quotes); fields
    without them splice through verbatim so word splitting and glob
    expansion still apply.
    """
    if in_dq:
        return (
            text.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("$", "\\$")
            .replace("`", "\\`")
        )
    pieces = re.split(r"([ \t\r\n]+)", text)
    out: list[str] = []
    for piece in pieces:
        if not piece:
            continue
        if any(ch in _SUBST_SYNTAX_CHARS for ch in piece):
            out.append("'" + piece.replace("'", "'\\''") + "'")
        else:
            out.append(piece)
    return "".join(out)


def _first_word(line: str) -> str | None:
    """Return the first whitespace-separated word of line, or None if empty."""
    parts = line.strip().split()
    return parts[0] if parts else None


def _path_like(word: str) -> bool:
    """True when a command word looks like a filesystem path to a program.

    A separator-containing word only counts as a path when it clearly names
    one — ``~/...``, ``/abs/...``, ``./...``, ``../...``, or an existing
    directory as the first component — so arithmetic like ``1/0`` stays
    Python instead of becoming "command not found".
    """
    if word.startswith("~") or os.path.isabs(word):
        return True
    if os.path.sep in word or bool(os.path.altsep and os.path.altsep in word):
        if word.startswith("./") or word.startswith("../"):
            return True
        head = word.split(os.path.sep)[0]
        if os.path.altsep:
            head = head.split(os.path.altsep)[0]
        return os.path.isdir(head)
    return False


def _newline_continuation(head: str) -> bool:
    """True when a trailing backslash means "plain newline" rather than a
    Python explicit line continuation.

    Newline semantics apply when the text before the backslash has a
    top-level shell operator (pipeline example), is a Python block header
    missing its body, or is already complete Python; otherwise the
    backslash is kept so Python sees an explicit continuation
    ("total = 1 + 2 + 3 + \\" + newline + "    4 + 5").
    """
    if has_top_level_shell_op(head):
        return True
    if python_block_continuation_needed(head):
        return True
    return is_complete_python(head)


def _ends_with_odd_backslashes(s: str) -> bool:
    """True when s ends with a live continuation backslash (an odd run).

    An even run of trailing backslashes is a series of escaped backslashes —
    bash treats ``echo a \\\\`` as a complete line whose last argument ends
    in a literal backslash — so only an odd run means "the line continues".
    """
    count = 0
    while count < len(s) and s[len(s) - 1 - count] == "\\":
        count += 1
    return count % 2 == 1


def _pyshell_subprocess_argv(inner: str) -> list[str]:
    """Build argv for `python -m pyshell -c ...` without cwd shadowing the package.

    When cwd contains a directory named `pyshell` (e.g. the project checkout),
    Python prepends cwd to sys.path and imports that folder instead of the installed
    package, causing ImportError. Use -P on 3.11+; on older versions rely on
    PYTHONPATH from _pyshell_subprocess_env().
    """
    argv = [sys.executable]
    if sys.version_info >= (3, 11):
        argv.append("-P")
    argv.extend(["-m", "pyshell", "-c", inner])
    return argv


def _pyshell_subprocess_env() -> dict[str, str]:
    """Return env for subshell child with mismatched VIRTUAL_ENV stripped."""
    from pyshell.subprocess_env import subprocess_env

    env = subprocess_env()
    if sys.version_info >= (3, 11):
        return env
    import pyshell

    pkg_parent = os.path.dirname(os.path.dirname(pyshell.__file__))
    prefix = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = pkg_parent + (os.pathsep + prefix if prefix else "")
    return env


def main() -> int:
    """CLI entry: run REPL, script, or -c command.

    Parses argv for -h, -v, --no-rc, -c CMD, and optional SCRIPT path.
    Returns exit code (0 on success).
    """
    from pyshell import __version__
    argv = sys.argv[1:]
    no_rc = False
    cmd_c = None
    script_path = None
    script_args: list[str] = []
    options_done = False
    i = 0
    while i < len(argv):
        a = argv[i]
        if not options_done:
            if a == "--":
                # End of options: everything after is positional.
                options_done = True
                i += 1
                continue
            if a in ("--help", "-h"):
                _print_usage()
                return 0
            if a in ("--version", "-v"):
                print(__version__)
                return 0
            if a == "--no-rc":
                no_rc = True
                i += 1
                continue
            if a == "-c":
                if i + 1 >= len(argv):
                    print("pyshell: -c requires an argument", file=sys.stderr)
                    return 1
                cmd_c = argv[i + 1]
                i += 2
                continue
            if a.startswith("-"):
                print(f"pyshell: unknown option: {a}", file=sys.stderr)
                return 1
        script_path = a
        script_args = argv[i + 1 :]
        break
    if cmd_c is not None:
        shell = Shell()
        shell.executor.set_exit_callback(shell.request_exit)
        shell.executor.set_history_callback(shell.get_history)
        shell.executor.set_source_callback(shell._run_file_in_current_shell)
        shell.executor.set_shell_helper(ShellHelper(shell))
        try:
            result = shell._eval(cmd_c)
            if result is not None and result != "":
                print(result)
        except SystemExit as e:
            return e.code if isinstance(e.code, int) else 0
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1
        return shell.executor._last_exit_code
    if script_path:
        return run_script(script_path, script_args)
    shell = Shell()
    return shell.run(run_rc=not no_rc)


class ShellHelper:
    """Helper exposed as `shell` in the Python namespace.

    Provides run(cmd), capture(cmd), cd, pwd, pushd, popd, dirs, jobs, fg, bg, kill,
    exit_code, and prompt for use from Python code or scripts.
    """

    def __init__(self, shell: "Shell") -> None:
        """Store reference to the Shell instance."""
        self._shell = shell

    def run(self, cmd: str, background: bool = False) -> int:
        """Run one shell command line. Returns exit code.

        If background is True, runs the command in the background (adds to job list).
        """
        line = cmd.strip()
        if background and line and not line.endswith("&"):
            line = line + " &"
        try:
            result = self._shell._eval(line)
        except NameError as e:
            # bash: an unresolvable command returns 127. A bare unknown word
            # dispatches to Python (DESIGN §3.1), where it would raise
            # NameError instead — map that back to the shell's answer.
            parts = line.split()
            if parts and getattr(e, "name", None) == parts[0]:
                print(f"pyshell: command not found: {parts[0]}", file=sys.stderr)
                return 127
            raise
        # Builtins that *return* output (pwd, dirs, `cd -`) must still show
        # it here — run() is "run one shell command line", and the shell
        # prints what commands return.
        if result is not None and result != "":
            print(result)
        return self._shell.executor._last_exit_code

    def capture(self, cmd: str) -> tuple[str, int]:
        """Run command and capture stdout. Returns (output_string, exit_code)."""
        return self._shell._run_and_capture(cmd)

    def cd(self, path: str = "") -> None:
        """Change current directory; no args = home (~)."""
        self._shell.executor.run_command(["cd", path] if path else ["cd"])

    def pwd(self) -> str:
        """Return current working directory."""
        return os.getcwd()

    def pushd(self, path: str = "") -> None:
        """Push cwd onto stack and cd to path; no path = swap cwd with top of stack."""
        argv = ["pushd", path] if path else ["pushd"]
        self._shell.executor.run_command(argv)

    def popd(self) -> None:
        """Pop directory from stack and cd to it."""
        self._shell.executor.run_command(["popd"])

    def dirs(self) -> str:
        """Return directory stack (cwd and pushd stack) as a string."""
        result = self._shell.executor.run_command(["dirs"])
        return result if isinstance(result, str) else ""

    def jobs(self) -> list[dict]:
        """Return list of jobs. Each dict has id, cmd, status ('running'|'stopped'|'done'), pid."""
        return self._shell.executor.get_jobs()

    def fg(self, spec: str | None = None) -> int:
        """Bring a job to the foreground; wait for it. spec: None or '%n' (e.g. '%1'). Returns exit code."""
        argv = ["fg", spec] if spec else ["fg"]
        self._shell.executor.run_command(argv)
        return self._shell.executor._last_exit_code

    def bg(self, spec: str | None = None) -> int:
        """Resume a stopped job in the background. spec: None or '%n'. Returns exit code (0 on success)."""
        argv = ["bg", spec] if spec else ["bg"]
        self._shell.executor.run_command(argv)
        return self._shell.executor._last_exit_code

    def kill(self, *args: str) -> int:
        """Send signal to process or job. E.g. kill('%1'), kill('-9', '%1'), kill('12345'). Returns exit code."""
        self._shell.executor.run_command(["kill"] + list(args))
        return self._shell.executor._last_exit_code

    def exit_code(self) -> int:
        """Return the exit code of the last run command or pipeline."""
        return self._shell.executor._last_exit_code

    def prompt(self, template: str | None = None) -> str:
        """Get or set the REPL prompt. prompt() returns current prompt; prompt(template) sets it and returns ''."""
        if template is not None:
            self._shell.executor.set_prompt(template)
            return ""
        return self._shell.executor.get_prompt()


def _print_usage() -> None:
    """Print pyshell usage to stdout."""
    print("Usage: pyshell [OPTIONS] [SCRIPT]")
    print()
    print("  Start an interactive shell, or run a script if SCRIPT is given.")
    print()
    print("Options:")
    print("  -c CMD         Run CMD and exit (single command)")
    print("  -h, --help     Show this message and exit")
    print("  --no-rc        Do not load .pyshellrc on startup")
    print("  -v, --version  Print version and exit")
    print()
    print("  In the shell: help for builtins; help prompt, help quoting, help windows for docs.")


def run_script(path: str, script_args: list[str] | None = None) -> int:
    """Execute a pyshell script file in a new Shell.

    Args:
        path: Path to script file.
        script_args: Arguments after the script path, exposed to the script
            as ``sys.argv[1:]`` (like a Python script); ``sys.argv`` is
            restored afterwards.

    Returns:
        Exit code (0 on success; 127 on read error).
    """
    try:
        with open(path, encoding="utf-8") as f:
            content = f.read()
    except OSError as e:
        print(f"pyshell: {e}", file=sys.stderr)
        return 127
    shell = Shell()
    shell.executor.set_exit_callback(shell.request_exit)
    shell.executor.set_history_callback(shell.get_history)
    shell.executor.set_source_callback(shell._run_file_in_current_shell)
    shell.executor.set_shell_helper(ShellHelper(shell))
    exit_code: int | None = None  # None until an explicit exit() is seen
    old_argv = list(sys.argv)
    if script_args is not None:
        sys.argv = [path] + list(script_args)
    try:
        for line in shell._iter_script_lines(content):
            try:
                result = shell._eval(line)
                if result is not None and result != "":
                    print(result)
            except SystemExit as e:
                exit_code = e.code if isinstance(e.code, int) else 0
                break
            except Exception as e:
                # bash (without set -e): a failing command does not stop the
                # script and does not pin the final status — record the error
                # as the command's exit code and keep going; the script's
                # status is whatever the last command left behind.
                print(f"Error: {e}", file=sys.stderr)
                shell.executor._set_exit_code(1)
    finally:
        sys.argv = old_argv
    if exit_code is None:
        # No explicit exit(): report the last command's status. An explicit
        # exit(0) wins even when earlier commands failed.
        exit_code = shell.executor._last_exit_code
    return exit_code


class Shell:
    """Interactive shell: REPL loop, line reading, history, and eval dispatch.

    Uses parser for classification and executor for Python/command/pipeline
    execution. Uses the built-in line editor and persistent history.
    """

    def __init__(self) -> None:
        self.executor = Executor()
        self._running = True
        self._history: list[str] = []
        self._line_key_source = None  # optional override for tests
        self._subst_depth = 0  # command-substitution recursion guard
        self._pending_lines: list[str] = []  # pushback for line reading
        self._editor: LineEditor | None = None  # cached line editor
        # Sync $PWD with the real cwd at startup (bash sets PWD before the
        # first prompt; cd/pushd/popd keep it updated from here on).
        update_pwd_env()

    def run(self, run_rc: bool = True) -> int:
        """Run the read-eval-print loop. Returns exit code. run_rc=False skips .pyshellrc."""
        self.executor.set_exit_callback(self.request_exit)
        self.executor.set_history_callback(self.get_history)
        self.executor.set_source_callback(self._run_file_in_current_shell)
        self.executor.set_shell_helper(ShellHelper(self))
        if run_rc:
            self._run_startup_config()
        self._print_banner()
        self._load_history()
        exit_code = 0
        try:
            while self._running:
                try:
                    line = self._read_line()
                    if line is None:
                        break
                    line = line.strip()
                    if not line:
                        continue
                    self._add_history(line)
                    result = self._eval(line)
                    if result is not None and result != "":
                        print(result)
                except EOFError:
                    break
                except KeyboardInterrupt:
                    print()
                    continue
                except SystemExit as e:
                    exit_code = e.code if isinstance(e.code, int) else 0
                    break
                except Exception as e:
                    print(f"Error: {e}", file=sys.stderr)
                    # Keep $? truthful: a line that raised is a failed command.
                    self.executor._set_exit_code(1)
        finally:
            self._save_history()
        return exit_code

    def _run_file_in_current_shell(self, path: str) -> None:
        """Run a script file in the current shell (same namespace). Used by source / .

        Like bash (and like run_script): a failing line is reported once
        (``Error: …`` on stderr, $?=1) and the file continues; only an
        explicit exit (SystemExit) stops it. The exit code after sourcing is
        the last evaluated line's, so the executor dispatch must not clobber
        it with a blanket 0.
        """
        path = os.path.expanduser(path)
        try:
            with open(path, encoding="utf-8") as f:
                content = f.read()
        except OSError as e:
            raise OSError(f"cannot read {path}: {e}") from e
        evaluated = 0
        for line in self._iter_script_lines(content):
            evaluated += 1
            try:
                result = self._eval(line)
                if result is not None and result != "":
                    print(result)
            except SystemExit:
                raise
            except Exception as e:
                print(f"Error: {e}", file=sys.stderr)
                self.executor._set_exit_code(1)
        if evaluated == 0:
            # bash: sourcing an empty file succeeds.
            self.executor._set_exit_code(0)

    def _run_startup_config(self) -> None:
        """Run .pyshellrc from cwd or home if present.

        Delegates to _run_file_in_current_shell so rc errors follow the same
        contract as `source`: reported once (``Error: …`` on stderr, $?=1)
        and the file continues — a broken rc line used to vanish silently.
        An unreadable file is reported once; an explicit exit() still ends
        the shell at startup (SystemExit propagates).
        """
        for base in [os.getcwd(), os.path.expanduser("~")]:
            path = os.path.join(base, ".pyshellrc")
            if os.path.isfile(path):
                try:
                    self._run_file_in_current_shell(path)
                except OSError as e:
                    print(f"pyshell: {e}", file=sys.stderr)
                break

    def _print_banner(self) -> None:
        print("pyshell -- Python-like shell. Type exit() or Ctrl+D to quit.")
        print()

    def _add_history(self, line: str) -> None:
        """Append line to in-memory history."""
        if not line:
            return
        self._history.append(line)

    _HISTORY_FILENAME = ".pyshell_history"
    _HISTORY_MAX_ENTRIES = 2000

    def _history_file_path(self) -> str:
        """Path to the persistent history file (e.g. ~/.pyshell_history)."""
        return os.path.join(os.path.expanduser("~"), self._HISTORY_FILENAME)

    def _load_history(self) -> None:
        """Load history from file into _history."""
        path = self._history_file_path()
        try:
            with open(path, encoding="utf-8") as f:
                raw_lines = f.readlines()
        except OSError:
            return
        for raw in raw_lines:
            line = raw.rstrip("\n")
            # Unescape: \\ -> \, \\n -> newline, \\r -> carriage return
            line = line.replace("\\\\", "\x00").replace("\\n", "\n").replace("\\r", "\r").replace("\x00", "\\")
            if not line:
                continue
            self._history.append(line)
        if len(self._history) > self._HISTORY_MAX_ENTRIES:
            self._history = self._history[-self._HISTORY_MAX_ENTRIES :]

    def _save_history(self) -> None:
        """Write _history to file (last _HISTORY_MAX_ENTRIES), for persistence."""
        path = self._history_file_path()
        entries = self._history[-self._HISTORY_MAX_ENTRIES :]
        try:
            with open(path, "w", encoding="utf-8") as f:
                for line in entries:
                    escaped = line.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r")
                    f.write(escaped + "\n")
        except OSError:
            pass

    def _get_completions(self, line: str, cursor: int) -> list[str]:
        """Return list of completions for the word at ``cursor`` in ``line``."""
        raw_word, beg = word_at_cursor(line, cursor)
        prefix_lower = raw_word.lower() if raw_word else ""
        completions: list[str] = []
        before_cursor = line[:beg]
        no_line_context = not line.strip() and bool(raw_word)
        tokens_before = before_cursor.strip().split()
        is_first_token = len(tokens_before) == 0
        do_command = is_first_token or (raw_word and raw_word.startswith("$")) or no_line_context
        do_path = not is_first_token or no_line_context or bool(raw_word)

        if do_command:
            if raw_word and raw_word.startswith("$"):
                var_prefix = (raw_word[1:] or "").lower()
                for k in os.environ:
                    if k.startswith(var_prefix.upper()) or k.upper().startswith(var_prefix.upper()):
                        completions.append("$" + k)
                ns = self.executor._get_namespace()
                for k in ns:
                    if isinstance(k, str) and (k.startswith(var_prefix) or k.upper().startswith(var_prefix.upper())):
                        if k not in ("PATH",) or var_prefix:
                            completions.append("$" + k)
            elif not (raw_word and raw_word.startswith("$")):
                builtins = sorted(BUILTIN_NAMES)
                for b in builtins:
                    if b.lower().startswith(prefix_lower):
                        completions.append(b)
                path_env = os.environ.get("PATH", "")
                for d in path_env.split(os.pathsep):
                    if not d:
                        continue
                    try:
                        for name in os.listdir(d):
                            if name.lower().startswith(prefix_lower) and os.access(os.path.join(d, name), os.X_OK):
                                if name not in completions:
                                    completions.append(name)
                    except OSError:
                        pass
        if do_path:
            # Path completion: preserve case of prefix for path parsing, match case-insensitively
            dir_part = os.path.dirname(raw_word)
            file_part = os.path.basename(raw_word)
            try:
                # ~/... completes against the home directory (expanduser);
                # joining "~" onto cwd would search a literal "~" dir.
                if dir_part:
                    search_dir = os.path.normpath(
                        os.path.join(os.getcwd(), os.path.expanduser(dir_part))
                    )
                else:
                    search_dir = os.getcwd()
                for name in os.listdir(search_dir):
                    # An empty file_part (the word ends at a separator) lists
                    # the whole directory, like bash; otherwise match the
                    # file prefix only — never the whole word including its
                    # directory part.
                    if file_part and not name.lower().startswith(file_part.lower()):
                        continue
                    p = os.path.join(search_dir, name)
                    if os.path.isdir(p):
                        completions.append(os.path.join(dir_part, name) + os.sep if dir_part else name + os.sep)
                    else:
                        completions.append(os.path.join(dir_part, name) if dir_part else name)
            except OSError:
                pass
        return sorted(set(completions))

    def _has_unclosed_delimiters(self, text: str) -> bool:
        """True if text has unclosed brackets or quotes (so we need more input)."""
        i = 0
        n = len(text)
        stack: list[str] = []  # expected close chars
        in_triple_dq = False
        in_triple_sq = False
        while i < n:
            if in_triple_dq:
                if text[i : i + 3] == '"""':
                    i += 3
                    in_triple_dq = False
                    continue
                i += 1
                continue
            if in_triple_sq:
                if text[i : i + 3] == "'''":
                    i += 3
                    in_triple_sq = False
                    continue
                i += 1
                continue
            if text[i : i + 3] == '"""':
                in_triple_dq = True
                i += 3
                continue
            if text[i : i + 3] == "'''":
                in_triple_sq = True
                i += 3
                continue
            c = text[i]
            if c == "\\" and i + 1 < n and text[i + 1] in '"\'\\':
                i += 2
                continue
            if stack and stack[-1] in ("'", '"'):
                if c == stack[-1]:
                    stack.pop()
                i += 1
                continue
            if c == "#":
                # Python comment: brackets/quotes inside it do not count
                # (so "x = 1  # don't" does not ask for more input).
                j = text.find("\n", i)
                i = n if j == -1 else j
                continue
            if c == "(":
                stack.append(")")
                i += 1
                continue
            if c == "[":
                stack.append("]")
                i += 1
                continue
            if c == "{":
                stack.append("}")
                i += 1
                continue
            if c in ")]}":
                if stack and stack[-1] == c:
                    stack.pop()
                i += 1
                continue
            if c == '"':
                stack.append('"')
                i += 1
                continue
            if c == "'":
                stack.append("'")
                i += 1
                continue
            i += 1
        return bool(stack) or in_triple_dq or in_triple_sq

    def _find_matching_paren(self, s: str, open_idx: int) -> int:
        """Return index of the ')' that matches s[open_idx] == '(', respecting quotes. -1 if not found."""
        n = len(s)
        if open_idx >= n or s[open_idx] != "(":
            return -1
        depth = 1
        i = open_idx + 1
        in_triple_dq = False
        in_triple_sq = False
        quote = None
        while i < n:
            if in_triple_dq:
                if s[i : i + 3] == '"""':
                    i += 3
                    in_triple_dq = False
                    continue
                i += 1
                continue
            if in_triple_sq:
                if s[i : i + 3] == "'''":
                    i += 3
                    in_triple_sq = False
                    continue
                i += 1
                continue
            if quote is not None:
                if s[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if s[i] == quote:
                    quote = None
                i += 1
                continue
            if s[i : i + 3] == '"""':
                in_triple_dq = True
                i += 3
                continue
            if s[i : i + 3] == "'''":
                in_triple_sq = True
                i += 3
                continue
            if s[i] in "'\"":
                quote = s[i]
                i += 1
                continue
            if s[i] == "(":
                depth += 1
                i += 1
                continue
            if s[i] == ")":
                depth -= 1
                if depth == 0:
                    return i
                i += 1
                continue
            i += 1
        return -1

    def _is_subshell(self, line: str) -> bool:
        """True if line is ( ... ) subshell form: leading '(' and matching ')' at end (not $(...))."""
        stripped = line.strip()
        if not stripped.startswith("(") or stripped.startswith("$("):
            return False
        close = self._find_matching_paren(stripped, 0)
        if close == -1:
            return False
        if stripped[close + 1 :].strip():
            return False
        return True

    def _extract_subshell_content(self, line: str) -> str:
        """Return the inner content of ( ... ) for subshell execution."""
        stripped = line.strip()
        close = self._find_matching_paren(stripped, 0)
        if close == -1:
            return stripped
        return stripped[1:close].strip()

    def _parse_subshell(self, line: str) -> tuple[str, Redirects, bool] | None:
        """Parse a leading ``( ... )`` subshell form with its trailing operators.

        Returns ``(inner, redirects, unsupported)`` or None when the line
        does not start with a subshell form. ``redirects`` are the raw
        trailing redirect ops/targets (bash: ``(echo hi) > f``); comments in
        the tail are dropped by the tokenizer. ``unsupported`` is True when
        anything else follows the closing ')' — pipeline, background, list,
        or conditional operators — which need forked job control and are
        reported instead of mis-parsed as a "(echo not found" command.
        """
        stripped = line.strip()
        if not stripped.startswith("(") or stripped.startswith("$("):
            return None
        close = self._find_matching_paren(stripped, 0)
        if close == -1:
            return None
        inner = stripped[1:close].strip()
        tail = stripped[close + 1 :]
        leftovers, redirects, background = parse_redirects(tail)
        return (inner, redirects, bool(leftovers) or background)

    def _run_subshell(self, inner: str, redirects: Redirects | None = None) -> None:
        """Run inner command line in a new pyshell process; print output and set last exit code.

        With redirects (bash: ``(echo hi) > f``), the child's streams are
        wired to the redirect targets instead of being captured and echoed.
        Python's buffered stdout is flushed first so output order matches
        the order of the lines.
        """
        sys.stdout.flush()
        stdout_f: Any = None
        stderr_f: Any = None
        stdin_f: Any = None
        stderr_to_stdout = False
        if redirects:
            env = self.executor._get_namespace()
            expanded = [(op, expand_redirect_path(path, env)) for op, path in redirects]
            try:
                stdout_f, stderr_f, stdin_f, stderr_to_stdout = _apply_redirects(expanded)
            except OSError as e:
                _report_redirect_error(e)
                self.executor._set_exit_code(1)
                return
        try:
            proc = subprocess.run(
                _pyshell_subprocess_argv(inner),
                stdout=stdout_f if stdout_f is not None else subprocess.PIPE,
                stderr=(
                    subprocess.STDOUT
                    if stderr_to_stdout
                    else stderr_f if stderr_f is not None else subprocess.PIPE
                ),
                stdin=stdin_f if stdin_f is not None else None,
                text=True,
                env=_pyshell_subprocess_env(),
            )
        finally:
            for f in (stdout_f, stderr_f, stdin_f):
                if f is not None:
                    try:
                        f.close()
                    except OSError:
                        pass
        if stdout_f is None and proc.stdout:
            print(proc.stdout, end="")
        if stderr_f is None and not stderr_to_stdout and proc.stderr:
            print(proc.stderr, end="", file=sys.stderr)
        self.executor._set_exit_code(_exit_from_returncode(proc.returncode))

    def _read_editable(self, prompt: str) -> str | None:
        """Read one edited line (prompt_toolkit session cached across reads)."""
        if self._editor is None:
            self._editor = LineEditor(
                history=self._history,
                complete=self._get_completions,
                key_source=self._line_key_source,
            )
        return self._editor.read(prompt)

    def _read_line(self) -> str | None:
        r"""Read a line with optional continuation (trailing \ and unclosed delimiters)."""
        if self._pending_lines:
            # A dedented line pushed back while ending a Python block. Run
            # it through the same continuation rules as fresh input: it may
            # itself be a block header or an incomplete line.
            line = self._pending_lines.pop(0)
        else:
            try:
                prompt = self.executor.get_prompt()
                line = self._read_editable(prompt)
                if line is None:
                    return None
            except EOFError:
                return None
            if "\n" in line:
                return line
        block_header = python_block_continuation_needed(line)
        # Backslash / unclosed-delimiter continuation. A trailing backslash
        # means either "plain newline" (shell operator, block header, or
        # complete statement — see _newline_continuation) or a Python
        # explicit continuation, which must keep the backslash.
        while _ends_with_odd_backslashes(line) or self._delimiters_incomplete(line):
            try:
                cont = self._read_editable("... ")
                if cont is None:
                    return line.strip() or None
                if _ends_with_odd_backslashes(line) and _newline_continuation(line[:-1].rstrip()):
                    line = line[:-1].rstrip() + "\n" + cont
                else:
                    line += "\n" + cont
            except EOFError:
                return line.strip() or None
        # Compound header missing its body: the accumulated text can parse as
        # complete after a single body line, so keep reading until a blank
        # line (the Python-REPL convention) or a dedented line ends the
        # block. A dedented line is pushed back for the next logical line.
        if block_header or python_block_continuation_needed(line):
            header_indent = len(line) - len(line.lstrip())
            while True:
                try:
                    cont = self._read_editable("... ")
                except EOFError:
                    break
                if cont is None or not cont.strip():
                    break  # EOF or blank line: end of block
                indent = len(cont) - len(cont.lstrip())
                if indent <= header_indent:
                    self._pending_lines.append(cont)
                    break
                line += "\n" + cont
        return line

    def _line_complete(self, line: str) -> bool:
        """True when a (possibly multiline) logical line is complete.

        Incomplete means: ends with a backslash continuation, is a Python
        block header missing its body, or has unclosed brackets/quotes —
        unless the first word names a command, in which case a stray quote
        is just an argument ("echo don't" is complete, and runs as shell).
        Only an odd run of trailing backslashes continues the line — an even
        run is escaped backslashes (bash: ``echo a \\\\`` is complete).
        """
        if _ends_with_odd_backslashes(line):
            return False
        if python_block_continuation_needed(line):
            return False
        if self._delimiters_incomplete(line):
            return False
        return True

    def _iter_script_lines(self, content: str):
        """Yield logical lines from script or rc-file content.

        Applies the REPL's rules: backslash continuations, unclosed
        delimiters, and Python block headers — a block accumulates while
        lines stay indented deeper than its header and ends at the first
        dedented line (which is re-processed as its own line) or EOF.
        Blank lines and # comments are skipped outside a continued
        construct; blank lines inside a block neither extend nor end it.
        """
        lines = content.split("\n")
        buffer: list[str] = []
        block_indent: int | None = None
        idx = 0
        while idx < len(lines):
            raw = lines[idx]
            idx += 1
            stripped = raw.strip()
            if block_indent is not None:
                if not stripped:
                    continue  # blank line: neither body nor terminator
                indent = len(raw) - len(raw.lstrip())
                if indent > block_indent:
                    buffer.append(raw)
                    continue
                # Dedented: the block is complete; reprocess this line.
                idx -= 1
                line = "\n".join(buffer)
                buffer = []
                block_indent = None
                if self._line_complete(line):
                    yield line
                else:
                    buffer = [line]
                continue
            if buffer:
                if _ends_with_odd_backslashes(stripped):
                    head = stripped[:-1].rstrip()
                    if _newline_continuation("\n".join(buffer + [head])):
                        buffer.append(head)
                    else:
                        buffer.append(stripped)
                    continue
                buffer.append(raw)
                line = "\n".join(buffer)
                buffer = []
                if self._line_complete(line):
                    yield line
                elif python_block_continuation_needed(line):
                    buffer = [line]
                    block_indent = len(line) - len(line.lstrip())
                else:
                    buffer = [line]
                continue
            if _ends_with_odd_backslashes(stripped):
                head = stripped[:-1].rstrip()
                if _newline_continuation(head):
                    buffer = [head]
                else:
                    buffer = [stripped]
                continue
            if not stripped or stripped.startswith("#"):
                continue
            if self._line_complete(raw):
                yield raw
            elif python_block_continuation_needed(raw):
                buffer = [raw]
                block_indent = len(raw) - len(raw.lstrip())
            else:
                buffer = [raw]
        if buffer:
            yield "\n".join(buffer)

    def _run_and_capture(self, line: str) -> tuple[str, int]:
        """Run one line through _eval, capture stdout, return (output, exit_code).

        On POSIX this forks a child (bash-subshell semantics): the child
        inherits the full namespace — so ``$(pwd)``, ``$(2+3)`` and user
        functions work — but its side effects (cwd, aliases, os.environ,
        namespace assignments) die with it, and it runs at its place in the
        command list rather than before the whole line. On Windows (no fork)
        it falls back to running in-process, where side effects do leak.
        """
        if hasattr(os, "fork"):
            try:
                return self._run_and_capture_forked(line)
            except OSError:
                pass  # fork failed (fd/thread limits) — fall back in-process
        return self._run_and_capture_inline(line)

    def _run_and_capture_forked(self, line: str) -> tuple[str, int]:
        """Forked capture: run the line in a child, pipe stdout and stderr back.

        The child rebinds fds 1/2 to the capture pipes and its Python-level
        stdout/stderr to fd-backed streams (so prints and subprocess output
        land in the capture even when the parent's streams were replaced, e.g.
        under pytest), then exits via os._exit — no REPL cleanup, no atexit,
        nothing the parent would double-run. The parent drains both pipes on
        threads (a child's subprocesses may write either), waits for the
        child, and forwards the child's stderr to this shell's stderr so
        diagnostics still reach the user.
        """
        # Flush before the child inherits the buffers: it rebinds
        # stdout/stderr, so anything unflushed here would be lost or, worse,
        # duplicated by the inherited buffer objects.
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except (OSError, ValueError):
            pass
        enc = getattr(sys.stdout, "encoding", None) or "utf-8"
        out_r, out_w = os.pipe()
        err_r, err_w = os.pipe()
        try:
            pid = os.fork()
        except OSError:
            for fd in (out_r, out_w, err_r, err_w):
                try:
                    os.close(fd)
                except OSError:
                    pass
            raise  # caller falls back to the in-process path
        if pid == 0:
            code = 0
            try:
                os.dup2(out_w, 1)
                os.dup2(err_w, 2)
            except OSError:  # pragma: no cover - fds exhausted
                os._exit(1)
            for fd in (out_r, out_w, err_r, err_w):
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                # closefd=False: os._exit must not race stream cleanup with
                # the fds; flushing below is what pushes the data out.
                sys.stdout = open(1, "w", encoding=enc, closefd=False)  # noqa: SIM115
                sys.stderr = open(2, "w", encoding=enc, closefd=False)  # noqa: SIM115
            except (OSError, ValueError):  # pragma: no cover - defensive
                pass  # keep inherited streams; the fds are redirected anyway
            try:
                result = self._eval(line.strip())
                if result is not None and result != "":
                    # Builtins that *return* output (pwd, dirs) must still
                    # land in the capture — bash's $(pwd). Commands that
                    # already printed return "" or None, so this never
                    # doubles output.
                    print(result)
                code = self.executor._last_exit_code
            except SystemExit as e:
                # `exit` inside a substitution ends only the subshell (bash:
                # `echo a $(exit 1)` still prints "a" and keeps the shell
                # alive); its code becomes this capture's status. The parent's
                # _running is untouched — the child never gets near it.
                code = _system_exit_code(e)
            except BaseException as e:
                # A failing line in a substitution reports once and yields an
                # empty expansion (bash keeps going with $?=1); it must not
                # kill the outer shell.
                try:
                    print(f"Error: {e}", file=sys.stderr)
                except Exception:
                    pass
                code = 1
            try:
                sys.stdout.flush()
                sys.stderr.flush()
            except Exception:
                pass
            os._exit(code)
        # Parent: close the write ends, drain both pipes, reap the child.
        for fd in (out_w, err_w):
            try:
                os.close(fd)
            except OSError:
                pass
        out_chunks: list[str] = []
        err_chunks: list[str] = []

        def drain(fd: int, chunks: list[str]) -> None:
            try:
                with os.fdopen(fd, "r", encoding=enc, errors="replace") as read_pipe:
                    chunks.append(read_pipe.read())
            except OSError:  # pragma: no cover - defensive
                pass

        readers = [
            threading.Thread(target=drain, args=(out_r, out_chunks), daemon=True),
            threading.Thread(target=drain, args=(err_r, err_chunks), daemon=True),
        ]
        for t in readers:
            t.start()
        try:
            _, status = os.waitpid(pid, 0)
        except KeyboardInterrupt:
            # The child shares this process group, so Ctrl-C reached it too;
            # reap it briefly before letting the interrupt propagate.
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                try:
                    wpid, wstatus = os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    break  # already reaped
                if wpid:
                    status = wstatus
                    break
                time.sleep(0.05)
            raise
        for t in readers:
            t.join()
        if os.WIFEXITED(status):
            code = os.WEXITSTATUS(status)
        elif os.WIFSIGNALED(status):
            code = 128 + os.WTERMSIG(status)
        else:  # pragma: no cover - stopped/killed other than by a signal
            code = 1
        if err_chunks:
            try:
                sys.stderr.write("".join(err_chunks))
                sys.stderr.flush()
            except (OSError, ValueError):
                pass  # e.g. stderr closed on Windows when capturing
        return ("".join(out_chunks), code)

    def _run_and_capture_inline(self, line: str) -> tuple[str, int]:
        """In-process capture fallback (no fork: Windows).

        Uses a real pipe (not StringIO) so pipelines get a real fd and produce
        output on all platforms. A reader thread drains the pipe while the
        command runs, so output larger than the pipe buffer cannot deadlock;
        the thread owns and closes the read end on every path. Unlike the
        forked path, this runs in the parent: side effects (cd, alias,
        namespace writes) leak into the shell, and the line runs before any
        earlier ``;`` segment — known Windows-only limitations.
        """
        old_stdout = sys.stdout
        rfd, wfd = os.pipe()
        enc = getattr(old_stdout, "encoding", None) or "utf-8"
        write_pipe = open(wfd, "w", encoding=enc)  # noqa: SIM115
        sys.stdout = write_pipe
        chunks: list[str] = []

        def drain() -> None:
            try:
                with os.fdopen(rfd, "r", encoding=enc) as read_pipe:
                    chunks.append(read_pipe.read())
            except OSError:  # pragma: no cover - defensive
                pass

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        exit_code: int | None = None
        saved_running = self._running
        try:
            try:
                result = self._eval(line.strip())
            except SystemExit as e:
                # `exit` inside a substitution ends only the subshell
                # (bash: `echo a $(exit 1)` still prints "a" and keeps the
                # shell alive); its code becomes this capture's status.
                # request_exit also clears _running — restore it so a
                # captured exit() cannot end the REPL loop.
                self._running = saved_running
                exit_code = _system_exit_code(e)
                self.executor._set_exit_code(exit_code)
                result = None
            # Builtins that *return* their output (pwd, dirs) instead of
            # printing it must still land in the capture — bash's $(pwd).
            # Commands that already printed return "" or None, so this never
            # doubles output.
            if result is not None and result != "":
                print(result)
        finally:
            write_pipe.close()
            sys.stdout = old_stdout
        reader.join()
        return (
            "".join(chunks),
            exit_code if exit_code is not None else self.executor._last_exit_code,
        )

    def _expand_command_substitution(self, line: str) -> str:
        """Replace $(...) and `...` with command output, respecting quotes.

        Single-quoted regions are literal (no substitution, bash-style);
        substitutions inside double quotes do expand. Backslash escapes are
        preserved, and the $(...) scan skips quoted regions and escapes so a
        paren inside quotes does not end the substitution early. A recursion
        guard (_SUBST_MAX_DEPTH) stops runaway nesting with a warning rather
        than silently echoing shell syntax as data; captured output is passed
        through _protect_substitution_output so syntax characters in it are
        not re-parsed as operators (or re-expanded) when the line is
        tokenized.
        """
        if self._subst_depth >= _SUBST_MAX_DEPTH:
            print(
                "pyshell: warning: command substitution nested too deeply; leaving it unexpanded",
                file=sys.stderr,
            )
            return line
        result: list[str] = []
        i = 0
        n = len(line)
        in_dq = False
        # Line index where the current word began: a substitution whose word
        # prefix matches NAME= is an assignment RHS (quoted as one field).
        word_start = 0
        while i < n:
            c = line[i]
            if not in_dq and (c.isspace() or c in ";|&<>()"):
                # Word boundary (quotes and backslash escapes keep a word
                # together — they are consumed by the branches below).
                word_start = i + 1
            if c == "\\" and i + 1 < n:
                result.append(line[i : i + 2])
                i += 2
                continue
            if not in_dq and c == "'":
                # Single-quoted: copy verbatim, no substitutions inside.
                j = line.find("'", i + 1)
                end = n if j == -1 else j + 1
                result.append(line[i:end])
                i = end
                continue
            if c == '"':
                in_dq = not in_dq
                result.append(c)
                i += 1
                continue
            if c == "`":
                j = i + 1
                while j < n and line[j] != "`":
                    if line[j] == "\\" and j + 1 < n:
                        j += 2
                    else:
                        j += 1
                if j >= n:
                    result.append(c)
                    i += 1
                    continue
                sub = line[i + 1 : j].strip()
                out = self._capture_substitution(sub).rstrip("\n")
                if not in_dq and _ASSIGN_HEAD_RE.match(line[word_start:i]):
                    # Assignment RHS: quote as one field (bash: no word split).
                    result.append(_quote_substitution_field(out))
                else:
                    result.append(_protect_substitution_output(out, in_dq))
                i = j + 1
                word_start = i
                continue
            if c == "$" and i + 1 < n and line[i + 1] == "(":
                depth_paren = 1
                j = i + 2
                quote: str | None = None
                while j < n and depth_paren > 0:
                    ch = line[j]
                    if quote is not None:
                        if ch == "\\" and quote == '"':
                            j += 2
                            continue
                        if ch == quote:
                            quote = None
                        j += 1
                        continue
                    if ch in ("'", '"'):
                        quote = ch
                        j += 1
                        continue
                    if ch == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if ch == "(":
                        depth_paren += 1
                    elif ch == ")":
                        depth_paren -= 1
                    j += 1
                if depth_paren == 0:
                    sub = line[i + 2 : j - 1].strip()
                    out = self._capture_substitution(sub).rstrip("\n")
                    if not in_dq and _ASSIGN_HEAD_RE.match(line[word_start:i]):
                        # Assignment RHS: quote as one field (bash: no word
                        # split), so `x=$(echo a b)` binds the whole value.
                        result.append(_quote_substitution_field(out))
                    else:
                        result.append(_protect_substitution_output(out, in_dq))
                    i = j
                    word_start = i
                    continue
                result.append(c)
                i += 1
                continue
            result.append(c)
            i += 1
        return "".join(result)

    def _capture_substitution(self, sub: str) -> str:
        """Run one command substitution with a recursion guard; return its stdout.

        The substituted command's exit code is recorded on the executor
        (bash-like): a standalone ``$(false)`` leaves $?=1, while
        ``echo $(false)`` ends with the outer command's code because the
        outer command runs afterwards and overwrites it.
        """
        self._subst_depth += 1
        try:
            out, code = self._run_and_capture(sub)
        finally:
            self._subst_depth -= 1
        self.executor._set_exit_code(code)
        return out

    def _expand_aliases(self, line: str, depth: int = 0) -> str:
        """Expand first word if it is an alias. Max depth 10 to avoid infinite loops."""
        if depth > 10:
            return line
        s = line.strip()
        if not s:
            return line
        parts = s.split(None, 1)
        first = parts[0]
        rest = parts[1] if len(parts) > 1 else ""
        if first in self.executor._aliases:
            expanded = self.executor._aliases[first] + (" " + rest if rest else "")
            return self._expand_aliases(expanded, depth + 1)
        return line

    def _eval(self, line: str):
        """Parse and execute one line; return result for printing or None."""
        self.executor._prune_finished_jobs()
        line = self._expand_aliases(line)
        sub = self._parse_subshell(line)
        if sub is not None:
            inner, redirects, unsupported = sub
            if unsupported:
                print(
                    "pyshell: warning: subshell with trailing pipeline, background, or list operators is not supported",
                    file=sys.stderr,
                )
                self.executor._set_exit_code(127)
                return None
            if inner:
                self._run_subshell(inner, redirects)
            return None
        if self._wants_python(line):
            return self.executor.run_python(line, line)
        return self._run_shell_line(line)

    def _wants_python(self, line: str) -> bool:
        """Decide whether a line should run as Python (AST-aware dispatch).

        Shell wins when the line has a top-level shell operator (|, &&, ||,
        trailing &) or when its first word names a command (alias, builtin,
        path, or something resolvable on PATH). Otherwise the line runs as
        Python when it parses — including bare names that exist in the
        namespace (variables), and incomplete blocks, which surface a clear
        SyntaxError instead of a confusing "command not found".
        """
        if has_top_level_shell_op(line):
            return False
        if python_block_continuation_needed(line):
            return True
        first = _first_word(line)
        if self._delimiters_incomplete(line):
            # An unfinished Python line surfaces a clear SyntaxError rather
            # than a confusing "command not found".
            return True
        # A command name glued to a list operator ("pwd;", "history; pwd")
        # still names a command: tokenize splits the operator off regardless
        # of spacing, so check the tokenized words before the syntax-character
        # rule below fires on the glued character (bash: `pwd;` is a command
        # list, not Python).
        words = tokenize(line)
        if (
            len(words) >= 2
            and is_plain_word(words[0])
            and str(words[1]) in (";", "&")
            and self._first_word_is_command(str(words[0]))
        ):
            return False
        try:
            ast.parse(line)
        except SyntaxError:
            return False
        if first is None:
            return True
        if _PYTHON_SYNTAX_CHARS & set(first):
            # The first word is an expression, not a command name — e.g.
            # os.path.basename("pyshell/x.py") (the '/' is inside an
            # argument), [x for x in xs], "s" if x else "t".
            return True
        if _path_like(first):
            return False
        if first in self.executor._aliases or first in BUILTIN_NAMES:
            return False
        if first in self.executor._get_namespace():
            return True
        if lookup_command(first):
            return False
        return True

    def _first_word_is_command(self, first: str) -> bool:
        """True when the first word names a command (alias, builtin, path, or on PATH)."""
        return (
            _path_like(first)
            or first in self.executor._aliases
            or first in BUILTIN_NAMES
            or bool(lookup_command(first))
        )

    def _delimiters_incomplete(self, line: str) -> bool:
        """True when unclosed brackets/quotes mean the line needs more input.

        A command first word keeps shell priority: the stray quote is an
        argument ("echo don't" is complete), so the line does not hang the
        continuation prompt or swallow the rest of a script.
        """
        if not self._has_unclosed_delimiters(line):
            return False
        first = _first_word(line)
        return first is None or not self._first_word_is_command(first)

    def _run_shell_line(self, line: str, expand_subst: bool = True, background: bool = False):
        """Run a shell line: substitutions, then command list, conditional
        chain, pipeline, or command.

        Args:
            line: The raw (alias-expanded) line.
            expand_subst: When False, command substitution is skipped (segments
                of an already-substituted line).
            background: When True, this line is a `&`-terminated list segment;
                OR'd with a trailing & parsed from the line itself.
        """
        if expand_subst:
            line = self._expand_command_substitution(line)
        # Bash control-flow syntax is out of scope (DESIGN.md §1.1 rule 2);
        # the splitters would shred such a line into per-fragment 127s and
        # NameErrors — report the construct once instead (rule 3). Checked
        # AFTER substitution so raw $(...) is never scanned (a substitution
        # is diagnosed by its own child) and assignment RHS never false-
        # positives; _eval_one re-checks already-substituted segments, so
        # `&&`/`||` chain segments are covered too.
        bash_kw = _bash_control_flow_keyword(line)
        if bash_kw is not None:
            print(
                "pyshell: bash control-flow syntax isn't supported — "
                f"use Python blocks (found: {bash_kw!r})",
                file=sys.stderr,
            )
            self.executor._set_exit_code(1)
            return None
        words, redirects, bg = parse_redirects(line)
        background = background or bg
        if any(is_operator(w, ";") for w in words) or any(
            is_operator(w, BACKGROUND) for w in words
        ):
            # Command list (`cmd1; cmd2`, `cmd1 & cmd2`) is the outermost
            # construct; each segment is evaluated on its own.
            return self._eval_command_list(line)
        operators = {
            str(w)
            for w in words
            if any(is_operator(w, op) for op in ("|", "||", "&&"))
        }
        if "||" in operators or "&&" in operators:
            chain_line = line
            if background:
                # bash backgrounds the whole &&/|| list as one job; a chain
                # runs in-process here (segments may be Python), so it runs
                # in the foreground — but a trailing & must not detach the
                # last segment as a phantom job either.
                stripped = line.rstrip()
                if stripped.endswith("&") and not stripped.endswith("&&"):
                    chain_line = stripped[:-1].rstrip()
            return self._eval_conditional(split_conditional(chain_line))
        if "|" in operators:
            # Aliases expand per segment: `alias ll=...; ll | head` must see
            # the same expansions as a bare line. Redirects are parsed per
            # segment so each stage gets its own wiring (bash semantics).
            segments = [self._expand_aliases(seg) for seg in _split_pipeline(line)]
            if len(segments) >= 2:
                parsed = [parse_redirects(seg) for seg in segments]
                return self.executor.run_pipeline(
                    [p[0] for p in parsed],
                    redirects=redirects,
                    background=background,
                    segment_sources=segments,
                    segment_redirects=[p[1] for p in parsed],
                    # Classify stages with the same AST-aware dispatch the
                    # REPL uses, so a variable (`x = 5` then `x | cat`) or a
                    # bare-name call is a Python stage here too — parse_line
                    # alone would misclassify it as an external command.
                    segment_python=[self._wants_python(seg) for seg in segments],
                )
        if not words:
            if not redirects:
                return None
            # A bare redirect with no command still applies (bash: `> f`
            # creates or truncates f; `< f` fails when f is unreadable).
            return self.executor.run_command([], redirects=redirects, background=background)
        return self.executor.run_command(words, redirects=redirects, background=background)

    def _eval_conditional(self, chain: list[tuple[str, str | None]]):
        """Run a chain of segments connected by && and ||.

        bash semantics: segments run left to right, and each segment runs only
        when the connector before it agrees with the last *executed* segment's
        status (&& needs success, || needs failure), so
        ``false && echo A || echo B`` runs ``echo B``. A skipped segment does
        not change the tracked status. Redirects and background are taken from
        each segment's own text. Every executed segment's returned output is
        printed as it runs (bash); only the last result is returned for the
        caller to print.
        """
        ok = True  # status of the last executed segment; first segment always runs
        executed: list = []  # results of the executed segments, in order
        for idx, (seg, _connector) in enumerate(chain):
            if idx > 0:
                prev = chain[idx - 1][1]
                if prev == "&&" and not ok:
                    continue
                if prev == "||" and ok:
                    continue
            if not seg.strip():
                continue
            seg = self._expand_aliases(seg)
            if not seg.strip():
                continue
            result = self._eval_one(seg)
            ok = self.executor._last_exit_code == 0
            executed.append(result)
        for result in executed[:-1]:
            if result is not None and result != "":
                print(result)
        return executed[-1] if executed else None

    def _eval_command_list(self, line: str):
        """Run `;`- and `&`-separated segments in order; return last result.

        Each segment is dispatched on its own (Python, conditional, pipeline,
        or command) with its own redirects and background flag; a segment
        terminated by `&` runs in the background, as in bash. Every segment's
        returned output is printed as it runs (bash); only the last result is
        returned for the caller to print. The exit code is that of the last
        segment. A segment that raises is reported once (``Error: …`` on
        stderr, $?=1) and the list continues, as in bash and in the REPL loop
        — SystemExit (``exit``) and Ctrl-C still stop everything. Known
        limitation: a `&&`/`||` chain terminated by `&` (``a && b &``) runs
        its chain in the foreground — backgrounding a whole chain needs a
        forked subshell (see _run_shell_line).
        """
        segments = split_command_list(line)
        result = None
        for idx, (seg, terminator) in enumerate(segments):
            try:
                result = self._eval_one(seg, background=(terminator == "&"))
            except Exception as e:
                # A raising segment is a failed command: report once, set
                # $?=1, keep going (bash and the REPL loop both continue;
                # SystemExit/KeyboardInterrupt are BaseExceptions and
                # propagate, so `exit` and Ctrl-C still stop the list).
                print(f"Error: {e}", file=sys.stderr)
                self.executor._set_exit_code(1)
                result = None
            if idx < len(segments) - 1 and result is not None and result != "":
                print(result)
        return result

    def _eval_one(self, cmd_line: str, background: bool = False):
        """Parse and run one command or pipeline segment (no conditional splitting).

        Substitutions were already expanded on the full line, so they are not
        re-expanded here. Aliases are expanded per segment: `alias ll=...; ll`
        and `a; b` lists must see the same expansions as a bare line
        (expansion is idempotent, so re-expanding an already-expanded segment
        is harmless). A `background` flag from a `&`-terminated list segment
        applies to shell lines (Python segments always run in the foreground).
        """
        cmd_line = self._expand_aliases(cmd_line)
        if self._wants_python(cmd_line):
            return self.executor.run_python(cmd_line, cmd_line)
        return self._run_shell_line(cmd_line, expand_subst=False, background=background)

    def get_history(self) -> list[str]:
        """Return a copy of the current history list (for history builtin)."""
        return list(self._history)

    def request_exit(self, code: int = 0) -> None:
        """Stop the REPL and raise SystemExit(code)."""
        self._running = False
        raise SystemExit(code)
