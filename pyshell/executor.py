"""Execute Python code and shell commands.

The Executor holds the Python namespace, aliases, jobs, prompt template,
and callbacks. It runs Python via run_python, and shell commands/pipelines
via run_command and run_pipeline. Redirects are applied in _apply_redirects.
"""

import ast
import errno
import io
import os
import re
import signal
import subprocess
import sys
import threading
from datetime import datetime
from typing import Any

try:
    import socket
except ImportError:
    socket = None  # type: ignore

from pyshell.builtins import (
    make_builtins,
    run_builtin_command,
    run_ls_dir,
    run_cat,
    run_echo,
    run_mkdir,
    update_pwd_env,
)
from pyshell.expansion import (
    _mask_of,
    expand_assignment_value,
    expand_command_argv,
    expand_redirect_path,
)
from pyshell.parser import parse_line
from pyshell.tokenizer import Word, QUOTE_SINGLE
from pyshell.command_resolve import lookup_command, resolve_command_argv
from pyshell.subprocess_env import subprocess_env

# Type for redirect list: (op, path or None for 2>&1)
Redirects = list[tuple[str, str | None]]

# Any fd-duplicate form: "<dst>&<src>" or bare ">&<src>" (dst 1), e.g.
# ">&1", "1>&1", "2>&2", "3>&1". The parser routes these here via
# FD_DUP_RE/BARE_DUP_RE; _apply_redirects accepts the self-duplicates as
# bash no-ops and warns on the rest.
_DUP_ANY_RE = re.compile(r"^(\d*)>&(\d+)$")

# Pipeline stage kinds whose stdout the next stage can consume as a stream
# (fd-chained) instead of needing the output materialized as a string.
# "empty"/"winbuiltin" successors need the string (or drop the output).
_STREAM_CONSUMERS = frozenset({"external", "python", "builtin", "truefalse"})

# Names recognized as shell commands. Python-namespace helpers (run,
# run_capture) are deliberately NOT here: they are not shell commands, and
# listing them made `type run` claim "shell builtin" and `run x` fail with a
# confusing "command not found: run".
BUILTIN_NAMES = frozenset({
    "cd", "pwd", "exit", "env", "history", "alias", "unalias",
    "prompt", "help", "jobs", "fg", "bg", "kill", "pushd", "popd", "dirs", "source", "type", "which",
    "true", "false", "mkdir", "export",
}) | (frozenset({"ls", "dir", "cat", "echo"}) if os.name == "nt" else frozenset())

# Namespace names the shell itself manages; an environment variable with
# one of these names is never injected (it must not shadow shell state).
_SHELL_MANAGED_NAMESPACE = frozenset({"last_exit_code", "sys", "shell"})


def _exit_from_returncode(code: int | None) -> int:
    """Normalize a subprocess returncode into a shell exit code.

    None means "still running" (shouldn't reach here); a negative returncode
    means the process died of signal N — bash reports that as 128 + N.
    """
    if code is None:
        return 0
    if code < 0:
        return 128 - code
    return code


# A leading word matching this is a shell-side assignment (NAME=value), never
# a command name. Only reached on lines that cannot parse as Python — a bare
# ``X=abc`` is valid Python and stays Python (DESIGN.md §1.1, Python-first).
_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _is_assignment_word(item: Any) -> bool:
    """True when a token is ``NAME=...`` with an unquoted, unescaped head."""
    text = str(item)
    m = _ASSIGN_RE.match(text)
    if not m:
        return False
    return all(c == "n" for c in _mask_of(item, text)[: m.end()])


def _literal_word(text: str) -> Word:
    """A fully literal token: expansion passes it through unchanged."""
    return Word(text, QUOTE_SINGLE)


def _split_assignments(argv: list, env: dict) -> tuple[list[tuple[str, str]], list]:
    """Split leading ``NAME=value`` assignment words from a command's argv.

    Returns ``(assignments, rest)``: each assignment is a (name, expanded
    value) pair, values expanded quote-aware but never globbed or word-split
    (bash rule). The first word that is not an assignment ends the run, so
    ``cmd X=1`` leaves ``X=1`` as a plain argument. An empty argv yields
    ``([], argv)``. The name and ``=`` must be unquoted and unescaped (bash:
    ``'X'=1`` and a substituted ``$(echo X=1)`` are command words, never
    assignments).
    """
    n = 0
    while n < len(argv) and _is_assignment_word(argv[n]):
        n += 1
    if n == 0:
        return [], argv
    assigns: list[tuple[str, str]] = []
    for item in argv[:n]:
        name, _eq, _value = str(item).partition("=")
        assigns.append((name, expand_assignment_value(item, env, offset=len(name) + 1)))
    return assigns, list(argv[n:])


class Executor:
    """Evaluates Python-like code and runs shell commands.

    Holds namespace, aliases, jobs, prompt, and callbacks. Entry points:
    run_python, run_command, run_pipeline. Builtins and external commands
    are dispatched here; redirects and expansion are applied before execution.
    """

    def __init__(self) -> None:
        self._namespace: dict[str, Any] = {}
        self._exit_callback: Any = None
        self._history_callback: Any = None
        self._last_exit_code: int = 0
        self._aliases: dict[str, str] = {}
        self._jobs: list[dict[str, Any]] = []
        self._next_job_id: int = 1
        self._prompt: str | None = None
        self._source_callback: Any = None
        self._dir_stack: list[str] = []
        self._shell_helper: Any = None
        # Env-injected namespace names → the os.environ value they were
        # injected with, so later mutations can be detected and applied.
        self._env_injected: dict[str, str] = {}

    def set_shell_helper(self, helper: Any) -> None:
        """Set the object exposed as `shell` in the Python namespace."""
        self._shell_helper = helper

    def set_exit_callback(self, callback: Any) -> None:
        """Set callback(code: int) invoked on exit(code)."""
        self._exit_callback = callback

    def set_history_callback(self, callback: Any) -> None:
        """Set callback() that returns the list of history lines."""
        self._history_callback = callback

    def set_prompt(self, s: str | None) -> None:
        """Set custom prompt template; None restores default.

        Placeholders: {cwd}, {base}, {user}, {hostname}, {time}, {exit}, {jobs}.
        """
        self._prompt = s

    def set_source_callback(self, callback: Any) -> None:
        """Set callback(path) to run a script in the current shell (source / .)."""
        self._source_callback = callback

    def get_aliases(self) -> dict[str, str]:
        return dict(self._aliases)

    def set_alias(self, name: str, value: str) -> None:
        self._aliases[name] = value

    def unalias(self, name: str) -> None:
        self._aliases.pop(name, None)

    def _get_namespace(self) -> dict[str, Any]:
        if self._exit_callback and "cd" not in self._namespace:
            self._namespace.update(
                make_builtins(
                    self._exit_callback,
                    self._history_callback,
                    self._aliases,
                    self.set_prompt,
                    self._set_exit_code,
                )
            )
        self._refresh_env_in_namespace()
        if "sys" not in self._namespace:
            self._namespace["sys"] = sys
        # Expose last command exit code (updated after each command/pipeline)
        self._namespace["last_exit_code"] = self._last_exit_code
        if self._shell_helper is not None:
            self._namespace["shell"] = self._shell_helper
        return self._namespace

    def _refresh_env_in_namespace(self) -> None:
        """Keep environment-injected namespace names in sync with os.environ.

        Mutations made through Python (``os.environ["X"] = "v"``) become
        visible to ``$X`` on the next refresh; names removed from the
        environment leave the namespace. A name Python has reassigned is
        never overwritten by the environment (a Python assignment wins),
        and shell-managed names are never injected — environment variables
        must not shadow builtins or shell state (e.g. an env var named
        "cd" or "last_exit_code").
        """
        for k in list(self._env_injected):
            new = os.environ.get(k)
            injected = self._env_injected[k]
            if new is None:
                del self._env_injected[k]
                if self._namespace.get(k) == injected:
                    self._namespace.pop(k, None)
            elif new != injected:
                if self._namespace.get(k) == injected:
                    self._namespace[k] = new
                self._env_injected[k] = new
        for k, v in os.environ.items():
            if (
                k not in self._env_injected
                and k not in self._namespace
                and k not in _SHELL_MANAGED_NAMESPACE
            ):
                self._namespace[k] = v
                self._env_injected[k] = v

    def _set_exit_code(self, code: int) -> None:
        self._last_exit_code = code
        self._namespace["last_exit_code"] = code

    def get_prompt(self) -> str:
        """Return the current REPL prompt string with placeholders expanded.

        The shell always writes this prompt itself before reading input,
        so paths (cwd, base) use normal space and display correctly.
        """
        try:
            cwd = os.getcwd()
            base = os.path.basename(cwd)
            if base == os.path.sep or not base:
                base = cwd
        except OSError:
            cwd = ""
            base = ""
        cwd_display = cwd
        base_display = base
        user = os.environ.get("USER") or os.environ.get("USERNAME") or ""
        hostname = socket.gethostname() if socket else ""
        time_str = datetime.now().strftime("%H:%M:%S")
        exit_str = str(self._last_exit_code)
        jobs_str = str(len(self._jobs))
        if self._prompt is not None:
            s = self._prompt.replace("{cwd}", cwd_display).replace("{base}", base_display)
            s = s.replace("{user}", user).replace("{hostname}", hostname)
            s = s.replace("{time}", time_str).replace("{exit}", exit_str).replace("{jobs}", jobs_str)
            return s
        return f"[{base_display}] >>> "

    def get_jobs(self) -> list[dict[str, Any]]:
        """Return a snapshot of the job list for programmatic use.

        Each entry is a dict with: id (int), cmd (str), status ('running'|'stopped'|'done'), pid (int or None).
        Does not expose internal process objects.
        """
        result = []
        for j in self._jobs:
            procs = j.get("procs", [])
            pid = procs[0].pid if procs else None
            result.append({
                "id": j["id"],
                "cmd": j.get("cmd", ""),
                "status": _job_status(procs, pid, j),
                "pid": pid,
            })
        return result

    def _prune_finished_jobs(self) -> None:
        """Drop finished background jobs, announcing each once (bash-style).

        The notice goes to stderr so it never pollutes captured output.
        Called at the start of every Shell._eval.
        """
        if not self._jobs:
            return
        remaining: list[dict[str, Any]] = []
        for j in self._jobs:
            procs = j.get("procs", [])
            if procs and all(p.poll() is not None for p in procs):
                # A pipeline's status is its last stage's (bash); bash
                # distinguishes Done, Exit N, and death by signal.
                state = _finished_state(_job_returncode(j))
                print(
                    f"[{j['id']}]  {state}                    {j.get('cmd', '')}",
                    file=sys.stderr,
                )
                continue
            remaining.append(j)
        if len(remaining) != len(self._jobs):
            self._jobs = remaining

    def run_python(self, source: str, original_line: str) -> Any:
        """Execute Python source in the shell namespace.

        Args:
            source: Python code (may differ from original_line after normalization).
            original_line: Original line used for bare-name call (e.g. pwd → pwd()).

        Returns:
            Evaluated value for a single expression; None for statements.
        """
        ns = self._get_namespace()
        # An interactive shell never stops itself on Ctrl-Z (bash), not even
        # while it runs Python code.
        _ensure_shell_ignores_tstp()
        try:
            tree = ast.parse(source)
        except SyntaxError as e:
            self._set_exit_code(1)
            raise SyntaxError(f"Invalid Python: {e}") from e

        # A successful Python line is a successful command ($?=0) — unless
        # the code itself changed the exit code (run()/run_capture() record
        # theirs via the set_exit_code callback); those must not be clobbered.
        code_before = self._last_exit_code
        try:
            if _is_expression_statement(tree):
                tree = ast.parse(original_line.strip(), mode="eval")
                value = eval(compile(tree, "<pyshell>", "eval"), ns)
                # Bare name that is callable → call it (e.g. pwd → pwd())
                if callable(value) and _is_bare_name(tree):
                    value = value()
                if self._last_exit_code == code_before:
                    self._set_exit_code(0)
                return value
            # Statement(s)
            exec(compile(tree, "<pyshell>", "exec"), ns)
            if self._last_exit_code == code_before:
                self._set_exit_code(0)
            return None
        except SystemExit:
            raise
        except KeyboardInterrupt:
            self._set_exit_code(130)
            raise
        except BaseException:
            # A Python error is a failed command: record it so $? and the
            # prompt's {exit} stay truthful, then let the caller report it.
            self._set_exit_code(1)
            raise

    def _run_python_pipeline_stage(
        self,
        source: str,
        stdin_text: str | None,
        stdin_file: Any = None,
    ) -> str:
        """Run a Python pipeline stage; return captured stdout for the next stage.

        A reader thread drains the output pipe while the stage runs, so large
        output cannot deadlock; the thread owns and closes the read end on
        every path (including SystemExit and stage errors). An explicit
        ``<`` redirect (``stdin_file``, from _apply_redirects) beats piped
        ``stdin_text``, as in bash; the caller owns stdin_file and closes it.

        Args:
            source: Python source for the stage.
            stdin_text: Piped input from the previous stage, or None.
            stdin_file: Open text-mode stream for a ``<`` redirect, or None.
        """
        enc = getattr(sys.stdout, "encoding", None) or "utf-8"
        rfd, wfd = os.pipe()
        out_buf = open(wfd, "w", encoding=enc)  # noqa: SIM115
        old_stdin = sys.stdin
        old_stdout = sys.stdout
        chunks: list[str] = []
        new_stdin: Any = None

        def drain() -> None:
            try:
                with os.fdopen(rfd, "r", encoding=enc) as inf:
                    chunks.append(inf.read())
            except OSError:  # pragma: no cover - defensive
                pass

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        if stdin_file is not None:
            # An explicit `<` beats piped input (bash wires the stage's stdin
            # to the redirect target). _apply_redirects opens text-mode
            # streams, so the assignment is direct; the caller owns the file
            # (it closes stdin_file), so new_stdin stays None here.
            sys.stdin = stdin_file
        elif stdin_text is not None:
            new_stdin = io.TextIOWrapper(
                io.BytesIO(stdin_text.encode(enc)), encoding=enc
            )
            sys.stdin = new_stdin
        sys.stdout = out_buf
        failed = False
        try:
            try:
                result = self.run_python(source, source)
                if isinstance(result, str) and result:
                    # A string value IS pipe data: pass it through verbatim
                    # (no added newline) so `sys.stdin.read() < f | wc -c`
                    # counts the file exactly.
                    out_buf.write(result)
                elif result is not None and result != "":
                    # Other values (numbers, objects) get the REPL's echo
                    # treatment: `x | cat` must carry them into the pipe
                    # instead of dropping them on the floor.
                    print(result)
            except SystemExit as e:
                # bash: `exit` inside a pipeline stage ends the stage (it
                # runs in a subshell), not the whole shell. Keep whatever
                # output was produced before the exit.
                self._set_exit_code(_system_exit_code(e))
            except Exception as e:
                print(f"Error: {e}", file=sys.stderr)
                self._set_exit_code(1)
                failed = True
        finally:
            out_buf.flush()
            out_buf.close()
            sys.stdout = old_stdout
            sys.stdin = old_stdin
            _close_stream(new_stdin)
            reader.join()
        return "" if failed else "".join(chunks)

    def run_command(
        self,
        argv: list[str],
        redirects: Redirects | None = None,
        background: bool = False,
    ) -> Any:
        """Run a single command, with shell-side assignment (bash convenience).

        A leading word matching ``NAME=...`` is an assignment, never a command
        name. Python-first: lines that parse as Python never reach here
        (``_wants_python`` owns them), so a bare ``X=abc`` stays Python; what
        arrives is the convenience form — ``x=$(cmd)``, ``X=$Y``, ``FOO=bar
        cmd``. Values are var/tilde-expanded, never globbed or word-split
        (bash rule).

        * Every word an assignment → bare assignment stored in the shared
          namespace (a shell variable: ``$VAR`` expansion and Python see it;
          the environment only when the name is already exported, else after
          ``export`` — bash; see _assign_shell_variable). Redirects still apply and
          ``$?`` is 0, or the substitution status the shell passed in
          ``_subst_status`` (``x=$(false)`` → 1; ``X=$Y > f`` creates/truncates f).
        * Assignments before a command → per-command environment prefixes that
          join only that command's environment and do not persist.
        * Assignment to a shell-managed name (``sys``, ``shell``,
          ``last_exit_code``) is refused: report on stderr, exit 1.

        Args and return value: as for _run_command_impl (same contract).
        """
        # Status of the command substitutions on this command's line (set by
        # the shell just before the call); consumed here, once.
        subst_status = getattr(self, "_subst_status", None)
        self._subst_status = None
        env = self._get_namespace()
        assigns, rest = _split_assignments(argv, env)
        for name, _value in assigns:
            if name in _SHELL_MANAGED_NAMESPACE:
                print(
                    f"pyshell: cannot assign to shell-managed name: {name}",
                    file=sys.stderr,
                )
                self._set_exit_code(1)
                return None
        if rest and str(rest[0]) == "export":
            # export's NAME=value operands are assignments (bash: expanded
            # like one — tilde after = and :, never globbed or split).
            # Prefix assignments before it persist (special builtin).
            for name, value in assigns:
                self._assign_shell_variable(name, value)
            words: list[Any] = [_literal_word("export")]
            for item in rest[1:]:
                if _is_assignment_word(item):
                    name = str(item).partition("=")[0]
                    value = expand_assignment_value(item, env, offset=len(name) + 1)
                    words.append(_literal_word(f"{name}={value}"))
                else:
                    words.extend(_literal_word(x) for x in expand_command_argv([item], env))
            return self._run_command_impl(words, redirects, background)
        # Expand the command words and redirect targets now — before any
        # prefix assignment touches the environment (bash: `FOO=bar echo
        # $FOO` expands the old $FOO) — and hand them on as literal words.
        expanded = expand_command_argv(rest, env)
        literal_redirects = [
            (op, None if path is None else _literal_word(expand_redirect_path(path, env) or ""))
            for op, path in (redirects or [])
        ]
        if not expanded:
            # No command: bare assignment(s), or every word expanded to
            # nothing (`$UNSET`, `$(true)`). Assignments become shell
            # variables; a bare redirect still applies; $? is the last
            # substitution's status, else 0 (bash: `x=$(false)` → 1).
            for name, value in assigns:
                self._assign_shell_variable(name, value)
            result = self._run_command_impl([], literal_redirects, background)
            if self._last_exit_code == 0 and subst_status is not None:
                self._set_exit_code(subst_status)
            return result
        literal_argv = [_literal_word(x) for x in expanded]
        if not assigns:
            return self._run_command_impl(literal_argv, literal_redirects, background)
        # Prefix form: the assignments join the command's environment for its
        # duration and do not persist (bash). Every spawn path builds its env
        # from os.environ at spawn time (subprocess_env()), and children copy
        # it then — so a temporary os.environ update covers foreground,
        # background, job control, and builtins alike.
        saved = {name: os.environ.get(name) for name, _value in assigns}
        try:
            for name, value in assigns:
                os.environ[name] = value
            return self._run_command_impl(literal_argv, literal_redirects, background)
        finally:
            for name, old in saved.items():
                if old is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = old

    def _assign_shell_variable(self, name: str, value: str) -> None:
        """Store a shell-side assignment in the shared namespace.

        bash rule: assigning to a name that is already exported updates the
        environment too (``PATH=$PATH:~/bin`` reaches commands and children);
        an unexported name stays a shell variable until ``export``.
        """
        self._namespace[name] = value
        if name in os.environ:
            os.environ[name] = value
            self._env_injected[name] = value

    def _run_export(self, args: list[str]) -> str | None:
        """The ``export`` builtin: promote shell variables into the environment.

        ``export NAME=value`` sets and exports; ``export NAME`` exports an
        existing shell variable; ``export -n NAME`` removes NAME from the
        environment (keeping the shell variable); ``export`` / ``export -p``
        lists the environment bash-style (``declare -x NAME="value"``).
        Arguments arrive fully expanded (run_command expands NAME=value
        operands like assignments). Invalid names report and exit 1.
        """
        unexport = False
        listing = False
        names: list[str] = []
        for a in args:
            if a in ("-n", "-p") and not names:
                unexport = unexport or a == "-n"
                listing = listing or a == "-p"
            elif a == "--" and not names:
                continue
            else:
                names.append(a)
        status = 0
        for a in names:
            name, eq, value = a.partition("=")
            if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
                print(f"pyshell: export: `{a}': not a valid identifier", file=sys.stderr)
                status = 1
                continue
            if name in _SHELL_MANAGED_NAMESPACE:
                print(f"pyshell: export: cannot export shell-managed name: {name}", file=sys.stderr)
                status = 1
                continue
            if unexport:
                os.environ.pop(name, None)
                self._env_injected.pop(name, None)
                if eq:
                    self._namespace[name] = value
                continue
            if eq:
                self._namespace[name] = value
            elif name in self._namespace:
                current = self._namespace[name]
                if not isinstance(current, (str, int, float)) or isinstance(current, bool):
                    print(
                        f"pyshell: export: {name}: not a string value "
                        f"({type(current).__name__}); assign a string first",
                        file=sys.stderr,
                    )
                    status = 1
                    continue
                value = str(current)
            else:
                continue  # bash marks an unset name for export; nothing to do
            os.environ[name] = value
            self._env_injected[name] = value
        self._set_exit_code(status)
        if names and not listing:
            return None
        lines = []
        for k in sorted(os.environ):
            v = os.environ[k].replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f'declare -x {k}="{v}"')
        return "\n".join(lines)

    def _run_command_impl(
        self,
        argv: list[str],
        redirects: Redirects | None = None,
        background: bool = False,
    ) -> Any:
        """Run a single command (builtin or external).

        Args:
            argv: Command and args (after parse_redirects); will be expanded.
                Entries may be tokenizer Words carrying quote context, which
                expansion honors (single-quoted words stay literal).
            redirects: Optional list of (op, path); applied before execution.
                Builtins honor them too (bash: `pwd > f` writes f) — their
                output is routed to the redirect targets.
            background: If True, run in background and add to jobs.

        Returns:
            Output string for some builtins (e.g. pwd, dirs) when there is
            no stdout redirect; None otherwise.
        """
        # Python's stdout is block-buffered when it is a pipe or file while
        # subprocesses write to the fd directly — flush first so output order
        # matches the order of the lines (bash order).
        sys.stdout.flush()
        _ensure_shell_ignores_tstp()
        redirects = redirects or []
        if argv:
            env = self._get_namespace()
            argv = expand_command_argv(argv, env)
            redirects = [(op, expand_redirect_path(path, env)) for op, path in redirects]
            # Every word may expand to nothing (bash: `$UNSET` alone runs no
            # command, status 0); the redirects still apply below.
            expanded = True
        else:
            expanded = False
        if not argv:
            # A bare redirect with no command still applies (bash: `> f`
            # creates or truncates f; `< f` fails when f is unreadable).
            if redirects:
                if not expanded:
                    env = self._get_namespace()
                    redirects = [(op, expand_redirect_path(path, env)) for op, path in redirects]
                try:
                    stdout_f, stderr_f, stdin_f, _ = _apply_redirects(redirects)
                except OSError as e:
                    _report_redirect_error(e)
                    self._set_exit_code(1)
                    return None
                for f in (stdout_f, stderr_f, stdin_f):
                    if f is not None:
                        try:
                            f.close()
                        except OSError:
                            pass
            self._set_exit_code(0)
            return None
        name, args = argv[0], argv[1:]

        if os.name == "nt" and name in ("cat", "echo"):
            try:
                if name == "cat":
                    out, rc = run_cat(argv)
                else:
                    out, rc = run_echo(argv), 0
            except OSError as e:
                print(f"pyshell: {name}: {e}", file=sys.stderr)
                self._set_exit_code(1)
                return None
            try:
                stdout_f, stderr_f, stdin_f, _ = _apply_redirects(redirects)
            except OSError as e:
                _report_redirect_error(e)
                self._set_exit_code(1)
                return None
            try:
                if stdout_f is not None and stdout_f != sys.stdout:
                    stdout_f.write(out)
                else:
                    self._set_exit_code(rc)
                    return out
            finally:
                if stdout_f is not None and stdout_f != sys.stdout:
                    stdout_f.close()
                if stderr_f is not None and stderr_f != sys.stderr:
                    stderr_f.close()
                if stdin_f is not None and stdin_f != sys.stdin:
                    stdin_f.close()
            self._set_exit_code(rc)
            return None
        if os.name == "nt" and name in ("ls", "dir"):
            try:
                out, rc = run_ls_dir(argv)
            except OSError as e:
                print(f"pyshell: {name}: {e}", file=sys.stderr)
                self._set_exit_code(1)
                return None
            try:
                stdout_f, stderr_f, stdin_f, _ = _apply_redirects(redirects)
            except OSError as e:
                _report_redirect_error(e)
                self._set_exit_code(1)
                return None
            try:
                if stdout_f is not None and stdout_f != sys.stdout:
                    stdout_f.write(out)
                    if not out.endswith("\n"):
                        stdout_f.write("\n")
                else:
                    self._set_exit_code(rc)
                    return out
            finally:
                if stdout_f is not None and stdout_f != sys.stdout:
                    stdout_f.close()
                if stderr_f is not None and stderr_f != sys.stderr:
                    stderr_f.close()
                if stdin_f is not None and stdin_f != sys.stdin:
                    stdin_f.close()
            self._set_exit_code(rc)
            return None
        # Windows ls/dir/cat/echo builtins wire their own redirects inline
        # (above); every other builtin runs through redirect-aware dispatch,
        # so its output honors the command's redirects (bash: `pwd > f`
        # writes f). `history` without a history callback falls through to
        # external resolution (there is nothing to list), and `env` with
        # operands falls through to the external env (bash: `env FOO=1 cmd`
        # runs cmd — the builtin only handles bare `env`).
        if (name in BUILTIN_NAMES or name == ".") and not (
            name == "history" and self._history_callback is None
        ) and not (name == "env" and args):
            if background:
                # bash runs a backgrounded builtin in a forked subshell:
                # `exit &` ends only that subshell, never this shell. We run
                # the builtin synchronously (no fork); contain SystemExit so
                # the shell survives and $? stays 0 (the launch "succeeded").
                try:
                    return self._run_builtin_with_redirects(name, argv, args, redirects)
                except SystemExit:
                    self._set_exit_code(0)
                    return None
            return self._run_builtin_with_redirects(name, argv, args, redirects)
        typed_argv = list(argv)
        argv = resolve_command_argv(argv)
        if argv is None:
            self._set_exit_code(_report_unresolved(name))
            return None
        try:
            stdout_f, stderr_f, stdin_f, stderr_to_stdout, stderr_to_orig = _open_redirects(
                redirects
            )
        except OSError as e:
            _report_redirect_error(e)
            self._set_exit_code(1)
            return None
        # `2>&1 > f`: stderr goes to the shell's stdout as it was before the
        # stdout redirect. With no fd to hand the child (a capture buffer),
        # collect it through a pipe and write it there.
        err_to_stdout_text = False
        if stderr_to_orig:
            if _has_fileno(sys.stdout):
                try:
                    stderr_f = _orig_stdout_dup()
                except OSError:
                    stderr_f = None
            else:
                err_to_stdout_text = True
        try:
            if background:
                # Background job: on Unix, keep in same session but its own process
                # group (_process_group_kwargs — native process_group on 3.11+,
                # preexec_fn only as the 3.10 fallback) so fg/bg and signals work.
                # On Windows, CREATE_NEW_PROCESS_GROUP isolates the job from
                # the console's Ctrl+C events (start_new_session is
                # POSIX-only and silently ignored there).
                # Output goes where the shell's would (bash prints background
                # output on the terminal); only a fileno-less capture pipe
                # degrades to discard, like _run_pipeline_background.
                if stdout_f is not None:
                    bg_stdout: Any = stdout_f
                elif _has_fileno(sys.stdout):
                    bg_stdout = sys.stdout
                else:
                    bg_stdout = subprocess.DEVNULL
                popen_kwargs: dict[str, Any] = {
                    "shell": False,
                    "env": subprocess_env(),
                    "stdout": bg_stdout,
                    "stderr": (
                        subprocess.STDOUT if stderr_to_stdout
                        else subprocess.DEVNULL if err_to_stdout_text
                        else stderr_f
                    ),
                    "stdin": stdin_f or subprocess.DEVNULL,
                    "text": True,
                }
                if os.name != "nt":
                    popen_kwargs.update(_process_group_kwargs(None))
                else:
                    popen_kwargs["creationflags"] = (
                        subprocess.CREATE_NEW_PROCESS_GROUP
                    )
                try:
                    proc = _spawn(subprocess.Popen, argv, **popen_kwargs)
                except OSError as e:
                    self._set_exit_code(_report_spawn_error(name, argv[0], e))
                    return None
                job_id = _next_free_job_id(self._jobs)
                job = {
                    "id": job_id,
                    "procs": [proc],
                    "cmd": _command_text(typed_argv, redirects),
                }
                if os.name != "nt":
                    job["pgid"] = proc.pid
                self._jobs.append(job)
                # bash prints job notices on stderr so they never pollute
                # captured stdout ($(cmd &) stays empty).
                print(f"[{job_id}] {proc.pid}", file=sys.stderr)
                self._set_exit_code(0)
                return None
            out_target = stdout_f or sys.stdout
            err_target = stderr_f if not stderr_to_stdout else sys.stderr
            use_pipe_stdout = stdout_f is None and not _has_fileno(sys.stdout)
            use_pipe_stderr = err_to_stdout_text or (
                not stderr_to_stdout
                and (stderr_f is None and not _has_fileno(sys.stderr))
            )
            if (
                _job_control_available()
                and not use_pipe_stdout
                and not use_pipe_stderr
            ):
                _ensure_shell_ignores_tstp()
                _run_foreground_with_job_control(
                    argv,
                    stdout_f,
                    stderr_f,
                    stdin_f,
                    stderr_to_stdout,
                    self._set_exit_code,
                    self._jobs,
                    0,
                    cmd_text=_command_text(typed_argv, redirects),
                    display_name=name,
                )
                return None
            try:
                try:
                    proc = _spawn(
                        subprocess.run,
                        argv,
                        shell=False,
                        env=subprocess_env(),
                        stdout=subprocess.PIPE if use_pipe_stdout else out_target,
                        stderr=subprocess.STDOUT if stderr_to_stdout else (
                            subprocess.PIPE if use_pipe_stderr else err_target
                        ),
                        stdin=stdin_f or _safe_stdin(),
                        text=True,
                    )
                except OSError as e:
                    self._set_exit_code(_report_spawn_error(name, argv[0], e))
                    return None
                if use_pipe_stdout and proc.stdout:
                    sys.stdout.write(proc.stdout)
                if use_pipe_stderr and proc.stderr:
                    (sys.stdout if err_to_stdout_text else sys.stderr).write(proc.stderr)
                self._set_exit_code(_exit_from_returncode(proc.returncode))
            except KeyboardInterrupt:
                self._set_exit_code(130)
                raise
        finally:
            if stdout_f is not None and stdout_f != sys.stdout:
                stdout_f.close()
            if stderr_f is not None and stderr_f != sys.stderr:
                stderr_f.close()
            if stdin_f is not None and stdin_f != sys.stdin:
                stdin_f.close()
        return None

    def _run_builtin_with_redirects(
        self, name: str, argv: list[str], args: list[str], redirects: Redirects
    ) -> Any:
        """Run a builtin with its redirects honored (bash: `pwd > f` writes f).

        Opens the redirect targets and points sys.stdout / sys.stderr /
        sys.stdin at them for the duration of the builtin, then restores and
        closes them. Output the builtin *returns* (pwd, dirs, `cd -`) is
        written to a stdout redirect target (newline-terminated like print);
        with no stdout redirect it is returned to the caller for printing,
        preserving the existing contract.

        Args:
            name: Builtin command name.
            argv: Full command vector (name + args), already expanded.
            args: argv[1:], already expanded.
            redirects: Expanded (op, target) redirect list.

        Returns:
            The builtin's output string when it returns output and there is
            no stdout redirect; None otherwise.
        """
        try:
            stdout_f, stderr_f, stdin_f, stderr_to_stdout, stderr_to_orig = _open_redirects(
                redirects
            )
        except OSError as e:
            _report_redirect_error(e)
            self._set_exit_code(1)
            return None
        old_stdout, old_stderr, old_stdin = sys.stdout, sys.stderr, sys.stdin
        if stdout_f is not None:
            sys.stdout = stdout_f
        if stderr_to_stdout:
            sys.stderr = stdout_f if stdout_f is not None else old_stdout
        elif stderr_to_orig:
            # `2>&1 > f`: stderr goes where stdout pointed before the
            # redirect — the terminal, a capture, or a pipeline stage's pipe.
            sys.stderr = old_stdout
        elif stderr_f is not None:
            sys.stderr = stderr_f
        if stdin_f is not None:
            sys.stdin = stdin_f
        try:
            result = self._run_builtin_dispatch(name, argv, args)
            if isinstance(result, str) and stdout_f is not None:
                try:
                    stdout_f.write(result if result.endswith("\n") else result + "\n")
                except OSError:
                    pass
                result = None
        finally:
            sys.stdout, sys.stderr, sys.stdin = old_stdout, old_stderr, old_stdin
            for f in (stdout_f, stderr_f, stdin_f):
                _close_stream(f)
        return result

    def _chdir_or_report(self, builtin: str, path: str) -> bool:
        """chdir for pushd/popd; on failure report bash-style and set $?=1.

        Returns True when the directory changed.
        """
        try:
            os.chdir(path)
        except OSError as e:
            print(f"pyshell: {builtin}: {path}: {e.strerror or e}", file=sys.stderr)
            self._set_exit_code(1)
            return False
        return True

    def _run_builtin_dispatch(self, name: str, argv: list[str], args: list[str]) -> Any:
        """Run one builtin's handler; return its output string or None.

        Handlers print to sys.stdout/sys.stderr and set the exit code
        themselves; output-producing builtins (pwd, dirs, `cd -`) return a
        string for the caller to route or print. `exit` raises SystemExit,
        which propagates to the caller. Only gated names reach here (see
        run_command): BUILTIN_NAMES, ".", and history-with-callback.

        Args:
            name: Builtin command name.
            argv: Full command vector (name + args), already expanded.
            args: argv[1:], already expanded.

        Returns:
            Output string (the caller prints or routes it), or None.
        """
        if name == "export":
            return self._run_export(args)
        if name == "type":
            if not args:
                print("type: missing argument", file=sys.stderr)
                self._set_exit_code(1)
                return None
            any_fail = False
            for n in args:
                if n in self._aliases:
                    print(f"{n} is aliased to `{self._aliases[n]}'")
                elif n in BUILTIN_NAMES or n == ".":
                    print(f"{n} is a shell builtin")
                else:
                    path = lookup_command(n)
                    if path:
                        print(f"{n} is {path}")
                    else:
                        print(f"type: {n}: not found", file=sys.stderr)
                        any_fail = True
            self._set_exit_code(1 if any_fail else 0)
            return None
        if name == "which":
            if not args:
                print("which: missing argument", file=sys.stderr)
                self._set_exit_code(1)
                return None
            any_fail = False
            for n in args:
                if n in self._aliases:
                    print(f"{n}: aliased to {self._aliases[n]}")
                elif n in BUILTIN_NAMES or n == ".":
                    # which typically doesn't print for builtins; we do for consistency
                    print(f"{n}: shell builtin")
                else:
                    path = lookup_command(n)
                    if path:
                        print(path)
                    else:
                        any_fail = True
            self._set_exit_code(1 if any_fail else 0)
            return None
        if name == "true":
            self._set_exit_code(0)
            return None
        if name == "false":
            self._set_exit_code(1)
            return None
        if name == "mkdir":
            ok = run_mkdir(argv)
            self._set_exit_code(0 if ok else 1)
            return None
        if name == "history" and self._history_callback is not None:
            for line in self._history_callback():
                print(line)
            self._set_exit_code(0)
            return None
        if name == "alias":
            if not args:
                for k, v in sorted(self._aliases.items()):
                    print(f"{k}={v}")
            elif all("=" in a for a in args):
                # Several definitions: alias a=1 b=2 defines both (bash).
                for a in args:
                    n, v = a.split("=", 1)
                    self._aliases[n.strip()] = v.strip()
            elif any("=" in a for a in args):
                # Definition whose value contains spaces keeps the joined
                # form: alias ll=ls -la defines ll="ls -la".
                rest = " ".join(args)
                n, v = rest.split("=", 1)
                self._aliases[n.strip()] = v.strip()
            else:
                # Query form: alias name [name...] prints each definition;
                # a missing name exits 1 (bash), like help with a bad topic.
                missing = False
                for a in args:
                    v = self._aliases.get(a)
                    if v is None:
                        missing = True
                    else:
                        print(f"{a}={v}")
                self._set_exit_code(1 if missing else 0)
                return None
            self._set_exit_code(0)
            return None
        if name == "unalias":
            for a in args:
                self._aliases.pop(a, None)
            self._set_exit_code(0)
            return None
        if name == "jobs":
            _run_builtin_jobs(self._jobs)
            self._set_exit_code(0)
            return None
        if name == "fg":
            return _run_builtin_fg(self._jobs, self._set_exit_code, args[0] if args else None)
        if name == "bg":
            result = _run_builtin_bg(self._jobs, args[0] if args else None)
            if result == "ok":
                self._set_exit_code(0)
            else:
                if result == "no_job":
                    print("pyshell: bg: no current job", file=sys.stderr)
                else:
                    print("pyshell: bg: job not stopped", file=sys.stderr)
                self._set_exit_code(1)
            return None
        if name == "kill":
            return _run_builtin_kill(args or [], self._jobs, self._set_exit_code)
        if name == "prompt":
            self.set_prompt(" ".join(args) if args else None)
            self._set_exit_code(0)
            return None
        if name == "pushd":
            cwd = os.getcwd()
            if args:
                # Args arrive already expanded (run_command expanded them
                # once, quote-aware); re-expanding here would mangle a
                # single-quoted '$' or glob character in the path.
                path = os.path.expanduser(" ".join(args))
                # chdir first: the stack and OLDPWD change only once it
                # succeeded (bash leaves both alone on failure).
                if not self._chdir_or_report("pushd", path):
                    return None
                self._dir_stack.append(cwd)
                os.environ["OLDPWD"] = cwd  # bash: pushd updates OLDPWD too
                update_pwd_env()
            else:
                if not self._dir_stack:
                    print("pyshell: pushd: no other directory", file=sys.stderr)
                    self._set_exit_code(1)
                    return None
                target = self._dir_stack[-1]
                if not self._chdir_or_report("pushd", target):
                    return None
                self._dir_stack[-1] = cwd
                os.environ["OLDPWD"] = cwd
                update_pwd_env()
            self._set_exit_code(0)
            return None
        if name == "popd":
            if not self._dir_stack:
                print("pyshell: popd: directory stack empty", file=sys.stderr)
                self._set_exit_code(1)
                return None
            cwd = os.getcwd()
            if not self._chdir_or_report("popd", self._dir_stack[-1]):
                return None  # bash keeps the entry when the cd fails
            self._dir_stack.pop()
            os.environ["OLDPWD"] = cwd
            update_pwd_env()
            self._set_exit_code(0)
            return None
        if name == "dirs":
            parts = [os.getcwd()] + list(reversed(self._dir_stack))
            self._set_exit_code(0)
            return " ".join(parts)
        if name in ("source", "."):
            if not args:
                print("pyshell: source: missing file operand", file=sys.stderr)
                self._set_exit_code(1)
                return None
            if self._source_callback is None:
                print("pyshell: source: not available", file=sys.stderr)
                self._set_exit_code(1)
                return None
            path = args[0]
            try:
                # The callback (_run_file_in_current_shell) reports each
                # failing line once and continues (bash: source runs on
                # past a failing command), and sets $? per line — so a
                # success here must NOT clobber the last line's exit code.
                # Extra operands become the file's sys.argv[1:] (bash: $1…).
                if len(args) > 1:
                    self._source_callback(path, list(args[1:]))
                else:
                    self._source_callback(path)
            except SystemExit:
                raise
            except Exception as e:
                # Only file-read failures reach here; the callback already
                # reported per-line errors.
                print(f"pyshell: source: {e}", file=sys.stderr)
                self._set_exit_code(1)
            return None
        try:
            result = run_builtin_command(name, args)
        except SystemExit:
            raise
        except OSError as e:
            # Builtin failures (cd to a missing directory, …) are shell
            # errors, not Python exceptions: report bash-style and set $?.
            detail = f"{e.filename}: " if e.filename else ""
            print(f"pyshell: {name}: {detail}{e.strerror or e}", file=sys.stderr)
            self._set_exit_code(1)
            return None
        if isinstance(result, int) and not isinstance(result, bool):
            # run_builtin_command's contract: an int return is the exit
            # code itself (e.g. `cd -` without OLDPWD → 2, matching bash),
            # not output to print.
            self._set_exit_code(result)
            return None
        if result is not None:
            self._set_exit_code(0)
            if result != "":
                return result
            return None

        # Defensive: gated names are always handled above; an unknown
        # name still reports and sets $? like an external miss would.
        self._set_exit_code(127)
        print(f"pyshell: command not found: {name}", file=sys.stderr)
        return None

    def _stage_is_builtin(self, argv: list[str], env: dict) -> bool:
        """True if a pipeline stage needs in-process builtin execution.

        Mirrors run_command's builtin gate: quote-aware expansion (once),
        BUILTIN_NAMES or ".", `history` without a history callback and `env`
        with operands falling through to external resolution. `true`/`false`
        are excluded — _run_pipeline_background handles them as no-op stages
        inline.

        Args:
            argv: The stage's raw argv (entries may be tokenizer Words).
            env: The current namespace (for expansion).

        Returns:
            True when the stage must run in-process rather than as a process.
        """
        with _quiet_stderr():  # classification only: no duplicate warnings
            expanded = expand_command_argv(list(argv), env)
        if not expanded:
            return False
        name = expanded[0]
        if name in ("true", "false"):
            return False
        return (name in BUILTIN_NAMES or name == ".") and not (
            name == "history" and self._history_callback is None
        ) and not (name == "env" and len(expanded) > 1)

    def _peek_stage_kind(
        self,
        segments: list,
        j: int,
        env: dict,
        segment_sources: list[str] | None,
        segment_python: list[bool] | None,
    ) -> str:
        """Classify segment j's kind without resolving it (chaining decision).

        Called from an *external* stage's iteration to decide whether that
        stage's stdout can be fd-chained into segment j. The expansion here
        is safe: an external stage cannot mutate the namespace or cwd before
        segment j's own (still lazy) expansion in the loop, so the peek sees
        the same state the loop will.

        Args:
            segments: All pipeline segments (raw argv lists).
            j: Index of the segment to classify.
            env: The current namespace (for expansion).
            segment_sources: Original segment text per stage, if given.
            segment_python: Caller's per-stage Python classification, if given.

        Returns:
            "empty", "python", "truefalse", "winbuiltin", "builtin", or
            "external". Resolution is deferred to the loop: an unresolvable
            name still counts as "external" (the producer chains to it, then
            it reports 127 and breaks, closing the pipe).
        """
        if j >= len(segments) or not segments[j]:
            return "empty"
        if segment_python is not None and j < len(segment_python):
            is_python = segment_python[j]
        else:
            seg_text = (
                segment_sources[j].strip()
                if segment_sources and j < len(segment_sources)
                else ""
            )
            is_python = bool(seg_text) and parse_line(seg_text)[0] == "python"
        if is_python:
            return "python"
        # Classification only: the stage's own expansion reports any
        # warnings once, so the peek's copies are swallowed.
        with _quiet_stderr():
            _assigns, stage_argv = _split_assignments(list(segments[j]), env)
            expanded = expand_command_argv(stage_argv, env)
        name = expanded[0] if expanded else ""
        if name in ("true", "false"):
            return "truefalse"
        if os.name == "nt" and name in ("cat", "echo", "ls", "dir"):
            return "winbuiltin"
        if name in BUILTIN_NAMES or name == ".":
            return "builtin"
        return "external"

    def run_pipeline(
        self,
        segments: list[list[str]],
        redirects: Redirects | None = None,
        background: bool = False,
        segment_sources: list[str] | None = None,
        segment_redirects: list[Redirects] | None = None,
        segment_python: list[bool] | None = None,
    ) -> Any:
        """Run a pipeline.

        Each stage applies its own redirects (``segment_redirects``). Legacy
        callers that pass a single ``redirects`` list keep the old wiring:
        stdin redirects feed the first stage, output redirects the last.
        Shell builtins run as stages too — their output is captured and fed
        to the next stage — and ``exit`` in a stage ends the stage, not the
        shell (bash subshell semantics). Consecutive external stages are
        launched up front and fd-chained with pipes (as the background path
        does), so a producer that only exits when consumed — ``yes | head``,
        ``tail -f /dev/null | cat`` — no longer deadlocks the shell; the
        pipeline's status is the last stage's, like bash. Background: an
        all-external pipeline runs as one job holding every stage process;
        pipelines containing Python stages — or builtin stages other than
        ``true``/``false`` no-ops — run in the foreground with a warning (no
        job-control handoff for them).

        Args:
            segments: List of argv lists (one per stage).
            redirects: Optional legacy redirect list (split stdin→first
                stage, output→last stage when ``segment_redirects`` is None).
            background: If True, run in background and add to jobs.
            segment_sources: Original segment text per stage (enables Python stages).
            segment_redirects: Per-stage redirect lists; when given,
                ``redirects`` is ignored.
            segment_python: Caller's per-stage Python classification — the
                shell passes its own dispatcher decision (``_wants_python``)
                so a stage runs exactly like the same line standalone (a bare
                namespace name is Python, not "command not found"). When
                absent, stages are classified with ``parse_line``.

        Returns:
            Last command output or None.
        """
        # Flush before any stage subprocess writes to the fd (see
        # run_command) so Python output and command output stay in order.
        sys.stdout.flush()
        redirects = redirects or []
        if not segments:
            self._set_exit_code(0)
            return None
        if len(segments) == 1:
            return self.run_command(segments[0], redirects=redirects, background=background)
        env = self._get_namespace()
        if background:
            if segment_python is not None and len(segment_python) >= len(segments):
                has_python_stage = any(segment_python)
            else:
                seg_texts = [
                    (segment_sources[i].strip() if segment_sources and i < len(segment_sources) else "")
                    for i in range(len(segments))
                ]
                has_python_stage = any(t and parse_line(t)[0] == "python" for t in seg_texts)
            if has_python_stage:
                print(
                    "pyshell: warning: background pipelines with Python stages run in the foreground",
                    file=sys.stderr,
                )
            elif any(self._stage_is_builtin(seg, env) for seg in segments):
                # Builtin stages need in-process execution; the background
                # path spawns processes and would mis-resolve them (127, or
                # an unrelated external program that happens to share the
                # name — /bin/pwd on macOS). Run in the foreground with a
                # warning, like Python stages. true/false are no-ops the
                # background path handles inline, so they don't count.
                print(
                    "pyshell: warning: background pipelines with builtin stages run in the foreground",
                    file=sys.stderr,
                )
            else:
                return self._run_pipeline_background(
                    segments,
                    redirects,
                    segment_redirects=segment_redirects,
                    cmd_text=_pipeline_text(segments, segment_sources),
                )
        stage_redirects = _normalize_stage_redirects(segments, redirects, segment_redirects)
        cmd_text = _pipeline_text(segments, segment_sources)
        capturing = _capturing_output()
        _ensure_shell_ignores_tstp()
        # Job control (bash): an all-external foreground pipeline runs in its
        # own process group holding the terminal, so Ctrl-Z stops the whole
        # pipeline as one job (never the shell) and Ctrl-C reaches every
        # stage. A pipeline with in-process (Python/builtin) stages stays in
        # the shell's group — those stages cannot be suspended.
        job_control = (
            os.name != "nt"
            and not capturing
            and _job_control_available()
            and all(
                self._peek_stage_kind(segments, j, env, segment_sources, segment_python)
                in ("external", "truefalse")
                for j in range(len(segments))
            )
        )
        tty_fd: int | None = sys.stdin.fileno() if job_control else None
        shell_pgrp = os.getpgrp() if job_control else 0
        group_pid: int | None = None
        handed_terminal = False
        job_procs: list[Any] = []  # job-control mode: every spawned stage
        last_proc: Any = None  # job-control mode: the last stage's process
        job_registered = False
        opened_streams: list[Any] = []
        # Foreground fd-chaining state: a stage whose stdout the next stage
        # consumes as a stream is launched (not communicated) and chained
        # pipe-to-pipe, like the background path. That is what lets a
        # producer that only exits when consumed (`yes`, `tail -f`) run in
        # the foreground: the consumer is already reading the pipe when the
        # producer writes. chain_stream is the open read end waiting to be
        # handed to the next stage; chain_proc its producer (reaped at end).
        chain_procs: list[Any] = []
        chain_stream: Any = None
        chain_proc: Any = None
        drain_threads: list[Any] = []
        try:
            last_stdout: str | None = None
            last_code = 0
            for i, argv in enumerate(segments):
                if not argv:
                    continue
                seg_text = (
                    segment_sources[i].strip()
                    if segment_sources and i < len(segment_sources)
                    else ""
                )
                is_last = i == len(segments) - 1
                stage_redir = list(stage_redirects[i]) if i < len(stage_redirects) else []
                if segment_python is not None and i < len(segment_python):
                    is_python_stage = segment_python[i]
                else:
                    is_python_stage = (
                        bool(seg_text) and parse_line(seg_text)[0] == "python"
                    )
                stage_assigns: list[tuple[str, str]] = []
                name = ""
                if not is_python_stage:
                    # Shell-side assignment (bash convenience): leading
                    # NAME=... words are a per-stage environment prefix, not a
                    # command. The builtin branch re-dispatches the raw
                    # segment through run_command, whose wrapper applies the
                    # same split; here it matters for classification and for
                    # the external spawn's env.
                    with _quiet_stderr() as expansion_warnings:
                        stage_assigns, argv = _split_assignments(argv, env)
                        argv = expand_command_argv(argv, env)
                    name = argv[0] if argv else ""
                is_builtin_stage = (
                    not is_python_stage
                    and bool(argv)
                    and (name in BUILTIN_NAMES or name == ".")
                    and name not in ("true", "false")
                    and not (os.name == "nt" and name in ("cat", "echo", "ls", "dir"))
                )
                if not is_python_stage and not is_builtin_stage:
                    # A builtin stage re-expands inside run_command (which
                    # reports its warnings); every other stage reports here.
                    warn_text = expansion_warnings.getvalue()
                    if warn_text:
                        sys.stderr.write(warn_text)
                if is_builtin_stage:
                    # Shell builtins run as pipeline stages too: bash runs
                    # every stage in a subshell with the pipe wired up. The
                    # builtin runs with stdout captured so its output feeds
                    # the next stage, and with the stage's OWN redirects
                    # (run_command applies them: `type x 2>/dev/null | cat`,
                    # `type x 2>&1 | wc -l`, `pwd > f | cat`). `exit` in a
                    # stage ends the stage, not the shell (SystemExit is
                    # contained here). The raw (pre-expansion) argv and
                    # redirects go to run_command, which expands them once.
                    buf = io.StringIO()
                    old_stdout = sys.stdout
                    old_stdin = sys.stdin
                    chain_in = chain_stream
                    chain_stream = None
                    chain_proc = None
                    if chain_in is None and last_stdout is not None and i > 0:
                        # Materialized output of an in-process stage: serve
                        # it on a real pipe, so an external fallthrough
                        # (`env X=1 cmd`) reads it instead of the terminal.
                        chain_in = _text_pipe_reader(last_stdout)
                    sys.stdout = buf
                    if chain_in is not None:
                        # Stream the producer's output into the builtin's
                        # stdin (an env-fallthrough subprocess inherits it via
                        # _safe_stdin). Closing the pipe after the dispatch
                        # SIGPIPEs the producer, so `yes | pwd` returns
                        # instead of hanging.
                        sys.stdin = chain_in
                    stage_exit: int | None = None
                    try:
                        ret = self.run_command(list(segments[i]), redirects=stage_redir)
                    except SystemExit as e:
                        stage_exit = _system_exit_code(e)
                        ret = None
                    finally:
                        sys.stdout = old_stdout
                        sys.stdin = old_stdin
                        if chain_in is not None:
                            _close_stream(chain_in)
                    text = buf.getvalue()
                    if isinstance(ret, str) and ret:
                        # Builtins that *return* output (pwd, dirs) behave as
                        # if they printed it: newline-terminated like any
                        # command's stdout, so `pwd | cat` matches bash.
                        text += ret if ret.endswith("\n") else ret + "\n"
                    last_stdout = text
                    last_code = stage_exit if stage_exit is not None else self._last_exit_code
                    if is_last and last_stdout:
                        try:
                            sys.stdout.write(last_stdout)
                            if hasattr(sys.stdout, "flush"):
                                sys.stdout.flush()
                        except OSError:
                            pass
                    continue
                try:
                    stage_redir = [(op, expand_redirect_path(path, env)) for op, path in stage_redir]
                    (
                        stdout_f, stderr_f, stdin_f, stderr_to_stdout, stderr_to_orig,
                    ) = _open_redirects(stage_redir)
                except OSError as e:
                    # bash: a stage whose redirect cannot open fails alone
                    # (status 1); the rest of the pipeline still runs, the
                    # next stage reading EOF.
                    _report_redirect_error(e)
                    _close_stream(chain_stream)
                    chain_stream = None
                    chain_proc = None
                    last_stdout = ""
                    last_code = 1
                    continue
                opened_streams.extend(f for f in (stdout_f, stderr_f, stdin_f) if f is not None)
                if is_python_stage:
                    # Stream precedence (bash): the stage's own `<` wins; else
                    # the fd chain from a deferred external stage; else the
                    # materialized prior output as text. The caller owns and
                    # closes whatever stdin it wires (_run_python_pipeline_stage).
                    if stdin_f is not None:
                        stream_in: Any = stdin_f
                        _close_stream(chain_stream)
                        chain_stream = None
                        chain_proc = None
                        stdin_text: str | None = None
                    elif chain_stream is not None:
                        stream_in = chain_stream
                        chain_stream = None
                        chain_proc = None
                        stdin_text = None
                    else:
                        stream_in = None
                        stdin_text = last_stdout if i > 0 else None
                    old_stderr = sys.stderr
                    if stderr_f is not None:
                        sys.stderr = stderr_f  # the stage's own `2> f`
                    try:
                        last_stdout = self._run_python_pipeline_stage(
                            seg_text,
                            stdin_text,
                            stream_in,
                        )
                    finally:
                        sys.stderr = old_stderr
                    _close_stream(stream_in)
                    last_code = self._last_exit_code
                    if stdout_f is not None:
                        # The stage's own redirect consumed its output.
                        try:
                            stdout_f.write(last_stdout or "")
                            if hasattr(stdout_f, "flush"):
                                stdout_f.flush()
                        except OSError:
                            pass
                        if not is_last:
                            last_stdout = ""  # nothing left for the next stage's pipe
                    elif (is_last or last_code != 0) and last_stdout:
                        try:
                            sys.stdout.write(last_stdout)
                            if hasattr(sys.stdout, "flush"):
                                sys.stdout.flush()
                        except OSError:
                            pass
                    if last_code != 0:
                        break
                    continue
                if not argv:
                    # All-assignment stage (or every word expanded to
                    # nothing): bash runs every stage in a subshell, so the
                    # variable dies with the stage — a silent no-op that
                    # keeps the chain unbroken.
                    _close_stream(chain_stream)
                    chain_stream = None
                    chain_proc = None
                    last_stdout = ""
                    last_code = 0
                    continue
                if name in ("true", "false"):
                    # Closing the chain pipe SIGPIPEs the producer, so
                    # `yes | true` returns instead of hanging; the deferred
                    # producer is reaped in the finally.
                    _close_stream(chain_stream)
                    chain_stream = None
                    chain_proc = None
                    last_stdout = ""
                    last_code = 0 if name == "true" else 1
                    continue
                if os.name == "nt" and name in ("cat", "echo", "ls", "dir"):
                    # Same builtins run_command uses on Windows.
                    if chain_stream is not None:
                        # In-process stage: materialize the deferred
                        # producer's output as a string first.
                        try:
                            prev_out, _prev_err = chain_proc.communicate()
                            last_stdout = prev_out or ""
                        except OSError:
                            last_stdout = ""
                        chain_stream = None
                        chain_proc = None
                    try:
                        if name == "cat":
                            if len(argv) > 1:
                                out, rc = run_cat(argv)  # explicit file args
                            elif last_stdout is not None:
                                out, rc = last_stdout, 0  # piped input, not sys.stdin
                            else:
                                out, rc = "", 0  # no prior stage: nothing to read
                        elif name == "echo":
                            out, rc = run_echo(argv), 0
                        else:
                            out, rc = run_ls_dir(argv)
                    except OSError as e:
                        print(f"pyshell: {name}: {e}", file=sys.stderr)
                        last_stdout = ""
                        last_code = 1
                        continue
                    last_stdout = out
                    last_code = rc
                    continue
                resolved = resolve_command_argv(argv)
                if resolved is None:
                    # bash: the stage fails alone (127, or 126 for a
                    # directory) and the rest of the pipeline still runs. A
                    # deferred producer's pipe is closed so it dies of
                    # SIGPIPE rather than blocking on a stage that never runs.
                    _close_stream(chain_stream)
                    chain_stream = None
                    chain_proc = None
                    last_stdout = ""
                    last_code = _report_unresolved(name)
                    continue
                is_first = i == 0
                out_target = stdout_f or sys.stdout
                use_pipe_for_last = is_last and not _has_fileno(out_target)
                # Decide before launching whether this stage's output can be
                # deferred: a non-last stage whose successor consumes it as a
                # stream (fd chain) is launched without communicating, so an
                # infinite producer never blocks the pipeline. The peek is
                # safe here — an external stage cannot mutate the namespace
                # or cwd before the next stage's own (still lazy) expansion.
                next_kind = (
                    "empty" if is_last
                    else self._peek_stage_kind(segments, i + 1, env, segment_sources, segment_python)
                )
                defer = (not is_last) and next_kind in _STREAM_CONSUMERS
                proc_stdin: Any = None
                chain_in = chain_stream
                if stdin_f is not None:
                    proc_stdin = stdin_f
                elif chain_in is not None:
                    proc_stdin = chain_in
                elif last_stdout is not None:
                    # Materialized prior output (in-process or communicated
                    # stage); an empty one is just EOF.
                    proc_stdin = subprocess.PIPE if (last_stdout or not job_control) else subprocess.DEVNULL
                else:
                    proc_stdin = subprocess.DEVNULL if (capturing and is_first) else _safe_stdin()
                to_close_after_spawn: list[Any] = []
                if not is_last and stdout_f is not None:
                    # A non-last stage's own redirect consumes its output;
                    # the pipe to the next stage carries nothing (bash).
                    proc_stdout: Any = stdout_f
                elif is_last and not use_pipe_for_last and capturing:
                    # Hand the child its own duplicate of the capture fd.
                    proc_stdout = open(
                        os.dup(out_target.fileno()), "w",
                        encoding=getattr(out_target, "encoding", None) or "utf-8",
                    )
                    to_close_after_spawn.append(proc_stdout)
                else:
                    proc_stdout = (
                        subprocess.PIPE
                        if (not is_last or use_pipe_for_last)
                        else out_target
                    )
                # stderr: the stage's own redirects win (bash: `2>/dev/null`,
                # `2>&1`, `2> f` work in any stage, captured or not); only
                # un-redirected stderr is collected when capturing.
                err_pipe_r: int | None = None  # stderr → the next stage (`2>&1 > f`)
                err_to_stdout_text = False
                if stderr_to_stdout:
                    proc_stderr: Any = subprocess.STDOUT
                elif stderr_f is not None:
                    proc_stderr = stderr_f
                elif stderr_to_orig and not is_last:
                    # `cmd 2>&1 > f | next`: stderr goes down the pipe the
                    # stage's stdout would have used (stdout itself → f).
                    err_pipe_r, err_pipe_w = os.pipe()
                    proc_stderr = err_pipe_w
                    to_close_after_spawn.append(err_pipe_w)
                elif stderr_to_orig:
                    # Last stage: stderr goes to the pipeline's own stdout.
                    if _has_fileno(sys.stdout):
                        proc_stderr = _orig_stdout_dup()
                        to_close_after_spawn.append(proc_stderr)
                    else:
                        proc_stderr = subprocess.PIPE
                        err_to_stdout_text = True
                elif capturing:
                    # When capturing, don't pass sys.stderr to Popen (Windows
                    # can close it); the text is forwarded to sys.stderr.
                    proc_stderr = subprocess.PIPE
                else:
                    proc_stderr = sys.stderr
                stage_env = subprocess_env()
                if stage_assigns:
                    # Per-stage environment prefixes (shell-side assignment):
                    # they join this stage's env only, never the shell's.
                    stage_env.update(dict(stage_assigns))
                popen_kwargs: dict[str, Any] = {}
                if job_control:
                    popen_kwargs.update(_process_group_kwargs(group_pid))
                try:
                    try:
                        proc = _spawn(
                            subprocess.Popen,
                            resolved,
                            stdin=proc_stdin,
                            stdout=proc_stdout,
                            stderr=proc_stderr,
                            env=stage_env,
                            text=True,
                            **popen_kwargs,
                        )
                    except OSError as e:
                        # The stage fails alone (126/127, bash-style report);
                        # the rest of the pipeline still runs.
                        for f in to_close_after_spawn:
                            _close_fd_or_stream(f)
                        if err_pipe_r is not None:
                            os.close(err_pipe_r)
                        _close_stream(chain_stream)
                        chain_stream = None
                        chain_proc = None
                        last_stdout = ""
                        last_code = _report_spawn_error(name, str(resolved[0]), e)
                        continue
                    for f in to_close_after_spawn:
                        # The child holds its own copies.
                        _close_fd_or_stream(f)
                    if chain_in is not None:
                        # The child holds its own dup of the producer's pipe;
                        # close ours so the producer sees EOF/SIGPIPE when the
                        # chain ends (and so this frame pins nothing open).
                        _close_stream(chain_in)
                        chain_stream = None
                        chain_proc = None
                    err_reader: Any = None
                    if err_pipe_r is not None:
                        err_reader = open(err_pipe_r, "r", encoding="utf-8", errors="replace")
                    if job_control:
                        job_procs.append(proc)
                        if group_pid is None:
                            # The first stage leads the job's group; hand it
                            # the terminal right away so stages that read the
                            # tty are not stopped as a background group.
                            group_pid = proc.pid
                            handed_terminal = _hand_terminal_to(tty_fd, group_pid)  # type: ignore[arg-type]
                        if is_last:
                            last_proc = proc
                    if defer:
                        # Launched, not waited on: chain stdout into the next
                        # stage (or drop it) and reap in the finally.
                        if not job_control:
                            chain_procs.append(proc)
                        if proc_stdin == subprocess.PIPE:
                            # Feed the materialized prior output on a thread:
                            # a pre-write here could deadlock against a child
                            # that is itself still producing.
                            threading.Thread(
                                target=_feed_stdin,
                                args=(proc.stdin, last_stdout or ""),
                                daemon=True,
                            ).start()
                        if proc_stdout is subprocess.PIPE:
                            chain_stream = proc.stdout
                            chain_proc = proc
                            last_stdout = None
                        elif err_reader is not None:
                            chain_stream = err_reader
                            chain_proc = proc
                            last_stdout = None
                        else:
                            # This stage's own redirect consumed its output;
                            # the next stage sees EOF (bash).
                            last_stdout = ""
                        if capturing and proc_stderr is subprocess.PIPE:
                            # Deferred stages are never communicated: drain
                            # stderr on a thread so a chatty producer cannot
                            # block on a full pipe. Joined (bounded) at the
                            # end so the text lands before the prompt returns,
                            # like the communicated path.
                            t = threading.Thread(
                                target=_drain_stderr_to,
                                args=(proc.stderr, sys.stderr),
                                daemon=True,
                            )
                            t.start()
                            drain_threads.append(t)
                    elif job_control and is_last:
                        # Waited on below, as one job with every stage.
                        if proc_stdin == subprocess.PIPE:
                            threading.Thread(
                                target=_feed_stdin,
                                args=(proc.stdin, last_stdout or ""),
                                daemon=True,
                            ).start()
                    else:
                        # Feed prior-stage output through communicate(input=...) so
                        # large data cannot deadlock on a pre-write to the child.
                        stdin_data = (
                            last_stdout
                            if last_stdout is not None and proc_stdin == subprocess.PIPE
                            else None
                        )
                        err_chunks: list[str] = []
                        err_thread = None
                        if err_reader is not None:
                            err_thread = threading.Thread(
                                target=_drain_into, args=(err_reader, err_chunks), daemon=True
                            )
                            err_thread.start()
                        out, err = proc.communicate(input=stdin_data)
                        if err_thread is not None:
                            err_thread.join()
                        if err and (capturing or err_to_stdout_text):
                            try:
                                dest = sys.stdout if err_to_stdout_text else sys.stderr
                                dest.write(err)
                                dest.flush()
                            except OSError:
                                pass  # e.g. stderr closed on Windows when capturing
                        last_stdout = out or ""
                        if err_reader is not None:
                            last_stdout = "".join(err_chunks)
                        if use_pipe_for_last and last_stdout:
                            out_target.write(last_stdout)
                            if hasattr(out_target, "flush"):
                                out_target.flush()
                        last_code = _exit_from_returncode(proc.returncode)
                except KeyboardInterrupt:
                    last_code = 130
                    self._set_exit_code(130)
                    raise
            if job_procs:
                # Job-control mode: wait for the whole job (every stage) as
                # bash does; Ctrl-Z stops it into the job list.
                try:
                    stop_sig = _wait_foreground_job(job_procs, group_pid, tty_fd)  # type: ignore[arg-type]
                finally:
                    if handed_terminal:
                        _restore_terminal_to_shell(tty_fd, shell_pgrp)  # type: ignore[arg-type]
                        handed_terminal = False
                if stop_sig is not None:
                    job_id = _next_free_job_id(self._jobs)
                    job: dict[str, Any] = {
                        "id": job_id,
                        "procs": job_procs,
                        "cmd": cmd_text,
                        "pgid": group_pid,
                        "stopped": True,
                    }
                    if last_proc is None:
                        job["tail_code"] = last_code  # the last stage never ran as a process
                    self._jobs.append(job)
                    job_registered = True
                    print(f"\n[{job_id}]+  Stopped                 {cmd_text}", file=sys.stderr)
                    self._set_exit_code(128 + stop_sig)
                    return None
                if last_proc is not None:
                    _note_foreground_end(last_proc.returncode)
                    last_code = _exit_from_returncode(last_proc.returncode)
            self._set_exit_code(last_code)
            return None
        except KeyboardInterrupt:
            self._set_exit_code(130)
            raise
        finally:
            if handed_terminal:
                _restore_terminal_to_shell(tty_fd, shell_pgrp)  # type: ignore[arg-type]
            _close_stream(chain_stream)
            reap = list(chain_procs)
            if not job_registered:
                reap.extend(p for p in job_procs if p.returncode is None)
            for p in reap:
                try:
                    # Best-effort reap: a deferred producer whose read end we
                    # closed dies of SIGPIPE; one that ignores it (or never
                    # writes, `sleep 30 | true`) is orphaned rather than
                    # stalling the shell — the prompt returns bash-style.
                    p.wait(timeout=2)
                except Exception:
                    pass
            for t in drain_threads:
                # The child is reaped, so the pipe is at EOF and the drain
                # finishes; the bound only matters for orphans still holding
                # the write end open.
                try:
                    t.join(timeout=1)
                except Exception:
                    pass
            for f in opened_streams:
                _close_stream(f)

    def _run_pipeline_background(
        self,
        segments: list,
        redirects: Redirects,
        segment_redirects: list[Redirects] | None = None,
        cmd_text: str | None = None,
    ) -> None:
        """Start an all-external pipeline as one background job; do not wait.

        Stages are chained with pipes and the job holds every stage process.
        On Unix all stages join one process group (the first stage's pid), so
        fg/bg/kill act on the whole job; on Windows stages are signaled by pid.
        A stage that cannot start (unresolvable → 127, a redirect that cannot
        open → 1, an exec failure → 126/127) keeps its exit code as $? and
        ends the launch there; the stages already started still form a job
        (their read ends are closed, so they see EOF/SIGPIPE instead of
        being orphaned with a leaked pipe). Each stage applies its own
        redirects; legacy callers that pass a single ``redirects`` list keep
        the old wiring (stdin to the first stage, stdout/stderr to the last).
        ``cmd_text`` is the pipeline as typed, for job notices.
        """
        env = self._get_namespace()
        stage_redirects = _normalize_stage_redirects(segments, redirects, segment_redirects)
        procs: list[Any] = []
        prev_out: Any = None  # previous stage's stdout pipe feeding this stdin
        group_pid: int | None = None  # unix: the job's shared process group
        first = True
        code = 0
        tail_code: int | None = None  # status of a last stage that is not a process
        for i, argv in enumerate(segments):
            stage_redir = stage_redirects[i] if i < len(stage_redirects) else []
            if not argv:
                _close_stream(prev_out)
                prev_out = None
                continue
            is_last = i == len(segments) - 1
            stage_assigns, argv = _split_assignments(argv, env)
            argv = expand_command_argv(argv, env)
            stage_redir = [(op, expand_redirect_path(path, env)) for op, path in stage_redir]
            if not argv:
                # All-assignment stage: the variable dies with the stage
                # (bash runs stages in subshells) — keep the chain unbroken
                # so the next stage reads EOF, like the true/false no-op.
                _close_stream(prev_out)
                prev_out = subprocess.DEVNULL
                tail_code = 0
                continue
            name = argv[0]
            if name in ("true", "false"):
                # No-op stages need no process; keep the chain unbroken and
                # still create/truncate their redirect targets (bash:
                # `true > f | cat &` creates f).
                _close_stream(prev_out)
                prev_out = subprocess.DEVNULL
                tail_code = 0 if name == "true" else 1
                try:
                    no_op = _open_redirects(stage_redir)
                except OSError as e:
                    _report_redirect_error(e)
                    code = 1
                    tail_code = 1
                    break
                for f in no_op[:3]:
                    _close_stream(f)
                continue
            tail_code = None
            try:
                (
                    stdout_f, stderr_f, stdin_f, stderr_to_stdout, stderr_to_orig,
                ) = _open_redirects(stage_redir)
            except OSError as e:
                # The stage cannot start: stop launching, but keep the stages
                # already running as a job (closing prev_out SIGPIPEs them).
                _report_redirect_error(e)
                code = 1
                tail_code = 1
                break
            extra_close: list[Any] = []
            err_pipe_r: int | None = None
            try:
                if is_last:
                    if stdout_f is not None:
                        proc_stdout: Any = stdout_f
                    elif _has_fileno(sys.stdout):
                        proc_stdout = sys.stdout
                    else:
                        # Degenerate capture (e.g. StringIO): no fd to hand the
                        # child; discard like run_command does for background.
                        proc_stdout = subprocess.DEVNULL
                elif stdout_f is not None:
                    # The stage's own stdout redirect consumes its output
                    # (bash: `cmd > f | next` writes f). No pipe is created,
                    # so the next stage reads EOF (DEVNULL stdin).
                    proc_stdout = stdout_f
                else:
                    proc_stdout = subprocess.PIPE
                if stderr_to_stdout:
                    proc_stderr: Any = subprocess.STDOUT
                elif stderr_f is not None:
                    proc_stderr = stderr_f
                elif stderr_to_orig and not is_last:
                    # `cmd 2>&1 > f | next &`: stderr feeds the next stage.
                    err_pipe_r, err_pipe_w = os.pipe()
                    proc_stderr = err_pipe_w
                    extra_close.append(err_pipe_w)
                elif stderr_to_orig:
                    proc_stderr = sys.stdout if _has_fileno(sys.stdout) else subprocess.DEVNULL
                elif _has_fileno(sys.stderr):
                    proc_stderr = sys.stderr
                else:
                    proc_stderr = subprocess.DEVNULL
                if stdin_f is not None:
                    proc_stdin: Any = stdin_f
                elif not first and prev_out is not None:
                    proc_stdin = prev_out
                else:
                    proc_stdin = subprocess.DEVNULL
                resolved = resolve_command_argv(argv)
                if resolved is None:
                    code = _report_unresolved(name)
                    tail_code = code
                    if err_pipe_r is not None:
                        os.close(err_pipe_r)
                    break
                stage_env = subprocess_env()
                if stage_assigns:
                    # Per-stage environment prefixes (shell-side assignment).
                    stage_env.update(dict(stage_assigns))
                kwargs: dict[str, Any] = {
                    "shell": False,
                    "env": stage_env,
                    "stdin": proc_stdin,
                    "stdout": proc_stdout,
                    "stderr": proc_stderr,
                    "text": True,
                }
                if os.name != "nt":
                    # Every stage joins the job's group: the first stage
                    # becomes its leader, later stages join it by pid
                    # (native process_group where available — no preexec_fn).
                    kwargs.update(_process_group_kwargs(group_pid))
                try:
                    proc = _spawn(subprocess.Popen, resolved, **kwargs)
                except OSError as e:
                    code = _report_spawn_error(name, str(resolved[0]), e)
                    tail_code = code
                    if err_pipe_r is not None:
                        os.close(err_pipe_r)
                    break
                procs.append(proc)
                if os.name != "nt" and group_pid is None:
                    group_pid = proc.pid
                # The parent's copy of the previous stage's pipe read end:
                # the child already holds its own dup, so close ours — an
                # unread, never-closed read end leaks fds and blocks a writer
                # forever when no child consumes it (`yes | true &`).
                _close_stream(prev_out)
                if not is_last and proc_stdout is subprocess.PIPE:
                    prev_out = proc.stdout
                elif err_pipe_r is not None:
                    prev_out = open(err_pipe_r, "r", encoding="utf-8", errors="replace")
                else:
                    prev_out = None
                first = False
            finally:
                for f in (stdout_f, stderr_f, stdin_f, *extra_close):
                    _close_fd_or_stream(f)
        # Every exit path closes the last pending read end: after a failed
        # stage it is what lets the stages already started see SIGPIPE/EOF.
        _close_stream(prev_out)
        if procs:
            job_id = _next_free_job_id(self._jobs)
            job: dict[str, Any] = {
                "id": job_id,
                "procs": procs,
                "cmd": cmd_text or _pipeline_text(segments, None),
            }
            if tail_code is not None:
                job["tail_code"] = tail_code
            if os.name != "nt":
                job["pgid"] = group_pid
            self._jobs.append(job)
            # bash prints job notices on stderr (they must not pollute
            # captured stdout).
            print(f"[{job_id}] {procs[0].pid}", file=sys.stderr)
        self._set_exit_code(code)
        return None


def _close_stream(stream: Any) -> None:
    """Close a pipe or file object if it is one; ignores None and DEVNULL."""
    if stream is None or isinstance(stream, int):
        return  # subprocess.DEVNULL is the int -3
    try:
        stream.close()
    except OSError:
        pass


def _close_fd_or_stream(f: Any) -> None:
    """Close a raw fd (an int >= 0) or a stream; ignores None and the
    subprocess sentinels (PIPE/STDOUT/DEVNULL are negative ints)."""
    if isinstance(f, int) and not isinstance(f, bool):
        if f >= 0:
            try:
                os.close(f)
            except OSError:
                pass
        return
    _close_stream(f)


def _drain_into(stream: Any, chunks: list) -> None:
    """Read a stream to EOF into chunks (on a thread), then close it."""
    try:
        chunks.append(stream.read())
    except Exception:
        pass
    finally:
        _close_stream(stream)


def _text_pipe_reader(text: str) -> Any:
    """A readable text stream on a real pipe, fed ``text`` from a thread
    (a real fd, so a child process can inherit it as stdin)."""
    rfd, wfd = os.pipe()
    threading.Thread(
        target=_feed_stdin,
        args=(open(wfd, "w", encoding="utf-8"), text),
        daemon=True,
    ).start()
    return open(rfd, "r", encoding="utf-8")


def _pipeline_text(segments: list, segment_sources: list[str] | None) -> str:
    """A pipeline as typed, for job notices (bash: `yes | head -1 > f`)."""
    if segment_sources and len(segment_sources) >= len(segments):
        return " | ".join(s.strip() for s in segment_sources[: len(segments)])
    return " | ".join(" ".join(map(str, a)) for a in segments if a)


class _quiet_stderr:
    """Context manager: collect sys.stderr writes in a buffer (classification
    expansions must not repeat warnings the stage's real expansion prints)."""

    def __enter__(self) -> io.StringIO:
        self._saved = sys.stderr
        self.buf = io.StringIO()
        sys.stderr = self.buf
        return self.buf

    def __exit__(self, *exc: Any) -> None:
        sys.stderr = self._saved


def _feed_stdin(stream: Any, data: str) -> None:
    """Write materialized prior-stage output into a deferred stage's stdin.

    Runs on a thread: a pre-write before the child starts reading could
    deadlock against a child that is itself still producing (the reason
    communicate(input=...) exists), and a deferred stage is never
    communicated. Errors are swallowed — the child may have died early
    (EPIPE), and closing its stdin gives it EOF either way.
    """
    try:
        stream.write(data)
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _drain_stderr_to(stderr_stream: Any, dest: Any) -> None:
    """Forward a deferred stage's captured stderr to dest, on a thread.

    Deferred stages are never communicated, so without this drain a chatty
    producer could block on a full stderr pipe. Errors are swallowed: dest
    may be closed (Windows capture) or the stream may be a test mock.
    """
    try:
        data = stderr_stream.read()
    except Exception:
        return
    finally:
        # The pipe is never communicated; close it here so it cannot leak
        # (ResourceWarning: unclosed TextIOWrapper).
        _close_stream(stderr_stream)
    if not data:
        return
    try:
        dest.write(data)
        dest.flush()
    except Exception:
        pass


def _capturing_output() -> bool:
    """True when sys.stdout is not the process's real stdout.

    That is a ``$( )`` capture (the forked child rebinds sys.stdout), a
    builtin pipeline stage's buffer, or a test harness — anywhere child
    output must be collected rather than inherited.
    """
    return sys.stdout is not getattr(sys, "__stdout__", None) or not _has_fileno(sys.stdout)


def _path_qualified(name: str) -> bool:
    """True when a command name contains a path separator (``./prog``)."""
    return os.path.sep in name or bool(os.path.altsep and os.path.altsep in name)


def _report_unresolved(name: str) -> int:
    """Report a command name that did not resolve; return its exit code.

    bash: a path-qualified directory is ``is a directory`` (126); anything
    else is ``command not found`` (127).
    """
    if _path_qualified(name) and os.path.isdir(name):
        print(f"pyshell: {name}: is a directory", file=sys.stderr)
        return 126
    print(f"pyshell: command not found: {name}", file=sys.stderr)
    return 127


def _report_spawn_error(name: str, path: str, e: OSError) -> int:
    """Report a failed exec bash-style; return the exit code.

    A missing file is 127 (command not found); a file that exists but
    still raised ENOENT has a missing ``#!`` interpreter (bash: bad
    interpreter, 126); permission denied and every other exec failure
    (binary for another platform, …) are 126 with the strerror text.
    """
    if isinstance(e, FileNotFoundError):
        if path and os.path.isfile(path):
            print(f"pyshell: {name}: bad interpreter: No such file or directory", file=sys.stderr)
            return 126
        print(f"pyshell: command not found: {name}", file=sys.stderr)
        return 127
    if isinstance(e, PermissionError):
        print(f"pyshell: permission denied: {name}", file=sys.stderr)
        return 126
    print(f"pyshell: {name}: {e.strerror or e}", file=sys.stderr)
    return 126


def _looks_binary(path: str) -> bool:
    """bash's check before running an ENOEXEC file as a script: a NUL byte
    in the first line (first 80 bytes) means a binary, not a script."""
    try:
        with open(path, "rb") as f:
            head = f.read(80)
    except OSError:
        return False
    return b"\0" in head.split(b"\n", 1)[0]


def _spawn(popen_fn: Any, argv: list, **kwargs: Any) -> Any:
    """Start ``argv`` via ``popen_fn`` (subprocess.Popen or subprocess.run).

    bash's ENOEXEC fallback: an executable file with no ``#!`` line and no
    binary format runs as a ``/bin/sh`` script (POSIX only). A file that
    looks binary is not retried — it fails with "cannot execute binary
    file" (126), like bash.
    """
    try:
        return popen_fn(argv, **kwargs)
    except OSError as e:
        if os.name == "nt" or e.errno != errno.ENOEXEC or not os.path.exists("/bin/sh"):
            raise
        if _looks_binary(str(argv[0])):
            raise OSError(errno.ENOEXEC, "cannot execute binary file", str(argv[0])) from None
    return popen_fn(["/bin/sh", *argv], **kwargs)


def _command_text(argv: list, redirects: Any = None) -> str:
    """The command as the user typed it (bash job notices): words plus redirects,
    never the resolved executable path."""
    parts = [str(a) for a in argv]
    for op, path in redirects or []:
        parts.append(op if path is None else f"{op} {path}")
    return " ".join(parts)


def _safe_stdin() -> Any:
    """Return stdin for subprocess; use DEVNULL if sys.stdin has no fileno.

    Returns:
        sys.stdin if it has fileno(), else subprocess.DEVNULL.
    """
    try:
        sys.stdin.fileno()
        return sys.stdin
    except (OSError, AttributeError):
        return subprocess.DEVNULL


def _has_fileno(stream: Any) -> bool:
    """Return True if stream has a valid fileno() (for subprocess pipes)."""
    try:
        stream.fileno()
        return True
    except (OSError, AttributeError):
        return False


# Sentinels for _open_redirects' fd model: "the caller's original stdout /
# stderr" (whatever the command would have inherited).
_ORIG_OUT = object()
_ORIG_ERR = object()


def _open_redirects(redirects: Redirects) -> tuple[Any, Any, Any, bool, bool]:
    """Open redirect targets, modelling fds 1 and 2 in order (bash semantics).

    Each op updates what fd 1 / fd 2 point at: ``2>&1`` makes stderr point
    at *whatever stdout points at right now*, ``>&2`` the reverse. So
    ``cmd > f 2>&1`` sends both to f, ``cmd 2>&1 > f`` sends stderr to the
    original stdout (the terminal — or the pipe, in the classic
    ``cmd 2>&1 >/dev/null | grep`` idiom), ``2>e 2>&1 >o`` leaves e unused,
    and ``>a 2>&1 >b`` sends stderr to a.

    Returns:
        (stdout_f, stderr_f, stdin_f, stderr_to_stdout, stderr_to_orig_stdout).
        stderr_f is a stream whenever stderr ends at a file (it may be the
        very object stdout_f is, e.g. ``> f 2>&1`` or ``2> f >&2``).
        stderr_to_stdout: stderr follows stdout wherever the caller wires
        it (``2>&1`` with stdout never redirected). stderr_to_orig_stdout:
        stderr goes to the caller's original stdout while stdout itself
        was redirected afterwards (``2>&1 > f``); the caller supplies that
        stream (terminal, capture, or the pipe to the next stage).

    Raises:
        OSError: if a target cannot be opened; streams opened for earlier
            ops in the list are closed first, so nothing leaks.
    """
    out: Any = _ORIG_OUT
    err: Any = _ORIG_ERR
    stdin_f: Any = None
    opened: list[Any] = []  # every stream opened here, for cleanup
    try:
        for op, path in redirects:
            if op in (">", "1>"):
                out = open(path, "w", encoding="utf-8")
                opened.append(out)
            elif op in (">>", "1>>"):
                out = open(path, "a", encoding="utf-8")
                opened.append(out)
            elif op == "<<<":
                # Here-string: feed string as stdin (path is the content; add
                # newline like bash). A writer thread keeps large content from
                # blocking when nothing has read the pipe yet.
                rfd, wfd = os.pipe()
                content = (path or "") + "\n"

                def write_content(content: str = content, wfd: int = wfd) -> None:
                    try:
                        with open(wfd, "w", encoding="utf-8") as w:
                            w.write(content)
                    except OSError:
                        pass

                threading.Thread(target=write_content, daemon=True).start()
                stdin_f = open(rfd, "r", encoding="utf-8")
                opened.append(stdin_f)
            elif op == "<":
                stdin_f = open(path, "r", encoding="utf-8")
                opened.append(stdin_f)
            elif op == "2>":
                err = open(path, "w", encoding="utf-8")
                opened.append(err)
            elif op == "2>>":
                err = open(path, "a", encoding="utf-8")
                opened.append(err)
            elif op == "2>&1":
                err = out  # stderr → what stdout is *now*
            elif op in (">&2", "1>&2"):
                out = err  # stdout → what stderr is *now*
            else:
                m = _DUP_ANY_RE.match(op)
                if m is not None and (m.group(1) or "1") == m.group(2):
                    pass  # self-dup (>&1, 1>&1, 2>&2): bash no-op, accept silently
                else:
                    print(f"pyshell: warning: unsupported redirect: {op}", file=sys.stderr)
        if out is _ORIG_ERR:
            # stdout → the real stderr: hand the caller a closable duplicate
            # of fd 2 (never sys.stderr itself, which must stay open).
            out = open(os.dup(2), "w", encoding="utf-8")
            opened.append(out)
    except OSError:
        for f in opened:
            _close_stream(f)
        raise
    stdout_f = None if out is _ORIG_OUT else out
    stderr_f = None
    stderr_to_stdout = False
    stderr_to_orig = False
    if err is _ORIG_OUT:
        if out is _ORIG_OUT:
            stderr_to_stdout = True  # plain 2>&1: follow stdout's wiring
        else:
            stderr_to_orig = True  # 2>&1 > f: the original stdout
    elif err is not _ORIG_ERR:
        stderr_f = err
    # Targets superseded by a later op (`> a > b`, `2>e 2>&1`) were still
    # created/truncated, like bash; close them now instead of leaking them.
    for f in opened:
        if f is not stdout_f and f is not stderr_f and f is not stdin_f:
            _close_stream(f)
    return (stdout_f, stderr_f, stdin_f, stderr_to_stdout, stderr_to_orig)


def _orig_stdout_dup() -> Any:
    """A closable duplicate of the shell's current stdout fd (fd 1 when
    sys.stdout has none), for ``2>&1 > f`` on a single command."""
    fd = sys.stdout.fileno() if _has_fileno(sys.stdout) else 1
    return open(os.dup(fd), "w", encoding="utf-8")


def _apply_redirects(redirects: Redirects) -> tuple[Any, Any, Any, bool]:
    """Open files or pipes for redirect ops; return streams for subprocess.

    Redirects are honored in order (see _open_redirects), so bash ordering
    semantics hold: ``cmd 2>&1 > f`` sends stderr to the original stdout and
    stdout to f, while ``cmd > f 2>&1`` sends both to f; a later ``2>`` file
    overrides an earlier ``2>&1``.

    Args:
        redirects: List of (op, path). op in ">", ">>", "1>", "1>>", "<",
            "<<<", "2>", "2>>", "2>&1", ">&2", "1>&2". Self-duplicates
            (dst == src forms, e.g. ">&1", "1>&1", "2>&2") are bash no-ops
            and accepted silently; any other fd-dup form is warned and
            ignored. For ">&2"/"1>&2" the stdout side is the
            stderr file when one is open (shared), else a duplicate of the
            real stderr fd — never sys.stderr itself, so callers can always
            close what they get.

    Returns:
        (stdout_f, stderr_f, stdin_f, stderr_to_stdout). Unset streams are
        None. ``2>&1 > f`` (stderr to the *original* stdout) is resolved
        here to a duplicate of the shell's stdout fd as stderr_f; callers
        that know a different original stdout (a pipeline stage's pipe)
        use _open_redirects instead.

    Raises:
        OSError: if a redirect target cannot be opened. Streams opened for
            earlier ops in the same list are closed before re-raising, so a
            partially-applied redirect set never leaks fds. Callers report the
            error and abort the command with exit code 1 (bash semantics).
    """
    stdout_f, stderr_f, stdin_f, to_stdout, to_orig = _open_redirects(redirects)
    if to_orig:
        try:
            stderr_f = _orig_stdout_dup()
        except OSError:
            for f in (stdout_f, stdin_f):
                _close_stream(f)
            raise
    return (stdout_f, stderr_f, stdin_f, to_stdout)


def _report_redirect_error(e: OSError) -> None:
    """Print a bash-style error for a failed redirect open."""
    fname = getattr(e, "filename", None)
    if fname and e.strerror:
        print(f"pyshell: {fname}: {e.strerror}", file=sys.stderr)
    else:
        print(f"pyshell: {e}", file=sys.stderr)


def _system_exit_code(e: SystemExit) -> int:
    """Exit status for a caught SystemExit, matching CPython's rules:
    None → 0, an int → itself, anything else (e.g. a message) → 1."""
    if e.code is None:
        return 0
    return e.code if isinstance(e.code, int) else 1


def _normalize_stage_redirects(
    segments: list, redirects: Redirects, segment_redirects: list[Redirects] | None
) -> list[Redirects]:
    """Per-stage redirect lists for pipelines.

    When the caller already parsed redirects per segment (``segment_redirects``
    is not None) they are used as-is. Otherwise a single ``redirects`` list is
    split the legacy way: stdin redirects feed the first stage, output
    redirects the last — preserving the pre-existing contract for callers that
    have no per-segment information.
    """
    if segment_redirects is not None:
        return segment_redirects
    stages: list[Redirects] = [[] for _ in segments]
    if redirects and stages:
        for op, path in redirects:
            if op in ("<", "<<<"):
                stages[0].append((op, path))
            else:
                stages[-1].append((op, path))
    return stages


def _job_control_available() -> bool:
    """True if we can do suspend (Ctrl+Z) / job control: Unix with a TTY."""
    if os.name == "nt":
        return False
    try:
        return (
            hasattr(os, "tcsetpgrp")
            and hasattr(os, "WIFSTOPPED")
            and sys.stdin.isatty()
        )
    except (OSError, AttributeError):
        return False


def _poll_stop_state(proc: Any) -> str | None:
    """Non-blocking check for a stop/continue status change (Unix only).

    Returns "stopped" or "continued" for a new stop/continue report, else
    None (no change, or the child exited). A raw waitpid on a Popen-managed
    child can consume its termination status, after which CPython's
    poll()/wait() falls back to reporting 0 (ECHILD) — so a consumed exit
    or signal status is synced into proc.returncode.
    """
    if not hasattr(os, "WIFSTOPPED"):
        return None
    flags = os.WNOHANG | os.WUNTRACED | getattr(os, "WCONTINUED", 0)
    try:
        pid, st = os.waitpid(proc.pid, flags)
    except (ChildProcessError, OSError):
        return None
    if pid != proc.pid:
        return None  # WNOHANG: no status change yet, child still alive
    if os.WIFSTOPPED(st):
        return "stopped"
    if hasattr(os, "WIFCONTINUED") and os.WIFCONTINUED(st):
        return "continued"
    if os.WIFEXITED(st):
        proc.returncode = os.WEXITSTATUS(st)
    elif os.WIFSIGNALED(st):
        proc.returncode = -os.WTERMSIG(st)
    return None


def _process_stopped(proc: Any) -> bool:
    """True if proc reports a new stop (Unix only). Uses WNOHANG so does not block.

    waitpid hands out each stop status once, so this is one-shot per stop
    event; job state is therefore recorded durably on the job dict
    (``job["stopped"]``, see _job_status) instead of re-derived from it.
    A consumed exit or signal status is synced into proc.returncode.
    """
    return _poll_stop_state(proc) == "stopped"


def _job_status(procs: list, pid: int | None, job: dict[str, Any] | None = None) -> str:
    """Return 'running', 'stopped', or 'done' for a job's processes.

    Stop state is durable when the job dict is given: a stop seen by any
    waiter (the foreground wait on Ctrl-Z, fg, or a poll here) is recorded
    as ``job["stopped"]`` and cleared only by a continue (bg/fg, or a
    WCONTINUED report). waitpid reports each stop just once, so deriving
    the state from a fresh poll alone made a Ctrl-Z'd job look 'running'
    and `bg` refuse it.
    """
    if not procs or pid is None:
        return "done"
    if all(p.poll() is not None for p in procs):
        return "done"
    stopped = bool(job is not None and job.get("stopped"))
    for p in procs:
        if p.returncode is not None:
            continue
        state = _poll_stop_state(p)
        if state == "stopped":
            stopped = True
        elif state == "continued":
            stopped = False
    if job is not None:
        job["stopped"] = stopped
    return "stopped" if stopped else "running"


def _finished_state(rc: int | None) -> str:
    """Bash-style notice word for a finished job: Done, Exit N, or (signal) Terminated."""
    if rc is not None and rc < 0:
        return "Terminated"
    if rc:
        return f"Exit {rc}"
    return "Done"


def _job_returncode(job: dict[str, Any]) -> int | None:
    """A finished job's raw status: its last stage's (bash pipeline rule), or
    the status recorded for a last stage that never started (``tail_code``)."""
    if job.get("tail_code") is not None:
        return job["tail_code"]
    procs = job.get("procs", [])
    return procs[-1].returncode if procs else None


def _job_display(procs: list, pid: int | None, job: dict[str, Any] | None = None) -> str:
    """User-facing job status word for the jobs table.

    Two vocabularies by design: the shell.jobs() API and internal logic keep
    the lowercase contract ('running'/'stopped'/'done', _job_status); user-
    facing text uses bash's capitalized words ("Done"/"Exit N"/"Terminated"
    for finished jobs, "Running"/"Stopped" otherwise) so the jobs table and
    the prune notices never disagree.
    """
    status = _job_status(procs, pid, job)
    if status == "done":
        if job is not None:
            return _finished_state(_job_returncode(job))
        return _finished_state(procs[-1].returncode if procs else None)
    return status.capitalize()


def _find_job(jobs: list, spec: str | None) -> tuple[dict[str, Any] | None, int]:
    """Resolve a job spec to (job, index); index -1 if not found.

    None/'' and the bash current-job forms '%', '%%', '%+' = the most recent
    job; '%-' = the one before it; '%n' or 'n' = job id n.
    """
    if not jobs:
        return (None, -1)
    if not spec or spec.strip() == "":
        return (jobs[-1], len(jobs) - 1)
    s = spec.strip()
    if s in ("%", "%%", "%+"):
        return (jobs[-1], len(jobs) - 1)
    if s == "%-":
        return (jobs[-2], len(jobs) - 2) if len(jobs) >= 2 else (None, -1)
    if s.startswith("%"):
        s = s[1:].strip()
    try:
        jid = int(s)
    except ValueError:
        return (None, -1)
    for i, j in enumerate(jobs):
        if j.get("id") == jid:
            return (j, i)
    return (None, -1)


def _next_free_job_id(jobs: list) -> int:
    """bash numbering: one past the highest live job id — 1 when the list is empty."""
    return max((j.get("id", 0) for j in jobs), default=0) + 1


def _process_group_kwargs(pgid: int | None) -> dict[str, Any]:
    """Popen kwargs placing the child in the job's process group (POSIX only).

    ``pgid is None`` → the child leads a new group of its own (setpgid(0, 0));
    otherwise the child joins the existing group ``pgid``. Python 3.11+ uses
    the native ``process_group`` parameter — setpgid runs in C in the child,
    avoiding ``preexec_fn``, which CPython documents as unsafe when the parent
    has other threads (pyshell runs drain/feed/writer threads for captures,
    pipelines, and here-strings). 3.10 falls back to preexec_fn (a bare
    syscall; small risk window). Windows gets {} — callers pass
    CREATE_NEW_PROCESS_GROUP there instead.
    """
    if os.name == "nt":
        return {}
    if sys.version_info >= (3, 11):
        return {"process_group": 0 if pgid is None else pgid}
    return {
        "preexec_fn": _child_own_process_group if pgid is None
        else _join_process_group(pgid)
    }


def _child_own_process_group() -> None:
    """Run in child before exec: put process in its own process group (same session).
    So the parent can tcsetpgrp(tty, pid) and Ctrl+Z goes to the child.

    Python 3.10 fallback only — 3.11+ passes Popen(process_group=0), which
    does the same setpgid in C in the child (preexec_fn is documented unsafe
    in a threaded parent).
    """
    os.setpgid(0, 0)


def _join_process_group(pgid: int) -> Any:
    """Return a preexec_fn that joins an existing process group.

    Used for background pipeline stages so every stage shares the job's
    process group (the first stage's pid) and fg/bg/kill act on the whole job.
    Python 3.10 fallback only — 3.11+ passes Popen(process_group=pgid).
    """
    def _preexec() -> None:
        os.setpgid(0, pgid)
    return _preexec


def _hand_terminal_to(tty_fd: int, pgrp: int) -> bool:
    """tcsetpgrp with SIGTTOU ignored for the call; False when it failed."""
    old_sigttou = None
    try:
        old_sigttou = signal.signal(signal.SIGTTOU, signal.SIG_IGN)
    except (AttributeError, ValueError):
        pass
    try:
        os.tcsetpgrp(tty_fd, pgrp)
        return True
    except OSError:
        return False
    finally:
        if old_sigttou is not None:
            signal.signal(signal.SIGTTOU, old_sigttou)


def _restore_terminal_to_shell(tty_fd: int, shell_pgrp: int) -> None:
    """Give the terminal back to the shell (call before returning to prompt)."""
    _hand_terminal_to(tty_fd, shell_pgrp)


def _tty_foreground(tty_fd: int) -> int | None:
    """The terminal's foreground process group, or None."""
    try:
        return os.tcgetpgrp(tty_fd)
    except OSError:
        return None


_TSTP_HANDLER_INSTALLED = False


def _shell_sigtstp(signum: int, frame: Any) -> None:
    """SIGTSTP handler for the interactive shell: the shell never stops.

    bash ignores SIGTSTP in an interactive shell. pyshell *catches* it
    instead of ignoring it: an ignored disposition is inherited across
    exec (every child would then ignore Ctrl-Z too — Python cannot reset
    it in the child without preexec_fn), while a caught one resets to the
    default. A Ctrl-Z that reaches the shell's own process group can only
    have stopped stages of a pipeline with in-process (Python/builtin)
    stages — those stay in the shell's group and cannot be suspended — so
    resume them and let the pipeline run on instead of hanging.
    """
    try:
        os.killpg(os.getpgrp(), signal.SIGCONT)
    except OSError:
        pass


def _ensure_shell_ignores_tstp() -> None:
    """Install _shell_sigtstp once, for an interactive (job-control) shell.

    Leaves an inherited SIG_IGN alone (the environment chose it) and is a
    no-op off the main thread, on Windows, or without a terminal.
    """
    global _TSTP_HANDLER_INSTALLED
    if _TSTP_HANDLER_INSTALLED or os.name == "nt" or not hasattr(signal, "SIGTSTP"):
        return
    if not _job_control_available():
        return
    try:
        if signal.getsignal(signal.SIGTSTP) == signal.SIG_DFL:
            signal.signal(signal.SIGTSTP, _shell_sigtstp)
        _TSTP_HANDLER_INSTALLED = True
    except (ValueError, OSError):  # not the main thread
        pass


def _wait_foreground_job(procs: list, pgid: int, tty_fd: int | None) -> int | None:
    """Wait for a foreground job that holds the terminal (Unix, raw waitpid).

    Waits on the job's process group until every stage has exited or one
    stops. Returns the stop signal when the job stopped (Ctrl-Z), else
    None. Statuses consumed here are synced into each Popen's returncode
    (a later poll()/wait() would otherwise hit ECHILD and report 0).

    A stage that touched the terminal in the instant between its exec and
    the parent's tcsetpgrp handoff stops with SIGTTIN/SIGTTOU although its
    group now owns the terminal; that race is resumed, not reported.
    """
    by_pid = {p.pid: p for p in procs}
    while any(p.returncode is None for p in procs):
        try:
            pid, status = os.waitpid(-pgid, os.WUNTRACED)
        except ChildProcessError:
            # Nothing left in the group (a stage outside it, or already
            # reaped): fall back to plain waits.
            for p in procs:
                if p.returncode is None:
                    try:
                        p.wait()
                    except Exception:
                        pass
            break
        p = by_pid.get(pid)
        if p is None:
            continue
        if os.WIFSTOPPED(status):
            sig = os.WSTOPSIG(status)
            if (
                sig in (signal.SIGTTIN, signal.SIGTTOU)
                and tty_fd is not None
                and _tty_foreground(tty_fd) == pgid
            ):
                try:
                    os.killpg(pgid, signal.SIGCONT)
                except OSError:
                    pass
                continue
            return sig
        if os.WIFEXITED(status):
            p.returncode = os.WEXITSTATUS(status)
        elif os.WIFSIGNALED(status):
            p.returncode = -os.WTERMSIG(status)
    return None


def _note_foreground_end(returncode: int | None) -> None:
    """bash prints a newline after a foreground job killed by Ctrl-C, so
    the next prompt does not start on the ``^C`` line."""
    if returncode is not None and returncode == -int(signal.SIGINT):
        print(file=sys.stderr)


def _run_foreground_with_job_control(
    argv: list[str],
    stdout_f: Any,
    stderr_f: Any,
    stdin_f: Any,
    stderr_to_stdout: bool,
    set_exit_code: Any,
    jobs: list,
    next_job_id: int,
    cmd_text: str | None = None,
    display_name: str | None = None,
) -> tuple[bool, int]:
    """Run a foreground command with job control; on Ctrl+Z (SIGTSTP) add to jobs.

    Returns (used_job_control, next_job_id) — next_job_id is passed through
    for compatibility; job ids come from _next_free_job_id. Uses real
    stdout/stderr (no PIPE). The child is kept in the same session with its
    own process group so tcsetpgrp works. ``cmd_text`` is the command as
    typed (job notices), ``display_name`` the name for error reports.
    """
    tty_fd = sys.stdin.fileno()
    shell_pgrp = os.getpgrp()
    out_target = stdout_f or sys.stdout
    err_target = subprocess.STDOUT if stderr_to_stdout else (stderr_f or sys.stderr)
    # The child lands in its own process group (same session) so tcsetpgrp
    # works and Ctrl+Z reaches the job (_process_group_kwargs: native
    # process_group on 3.11+, preexec_fn only as the 3.10 fallback).
    try:
        proc = _spawn(
            subprocess.Popen,
            argv,
            shell=False,
            env=subprocess_env(),
            stdout=out_target,
            stderr=err_target,
            stdin=stdin_f or _safe_stdin(),
            text=True,
            **_process_group_kwargs(None),
        )
    except OSError as e:
        set_exit_code(_report_spawn_error(display_name or str(argv[0]), str(argv[0]), e))
        return (True, next_job_id)
    child_pgid = proc.pid
    if not _hand_terminal_to(tty_fd, child_pgid):
        proc.wait()
        set_exit_code(_exit_from_returncode(proc.returncode))
        return (True, next_job_id)
    cmd = cmd_text or " ".join(map(str, argv))
    try:
        stop_sig = _wait_foreground_job([proc], child_pgid, tty_fd)
    except KeyboardInterrupt:
        # The wait was interrupted (e.g. a signal to the shell): give the
        # terminal back and reap the child so the foreground process group
        # is never left dangling and no zombie survives. A child that will
        # not die within the grace period is left running (it lives in its
        # own process group); waiting forever here would wedge the shell.
        _restore_terminal_to_shell(tty_fd, shell_pgrp)
        try:
            proc.wait(timeout=1.0)
        except Exception:
            pass
        set_exit_code(130)
        raise
    _restore_terminal_to_shell(tty_fd, shell_pgrp)
    if stop_sig is not None:
        job_id = _next_free_job_id(jobs)
        jobs.append({
            "id": job_id,
            "procs": [proc],
            "cmd": cmd,
            "pgid": child_pgid,
            "stopped": True,
        })
        print(f"\n[{job_id}]+  Stopped                 {cmd}", file=sys.stderr)
        set_exit_code(128 + stop_sig)  # e.g. 146 (macOS) / 148 (Linux) for SIGTSTP
        return (True, next_job_id)
    _note_foreground_end(proc.returncode)
    set_exit_code(_exit_from_returncode(proc.returncode))
    return (True, next_job_id)


def _run_builtin_jobs(jobs: list) -> None:
    """Print the list of background jobs (id, pid, status, cmd)."""
    for j in jobs:
        procs = j.get("procs", [])
        pid = procs[0].pid if procs else "?"
        status = _job_display(procs, procs[0].pid if procs else None, j)
        print(f"[{j['id']}] {pid} {status} {j.get('cmd', '')}")


def _run_builtin_fg(jobs: list, set_exit_code: Any, job_spec: str | None = None) -> None:
    """Bring a job to foreground; wait and set exit code.

    job_spec: see _find_job. On Unix with job control, give the terminal to
    the job's process group, continue it (SIGCONT), and wait for every
    stage; a stop puts the job back in the list as Stopped. The exit code
    is the last stage's (bash pipeline rule).
    """
    job, idx = _find_job(jobs, job_spec)
    if job is None or idx < 0:
        print("pyshell: fg: no such job", file=sys.stderr)
        set_exit_code(1)
        return
    jobs.pop(idx)
    procs = job.get("procs", [])
    if not procs:
        set_exit_code(1)
        return
    pgid = job.get("pgid", procs[0].pid)
    if os.name != "nt" and _job_control_available() and pgid is not None:
        tty_fd = sys.stdin.fileno()
        shell_pgrp = os.getpgrp()
        if _hand_terminal_to(tty_fd, pgid):
            job["stopped"] = False
            try:
                os.killpg(pgid, signal.SIGCONT)
            except OSError:
                pass
            try:
                stop_sig = _wait_foreground_job(procs, pgid, tty_fd)
            except KeyboardInterrupt:
                # Interrupted while waiting: put the job back, give the
                # terminal to the shell, and re-raise.
                jobs.insert(min(idx, len(jobs)), job)
                _restore_terminal_to_shell(tty_fd, shell_pgrp)
                set_exit_code(130)
                raise
            _restore_terminal_to_shell(tty_fd, shell_pgrp)
            if stop_sig is not None:
                # Re-insert at the original position so `jobs` keeps a
                # stable order (append would move the job to the end).
                job["stopped"] = True
                jobs.insert(min(idx, len(jobs)), job)
                print(
                    f"\n[{job['id']}]+  Stopped                 {job.get('cmd', '')}",
                    file=sys.stderr,
                )
                set_exit_code(128 + stop_sig)
                return
            _note_foreground_end(_job_returncode(job))
            set_exit_code(_exit_from_returncode(_job_returncode(job)))
            return
        # Cannot take the terminal (e.g. different session): fall back to
        # waiting without the handoff.
    if os.name != "nt" and pgid is not None:
        # bash's fg always continues the job; a stopped job would otherwise
        # make the waits below hang forever.
        try:
            os.killpg(pgid, signal.SIGCONT)
        except OSError:
            pass
    for p in procs:
        try:
            p.wait()
        except Exception:
            pass
    set_exit_code(_exit_from_returncode(_job_returncode(job)))


def _run_builtin_bg(jobs: list, job_spec: str | None = None) -> str:
    """Resume a stopped job in the background. job_spec: see _find_job.

    On Unix sends SIGCONT to the job's process group and clears its
    recorded stop. Returns 'ok', 'no_job', or 'not_stopped'.
    """
    job, _ = _find_job(jobs, job_spec)
    if job is None:
        return "no_job"
    procs = job.get("procs", [])
    if not procs:
        return "no_job"
    pid = procs[0].pid
    if _job_status(procs, pid, job) != "stopped":
        return "not_stopped"
    pgid = job.get("pgid", pid)
    if os.name != "nt" and pgid is not None:
        try:
            os.killpg(pgid, signal.SIGCONT)
        except (ProcessLookupError, OSError):
            pass
    job["stopped"] = False
    # bash announces the resumed job (on stderr here, like every job notice).
    print(f"[{job['id']}]+ {job.get('cmd', '')} &", file=sys.stderr)
    return "ok"


def _parse_kill_signal(s: str) -> int | None:
    """Parse a signal spec (e.g. '9', 'KILL', 'SIGTERM', 'hup') to a signal
    number. None if invalid (unknown name or out-of-range number)."""
    s = s.strip().upper()
    if s.startswith("SIG"):
        s = s[3:]
    if not s:
        return None
    try:
        n = int(s)
    except ValueError:
        pass
    else:
        return n if 0 <= n < getattr(signal, "NSIG", 65) else None
    name = "SIG" + s
    if hasattr(signal, name) and isinstance(getattr(signal, name), int):
        return int(getattr(signal, name))
    return None


_KILL_USAGE = (
    "pyshell: kill: usage: kill [-s sigspec | -n signum | -sigspec] pid | %jobid ..."
    " or kill -l [sigspec]"
)

# Signals that must not be followed by SIGCONT when the target job is
# stopped (bash continues a stopped job so it can act on any other signal).
_NO_CONT_AFTER = frozenset(
    int(getattr(signal, n)) for n in ("SIGSTOP", "SIGTSTP", "SIGTTIN", "SIGTTOU", "SIGCONT")
    if hasattr(signal, n)
) | {0}


def _kill_list(args: list[str]) -> int:
    """`kill -l [sigspec ...]`: list signal names, or translate each spec
    (number → name, name → number; an exit status 128+N names signal N)."""
    sigs = sorted({int(s): s.name[3:] for s in signal.Signals}.items())
    if not args:
        print(" ".join(name for _num, name in sigs))
        return 0
    names = dict(sigs)
    rc = 0
    for a in args:
        if a.lstrip("-").isdigit():
            n = int(a)
            n = n - 128 if n > 128 else n
            if n in names:
                print(names[n])
                continue
        else:
            n2 = _parse_kill_signal(a)
            if n2 is not None:
                print(n2)
                continue
        print(f"pyshell: kill: {a}: invalid signal specification", file=sys.stderr)
        rc = 1
    return rc


def _run_builtin_kill(args: list[str], jobs: list, set_exit_code: Any) -> None:
    """kill [-s sigspec | -n signum | -sigspec] [--] pid | %jobid ... ; kill -l.

    bash rules: at most one leading signal option; an invalid signal spec
    or a missing option argument reports and sends nothing (exit 1); after
    the option every word is a target — a negative number is a process
    group. An invalid target is reported and skipped; the others are still
    signaled. Default signal is SIGTERM. A stopped job is continued after
    the signal so it can act on it.
    """
    args = [str(a) for a in args]
    if args and args[0] == "-l":
        set_exit_code(_kill_list(args[1:]))
        return
    sig: int = int(signal.SIGTERM)
    i = 0
    if args and args[0] in ("-s", "-n"):
        if len(args) < 2:
            print(f"pyshell: kill: {args[0]}: option requires an argument", file=sys.stderr)
            set_exit_code(1)
            return
        parsed = _parse_kill_signal(args[1])
        if parsed is None:
            print(f"pyshell: kill: {args[1]}: invalid signal specification", file=sys.stderr)
            set_exit_code(1)
            return
        sig = parsed
        i = 2
    elif args and args[0].startswith("-") and args[0] not in ("-", "--"):
        parsed = _parse_kill_signal(args[0][1:])
        if parsed is None:
            print(f"pyshell: kill: {args[0][1:]}: invalid signal specification", file=sys.stderr)
            set_exit_code(1)
            return
        sig = parsed
        i = 1
    if i < len(args) and args[i] == "--":
        i += 1
    targets = args[i:]
    if not targets:
        print(_KILL_USAGE, file=sys.stderr)
        set_exit_code(1)
        return
    any_fail = False
    for t in targets:
        t = t.strip()
        if t.startswith("%"):
            job, _ = _find_job(jobs, t)
            if job is None:
                print(f"pyshell: kill: {t}: no such job", file=sys.stderr)
                any_fail = True
                continue
            procs = job.get("procs", [])
            if not procs:
                any_fail = True
                continue
            pgid = job.get("pgid")
            if os.name != "nt" and pgid is not None:
                # Unix jobs (including pipeline stages) share one group.
                kill_targets = [-pgid]
            else:
                # Windows: signal every stage process by pid.
                kill_targets = [p.pid for p in procs]
            for pid_or_pgid in kill_targets:
                try:
                    os.kill(pid_or_pgid, sig)
                except ProcessLookupError:
                    any_fail = True
                except OSError as e:
                    print(f"pyshell: kill: {t}: {e.strerror or e}", file=sys.stderr)
                    any_fail = True
            if (
                os.name != "nt"
                and pgid is not None
                and job.get("stopped")
                and sig not in _NO_CONT_AFTER
            ):
                try:
                    os.killpg(pgid, signal.SIGCONT)
                except OSError:
                    pass
        else:
            try:
                pid = int(t)
            except ValueError:
                print(
                    f"pyshell: kill: {t}: arguments must be process or job IDs",
                    file=sys.stderr,
                )
                any_fail = True
                continue
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                print(f"pyshell: kill: ({pid}) - No such process", file=sys.stderr)
                any_fail = True
            except OSError as e:
                print(f"pyshell: kill: ({pid}) - {e.strerror or e}", file=sys.stderr)
                any_fail = True
    set_exit_code(1 if any_fail else 0)


def _is_expression_statement(tree: ast.AST) -> bool:
    """Return True if the AST is a module with a single Expr node."""
    if not isinstance(tree, ast.Module):
        return False
    if len(tree.body) != 1:
        return False
    node = tree.body[0]
    return isinstance(node, ast.Expr)


def _is_bare_name(tree: ast.AST) -> bool:
    """Return True if the AST is a bare name (identifier).

    Handles both module-mode trees (``ast.Name``) and eval-mode trees,
    where the Name is wrapped in ``ast.Expression`` — whose payload
    attribute is named ``body`` or ``value`` depending on the build.
    """
    if isinstance(tree, ast.Expression):
        tree = getattr(tree, "body", None) or getattr(tree, "value", None)
    return isinstance(tree, ast.Name)
