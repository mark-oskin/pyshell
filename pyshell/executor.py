"""Execute Python code and shell commands.

The Executor holds the Python namespace, aliases, jobs, prompt template,
and callbacks. It runs Python via run_python, and shell commands/pipelines
via run_command and run_pipeline. Redirects are applied in _apply_redirects.
"""

import ast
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
    expand_assignment_value,
    expand_command_argv,
    expand_redirect_path,
)
from pyshell.parser import parse_line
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
    "true", "false", "mkdir",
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


def _split_assignments(argv: list, env: dict) -> tuple[list[tuple[str, str]], list]:
    """Split leading ``NAME=value`` assignment words from a command's argv.

    Returns ``(assignments, rest)``: each assignment is a (name, expanded
    value) pair, values expanded quote-aware but never globbed or word-split
    (bash rule). The first word that is not an assignment ends the run, so
    ``cmd X=1`` leaves ``X=1`` as a plain argument. An empty argv yields
    ``([], argv)``.
    """
    n = 0
    while n < len(argv) and _ASSIGN_RE.match(str(argv[n])):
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
                "status": _job_status(procs, pid),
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
                rc = procs[0].returncode
                # bash distinguishes normal exit from death by signal.
                state = _finished_state(rc)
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
          the environment does not — like bash, children see it only via
          ``export``, which does not exist yet). Redirects still apply and
          ``$?`` is set to 0 (``X=1 > f`` creates/truncates f).
        * Assignments before a command → per-command environment prefixes that
          join only that command's environment and do not persist.
        * Assignment to a shell-managed name (``sys``, ``shell``,
          ``last_exit_code``) is refused: report on stderr, exit 1.

        Args and return value: as for _run_command_impl (same contract).
        """
        if not argv:
            return self._run_command_impl(argv, redirects, background)
        env = self._get_namespace()
        assigns, rest = _split_assignments(argv, env)
        if not assigns:
            return self._run_command_impl(argv, redirects, background)
        for name, _value in assigns:
            if name in _SHELL_MANAGED_NAMESPACE:
                print(
                    f"pyshell: cannot assign to shell-managed name: {name}",
                    file=sys.stderr,
                )
                self._set_exit_code(1)
                return None
        if not rest:
            # Bare assignment(s): shell variables in the shared namespace.
            for name, value in assigns:
                env[name] = value
            # Delegate with no command so a bare redirect still applies.
            return self._run_command_impl([], redirects, background)
        # Prefix form: the assignments join the command's environment for its
        # duration and do not persist (bash). Every spawn path builds its env
        # from os.environ at spawn time (subprocess_env()), and children copy
        # it then — so a temporary os.environ update covers foreground,
        # background, job control, and builtins alike.
        saved = {name: os.environ.get(name) for name, _value in assigns}
        try:
            for name, value in assigns:
                os.environ[name] = value
            return self._run_command_impl(rest, redirects, background)
        finally:
            for name, old in saved.items():
                if old is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = old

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
        redirects = redirects or []
        if not argv:
            # A bare redirect with no command still applies (bash: `> f`
            # creates or truncates f; `< f` fails when f is unreadable).
            if redirects:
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
        env = self._get_namespace()
        argv = expand_command_argv(argv, env)
        redirects = [(op, expand_redirect_path(path, env)) for op, path in redirects]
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
        argv = resolve_command_argv(argv)
        if argv is None:
            self._set_exit_code(127)
            print(f"pyshell: command not found: {name}", file=sys.stderr)
            return None
        try:
            stdout_f, stderr_f, stdin_f, stderr_to_stdout = _apply_redirects(redirects)
        except OSError as e:
            _report_redirect_error(e)
            self._set_exit_code(1)
            return None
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
                    "args": argv,
                    "shell": False,
                    "env": subprocess_env(),
                    "stdout": bg_stdout,
                    "stderr": stderr_f if not stderr_to_stdout else subprocess.STDOUT,
                    "stdin": stdin_f or subprocess.DEVNULL,
                    "text": True,
                }
                if os.name != "nt":
                    popen_kwargs.update(_process_group_kwargs(None))
                else:
                    popen_kwargs["creationflags"] = (
                        subprocess.CREATE_NEW_PROCESS_GROUP
                    )
                proc = subprocess.Popen(**popen_kwargs)  # type: ignore[arg-type]
                job_id = self._next_job_id
                self._next_job_id += 1
                job = {"id": job_id, "procs": [proc], "cmd": " ".join(argv)}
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
            use_pipe_stderr = (
                not stderr_to_stdout
                and (stderr_f is None and not _has_fileno(sys.stderr))
            )
            if (
                _job_control_available()
                and not use_pipe_stdout
                and not use_pipe_stderr
            ):
                _, self._next_job_id = _run_foreground_with_job_control(
                    argv,
                    stdout_f,
                    stderr_f,
                    stdin_f,
                    stderr_to_stdout,
                    self._set_exit_code,
                    self._jobs,
                    self._next_job_id,
                )
                return None
            try:
                proc = subprocess.run(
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
                if use_pipe_stdout and proc.stdout:
                    sys.stdout.write(proc.stdout)
                if use_pipe_stderr and proc.stderr:
                    sys.stderr.write(proc.stderr)
                self._set_exit_code(_exit_from_returncode(proc.returncode))
            except KeyboardInterrupt:
                self._set_exit_code(130)
                raise
        except FileNotFoundError:
            self._set_exit_code(127)
            print(f"pyshell: command not found: {name}", file=sys.stderr)
            return None
        except PermissionError:
            self._set_exit_code(126)
            print(f"pyshell: permission denied: {name}", file=sys.stderr)
            return None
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
            stdout_f, stderr_f, stdin_f, stderr_to_stdout = _apply_redirects(redirects)
        except OSError as e:
            _report_redirect_error(e)
            self._set_exit_code(1)
            return None
        old_stdout, old_stderr, old_stdin = sys.stdout, sys.stderr, sys.stdin
        if stdout_f is not None:
            sys.stdout = stdout_f
        if stderr_to_stdout:
            sys.stderr = stdout_f if stdout_f is not None else old_stdout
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
                if not os.path.isdir(path):
                    print(f"pyshell: pushd: {path}: Not a directory", file=sys.stderr)
                    self._set_exit_code(1)
                    return None
                self._dir_stack.append(cwd)
                os.environ["OLDPWD"] = cwd  # bash: pushd updates OLDPWD too
                os.chdir(path)
                update_pwd_env()
            else:
                if not self._dir_stack:
                    print("pyshell: pushd: directory stack empty", file=sys.stderr)
                    self._set_exit_code(1)
                    return None
                target = self._dir_stack[-1]
                self._dir_stack[-1] = cwd
                os.environ["OLDPWD"] = cwd
                os.chdir(target)
                update_pwd_env()
            self._set_exit_code(0)
            return None
        if name == "popd":
            if not self._dir_stack:
                print("pyshell: popd: directory stack empty", file=sys.stderr)
                self._set_exit_code(1)
                return None
            target = self._dir_stack.pop()
            os.environ["OLDPWD"] = os.getcwd()
            os.chdir(target)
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
                    segments, redirects, segment_redirects=segment_redirects
                )
        stage_redirects = _normalize_stage_redirects(segments, redirects, segment_redirects)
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
                stage_redir = stage_redirects[i] if i < len(stage_redirects) else []
                try:
                    stdout_f, stderr_f, stdin_f, stderr_to_stdout = _apply_redirects(stage_redir)
                except OSError as e:
                    _report_redirect_error(e)
                    self._set_exit_code(1)
                    return None
                opened_streams.extend(f for f in (stdout_f, stderr_f, stdin_f) if f is not None)
                if segment_python is not None and i < len(segment_python):
                    is_python_stage = segment_python[i]
                else:
                    is_python_stage = (
                        bool(seg_text) and parse_line(seg_text)[0] == "python"
                    )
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
                    last_stdout = self._run_python_pipeline_stage(
                        seg_text,
                        stdin_text,
                        stream_in,
                    )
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
                # Shell-side assignment (bash convenience): leading NAME=...
                # words are a per-stage environment prefix, not a command.
                # The builtin branch below re-dispatches the raw segment
                # through run_command, whose wrapper applies the same split;
                # here it matters for classification and for the external
                # spawn's env.
                stage_assigns, argv = _split_assignments(argv, env)
                argv = expand_command_argv(argv, env)
                if not argv:
                    # All-assignment stage: bash runs every stage in a
                    # subshell, so the variable dies with the stage — a
                    # silent no-op that keeps the chain unbroken.
                    _close_stream(chain_stream)
                    chain_stream = None
                    chain_proc = None
                    last_stdout = ""
                    last_code = 0
                    continue
                name, args = argv[0], argv[1:]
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
                if name in BUILTIN_NAMES or name == ".":
                    # Shell builtins run as pipeline stages too: bash runs
                    # every stage in a subshell with the pipe wired up. Run
                    # the builtin with stdout captured so its output feeds
                    # the next stage. `exit` in a stage ends the stage, not
                    # the shell (SystemExit is contained here). The raw
                    # (pre-expansion) argv goes to run_command, which does
                    # its own expansion exactly once.
                    buf = io.StringIO()
                    old_stdout = sys.stdout
                    old_stdin = sys.stdin
                    chain_in = chain_stream
                    sys.stdout = buf
                    if chain_in is not None:
                        # Stream the producer's output into the builtin's
                        # stdin (an env-fallthrough subprocess inherits it via
                        # _safe_stdin). Closing the pipe after the dispatch
                        # SIGPIPEs the producer, so `yes | pwd` returns
                        # instead of hanging.
                        sys.stdin = chain_in
                        chain_stream = None
                        chain_proc = None
                    stage_exit: int | None = None
                    try:
                        ret = self.run_command(list(segments[i]))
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
                    elif is_last and last_stdout:
                        try:
                            sys.stdout.write(last_stdout)
                            if hasattr(sys.stdout, "flush"):
                                sys.stdout.flush()
                        except OSError:
                            pass
                    continue
                resolved = resolve_command_argv(argv)
                if resolved is None:
                    # A deferred producer's pipe is closed so it dies of
                    # SIGPIPE rather than blocking on a stage that never runs.
                    _close_stream(chain_stream)
                    chain_stream = None
                    chain_proc = None
                    last_code = 127
                    self._set_exit_code(127)
                    print(f"pyshell: command not found: {name}", file=sys.stderr)
                    break
                is_first = i == 0
                out_target = stdout_f or sys.stdout
                # When capturing (command substitution uses a pipe, not the real stdout), don't pass sys.stderr to Popen (Windows can close it).
                capturing = out_target is not getattr(sys, "__stdout__", sys.stdout) or not _has_fileno(out_target)
                use_pipe_for_last = is_last and not _has_fileno(out_target)
                # Decide before launching whether this stage's output can be
                # deferred: a non-last stage whose successor consumes it as a
                # stream (fd chain) is launched without communicating, so an
                # infinite producer never blocks the pipeline. The peek is
                # safe here — an external stage cannot mutate the namespace
                # or cwd before the next stage's own (still lazy) expansion.
                next_kind = self._peek_stage_kind(
                    segments, i + 1, env, segment_sources, segment_python
                )
                defer = (not is_last) and next_kind in _STREAM_CONSUMERS
                proc_stdin: Any = None
                chain_in = chain_stream
                if stdin_f is not None:
                    proc_stdin = stdin_f
                elif chain_in is not None:
                    proc_stdin = chain_in
                elif last_stdout is not None:
                    proc_stdin = subprocess.PIPE
                else:
                    proc_stdin = subprocess.DEVNULL if (capturing and is_first) else _safe_stdin()
                # When passing our capture pipe to the last stage, pass a duplicate fd so
                # communicate() does not close the original (which is sys.stdout in _run_and_capture).
                if not is_last and stdout_f is not None:
                    # A non-last stage's own redirect consumes its output;
                    # the pipe to the next stage carries nothing (bash).
                    proc_stdout: Any = stdout_f
                    close_proc_stdout = False
                elif is_last and not use_pipe_for_last and capturing:
                    dup_fd = os.dup(out_target.fileno())
                    proc_stdout = open(
                        dup_fd, "w", encoding=getattr(out_target, "encoding", None) or "utf-8"
                    )
                    close_proc_stdout = True
                else:
                    proc_stdout = (
                        subprocess.PIPE
                        if (not is_last or use_pipe_for_last)
                        else out_target
                    )
                    close_proc_stdout = False
                if capturing:
                    proc_stderr = subprocess.PIPE
                elif stderr_to_stdout:
                    proc_stderr = subprocess.STDOUT
                elif stderr_f is not None:
                    proc_stderr = stderr_f
                else:
                    proc_stderr = sys.stderr
                stage_env = subprocess_env()
                if stage_assigns:
                    # Per-stage environment prefixes (shell-side assignment):
                    # they join this stage's env only, never the shell's.
                    stage_env.update(dict(stage_assigns))
                try:
                    proc = subprocess.Popen(
                        resolved,
                        stdin=proc_stdin,
                        stdout=proc_stdout,
                        stderr=proc_stderr,
                        env=stage_env,
                        text=True,
                    )
                    if chain_in is not None:
                        # The child holds its own dup of the producer's pipe;
                        # close ours so the producer sees EOF/SIGPIPE when the
                        # chain ends (and so this frame pins nothing open).
                        _close_stream(chain_in)
                        chain_stream = None
                        chain_proc = None
                    if defer:
                        # Launched, not waited on: chain stdout into the next
                        # stage (or drop it) and reap in the finally.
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
                    else:
                        # Feed prior-stage output through communicate(input=...) so
                        # large data cannot deadlock on a pre-write to the child.
                        stdin_data = (
                            last_stdout
                            if last_stdout is not None and proc_stdin == subprocess.PIPE
                            else None
                        )
                        try:
                            out, err = proc.communicate(input=stdin_data)
                        finally:
                            if close_proc_stdout:
                                proc_stdout.close()
                        if capturing and err:
                            try:
                                sys.stderr.write(err)
                                sys.stderr.flush()
                            except OSError:
                                pass  # e.g. stderr closed on Windows when capturing
                        last_stdout = out or ""
                        if use_pipe_for_last and last_stdout:
                            out_target.write(last_stdout)
                            if hasattr(out_target, "flush"):
                                out_target.flush()
                        last_code = _exit_from_returncode(proc.returncode)
                except FileNotFoundError:
                    last_code = 127
                    self._set_exit_code(127)
                    print(f"pyshell: command not found: {name}", file=sys.stderr)
                    break
                except KeyboardInterrupt:
                    last_code = 130
                    self._set_exit_code(130)
                    raise
            self._set_exit_code(last_code)
            return None
        except KeyboardInterrupt:
            self._set_exit_code(130)
            raise
        finally:
            _close_stream(chain_stream)
            for p in chain_procs:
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
                try:
                    f.close()
                except OSError:
                    pass

    def _run_pipeline_background(
        self, segments: list, redirects: Redirects, segment_redirects: list[Redirects] | None = None
    ) -> None:
        """Start an all-external pipeline as one background job; do not wait.

        Stages are chained with pipes and the job holds every stage process.
        On Unix all stages join one process group (the first stage's pid), so
        fg/bg/kill act on the whole job; on Windows stages are signaled by pid.
        An unresolvable stage keeps the 127 exit code. Each stage applies its
        own redirects; legacy callers that pass a single ``redirects`` list
        keep the old wiring (stdin to the first stage, stdout/stderr to the
        last).
        """
        env = self._get_namespace()
        stage_redirects = _normalize_stage_redirects(segments, redirects, segment_redirects)
        procs: list[Any] = []
        prev_out: Any = None  # previous stage's stdout pipe feeding this stdin
        group_pid: int | None = None  # unix: the job's shared process group
        first = True
        code = 0
        for i, argv in enumerate(segments):
            stage_redir = stage_redirects[i] if i < len(stage_redirects) else []
            if not argv:
                _close_stream(prev_out)
                prev_out = None
                continue
            stage_assigns, argv = _split_assignments(argv, env)
            argv = expand_command_argv(argv, env)
            if not argv:
                # All-assignment stage: the variable dies with the stage
                # (bash runs stages in subshells) — keep the chain unbroken
                # so the next stage reads EOF, like the true/false no-op.
                _close_stream(prev_out)
                prev_out = subprocess.DEVNULL
                continue
            name = argv[0]
            if name in ("true", "false"):
                # No-op stages need no process; keep the chain unbroken and
                # still create/truncate their redirect targets (bash:
                # `true > f | cat &` creates f).
                _close_stream(prev_out)
                prev_out = subprocess.DEVNULL
                try:
                    no_op = _apply_redirects(stage_redir)
                except OSError as e:
                    _report_redirect_error(e)
                    self._set_exit_code(1)
                    return None
                for f in no_op[:3]:
                    _close_stream(f)
                continue
            try:
                stdout_f, stderr_f, stdin_f, stderr_to_stdout = _apply_redirects(stage_redir)
            except OSError as e:
                _report_redirect_error(e)
                self._set_exit_code(1)
                return None
            try:
                is_last = i == len(segments) - 1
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
                    print(f"pyshell: command not found: {name}", file=sys.stderr)
                    code = 127
                    _close_stream(prev_out)
                    prev_out = None
                    break
                stage_env = subprocess_env()
                if stage_assigns:
                    # Per-stage environment prefixes (shell-side assignment).
                    stage_env.update(dict(stage_assigns))
                kwargs: dict[str, Any] = {
                    "args": resolved,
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
                proc = subprocess.Popen(**kwargs)  # type: ignore[arg-type]
                procs.append(proc)
                if os.name != "nt" and group_pid is None:
                    group_pid = proc.pid
                # The parent's copy of the previous stage's pipe read end:
                # the child already holds its own dup, so close ours — an
                # unread, never-closed read end leaks fds and blocks a writer
                # forever when no child consumes it (`yes | true &`).
                _close_stream(prev_out)
                prev_out = (
                    proc.stdout
                    if (not is_last and proc_stdout is subprocess.PIPE)
                    else None
                )
                first = False
            finally:
                for f in (stdout_f, stderr_f, stdin_f):
                    if f is not None:
                        try:
                            f.close()
                        except OSError:
                            pass
        _close_stream(prev_out)
        if procs:
            job_id = self._next_job_id
            self._next_job_id += 1
            job: dict[str, Any] = {
                "id": job_id,
                "procs": procs,
                "cmd": " ".join(" ".join(map(str, a)) for a in segments if a),
            }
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
    if not data:
        return
    try:
        dest.write(data)
        dest.flush()
    except Exception:
        pass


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


def _apply_redirects(redirects: Redirects) -> tuple[Any, Any, Any, bool]:
    """Open files or pipes for redirect ops; return streams for subprocess.

    Redirects are honored in order, so bash ordering semantics hold:
    ``cmd 2>&1 > f`` sends stderr to the terminal and stdout to f, while
    ``cmd > f 2>&1`` sends both to f; a later ``2>`` file overrides an
    earlier ``2>&1``.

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
        (stdout_f, stderr_f, stdin_f, stderr_to_stdout). Unset streams are None.

    Raises:
        OSError: if a redirect target cannot be opened. Streams opened for
            earlier ops in the same list are closed before re-raising, so a
            partially-applied redirect set never leaks fds. Callers report the
            error and abort the command with exit code 1 (bash semantics).
    """
    stdout_f: Any = None
    stderr_f: Any = None
    stdin_f: Any = None
    opened: list[Any] = []  # every stream opened here, for cleanup on failure
    last_stderr_op: str | None = None  # None | "file" | "dup"
    dup_to_terminal = False  # a 2>&1 came before a later stdout redirect
    try:
        for op, path in redirects:
            if op in (">", "1>"):
                stdout_f = open(path, "w", encoding="utf-8")
                opened.append(stdout_f)
                if last_stderr_op == "dup":
                    dup_to_terminal = True
            elif op in (">>", "1>>"):
                stdout_f = open(path, "a", encoding="utf-8")
                opened.append(stdout_f)
                if last_stderr_op == "dup":
                    dup_to_terminal = True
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
                stderr_f = open(path, "w", encoding="utf-8")
                opened.append(stderr_f)
                last_stderr_op = "file"
            elif op == "2>>":
                stderr_f = open(path, "a", encoding="utf-8")
                opened.append(stderr_f)
                last_stderr_op = "file"
            elif op == "2>&1":
                last_stderr_op = "dup"
                dup_to_terminal = False
            elif op in (">&2", "1>&2"):
                # stdout → stderr (bash: dup). Share the already-opened
                # stderr file when there is one; otherwise duplicate the
                # real stderr fd so the caller gets an ordinary closable
                # stream (never sys.stderr itself, which must stay open).
                if stderr_f is not None:
                    stdout_f = stderr_f
                else:
                    stdout_f = open(os.dup(2), "w", encoding="utf-8")
                    opened.append(stdout_f)
            else:
                m = _DUP_ANY_RE.match(op)
                if m is not None and (m.group(1) or "1") == m.group(2):
                    pass  # self-dup (>&1, 1>&1, 2>&2): bash no-op, accept silently
                else:
                    print(f"pyshell: warning: unsupported redirect: {op}", file=sys.stderr)
    except OSError:
        for f in opened:
            try:
                f.close()
            except OSError:
                pass
        raise
    stderr_to_stdout = last_stderr_op == "dup" and not dup_to_terminal
    return (stdout_f, stderr_f, stdin_f, stderr_to_stdout)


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


def _process_stopped(proc: Any) -> bool:
    """True if proc is stopped (Unix only). Uses WNOHANG so does not block.

    A raw waitpid on a Popen-managed child can consume its termination
    status, after which CPython's poll()/wait() falls back to reporting 0
    (ECHILD) — losing the real exit code. When this consumes an exit or
    signal status it syncs it into proc.returncode so the Popen keeps
    reporting the truth. Stop detection is one-shot per stop event: a
    child that stays stopped reports False on later calls (waitpid has no
    new status to hand out), which `jobs` degrades to 'running'.
    """
    if not hasattr(os, "WIFSTOPPED"):
        return False
    try:
        pid, st = os.waitpid(proc.pid, os.WNOHANG | os.WUNTRACED)
    except (ChildProcessError, OSError):
        return False
    if pid != proc.pid:
        return False  # WNOHANG: no status change yet, child still alive
    if os.WIFSTOPPED(st):
        return True
    if os.WIFEXITED(st):
        proc.returncode = os.WEXITSTATUS(st)
    elif os.WIFSIGNALED(st):
        proc.returncode = -os.WTERMSIG(st)
    return False


def _job_status(procs: list, pid: int | None) -> str:
    """Return 'running', 'stopped', or 'done' for a job's processes."""
    if not procs or pid is None:
        return "done"
    if all(p.poll() is not None for p in procs):
        return "done"
    if procs[0].poll() is None:
        target = next((p for p in procs if p.pid == pid), None)
        stopped = target is not None and hasattr(os, "WIFSTOPPED") and _process_stopped(target)
        return "stopped" if stopped else "running"
    return "running"  # first stage finished; later stages still going


def _finished_state(rc: int | None) -> str:
    """Bash-style notice word for a finished job: signal death vs normal exit."""
    return "Terminated" if rc is not None and rc < 0 else "Done"


def _job_display(procs: list, pid: int | None) -> str:
    """User-facing job status word for the jobs table.

    Two vocabularies by design: the shell.jobs() API and internal logic keep
    the lowercase contract ('running'/'stopped'/'done', _job_status); user-
    facing text uses bash's capitalized words ("Done"/"Terminated" for
    finished jobs, "Running"/"Stopped" otherwise) so the jobs table and the
    prune notices never disagree.
    """
    status = _job_status(procs, pid)
    if status == "done":
        return _finished_state(procs[0].returncode if procs else None)
    return status.capitalize()


def _find_job(jobs: list, spec: str | None) -> tuple[dict[str, Any] | None, int]:
    """Resolve job spec to (job, index). spec: None or '' = last; '%n' or 'n' = job id n. Index -1 if not found."""
    if not jobs:
        return (None, -1)
    if not spec or spec.strip() == "":
        return (jobs[-1], len(jobs) - 1)
    s = spec.strip()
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


def _restore_terminal_to_shell(tty_fd: int, shell_pgrp: int) -> None:
    """Give the terminal back to the shell (call before returning to prompt)."""
    old_sigttou = None
    try:
        old_sigttou = signal.signal(signal.SIGTTOU, signal.SIG_IGN)
    except (AttributeError, ValueError):
        pass
    try:
        os.tcsetpgrp(tty_fd, shell_pgrp)
    finally:
        if old_sigttou is not None:
            signal.signal(signal.SIGTTOU, old_sigttou)


def _run_foreground_with_job_control(
    argv: list[str],
    stdout_f: Any,
    stderr_f: Any,
    stdin_f: Any,
    stderr_to_stdout: bool,
    set_exit_code: Any,
    jobs: list,
    next_job_id: int,
) -> tuple[bool, int]:
    """Run a foreground command with job control; on Ctrl+Z (SIGTSTP) add to jobs.
    Returns (used_job_control, next_job_id). Uses real stdout/stderr (no PIPE).
    Child is kept in same session with its own process group so tcsetpgrp works.
    """
    tty_fd = sys.stdin.fileno()
    shell_pgrp = os.getpgrp()
    out_target = stdout_f or sys.stdout
    err_target = subprocess.STDOUT if stderr_to_stdout else (stderr_f or sys.stderr)
    # The child lands in its own process group (same session) so tcsetpgrp
    # works and Ctrl+Z reaches the job (_process_group_kwargs: native
    # process_group on 3.11+, preexec_fn only as the 3.10 fallback).
    proc = subprocess.Popen(
        argv,
        shell=False,
        env=subprocess_env(),
        stdout=out_target,
        stderr=err_target,
        stdin=stdin_f or _safe_stdin(),
        text=True,
        **_process_group_kwargs(None),
    )
    child_pgid = proc.pid
    old_sigttou = None
    try:
        old_sigttou = signal.signal(signal.SIGTTOU, signal.SIG_IGN)
    except (AttributeError, ValueError):
        pass
    try:
        os.tcsetpgrp(tty_fd, child_pgid)
    except OSError:
        if old_sigttou is not None:
            signal.signal(signal.SIGTTOU, old_sigttou)
        proc.wait()
        set_exit_code(_exit_from_returncode(proc.returncode))
        return (True, next_job_id)
    if old_sigttou is not None:
        signal.signal(signal.SIGTTOU, old_sigttou)

    try:
        while True:
            try:
                _pid, status = os.waitpid(proc.pid, os.WUNTRACED)
            except ChildProcessError:
                break
            if os.WIFSTOPPED(status):
                job_id = next_job_id
                next_job_id += 1
                jobs.append({
                    "id": job_id,
                    "procs": [proc],
                    "cmd": " ".join(argv),
                    "pgid": child_pgid,
                })
                try:
                    old_sigttou = signal.signal(signal.SIGTTOU, signal.SIG_IGN)
                except (AttributeError, ValueError):
                    old_sigttou = None
                try:
                    os.tcsetpgrp(tty_fd, shell_pgrp)
                finally:
                    if old_sigttou is not None:
                        signal.signal(signal.SIGTTOU, old_sigttou)
                print(
                    f"[{job_id}]+  Stopped                 {' '.join(argv)}",
                    file=sys.stderr,
                )
                set_exit_code(128 + signal.SIGTSTP)  # e.g. 146 (macOS) / 148 (Linux)
                return (True, next_job_id)
            if os.WIFEXITED(status):
                _restore_terminal_to_shell(tty_fd, shell_pgrp)
                code = os.WEXITSTATUS(status)
                # Sync the consumed status into the Popen: a later
                # poll()/wait() would otherwise hit ECHILD and report 0.
                proc.returncode = code
                set_exit_code(code)
                return (True, next_job_id)
            if os.WIFSIGNALED(status):
                _restore_terminal_to_shell(tty_fd, shell_pgrp)
                sig = os.WTERMSIG(status)
                proc.returncode = -sig
                set_exit_code(128 + sig)
                return (True, next_job_id)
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
    return (True, next_job_id)


def _run_builtin_jobs(jobs: list) -> None:
    """Print the list of background jobs (id, pid, status, cmd)."""
    for j in jobs:
        procs = j.get("procs", [])
        pid = procs[0].pid if procs else "?"
        status = _job_display(procs, procs[0].pid if procs else None)
        print(f"[{j['id']}] {pid} {status} {j.get('cmd', '')}")


def _run_builtin_fg(jobs: list, set_exit_code: Any, job_spec: str | None = None) -> None:
    """Bring a job to foreground; wait and set exit code.
    job_spec: None or '' = most recent; '%n' or 'n' = job id n.
    On Unix with job control, give terminal to job's process group and send SIGCONT if stopped.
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
    proc = procs[0]
    pgid = job.get("pgid", proc.pid)
    if os.name != "nt" and _job_control_available() and pgid is not None:
        tty_fd = sys.stdin.fileno()
        shell_pgrp = os.getpgrp()
        old_sigttou = None
        try:
            old_sigttou = signal.signal(signal.SIGTTOU, signal.SIG_IGN)
        except (AttributeError, ValueError):
            pass
        try:
            try:
                os.tcsetpgrp(tty_fd, pgid)
                try:
                    os.kill(-pgid, signal.SIGCONT)
                except (ProcessLookupError, OSError):
                    pass
            except OSError:
                # Cannot take terminal / change foreground group (e.g. different session);
                # fall back to waiting without job-control handoff.
                if old_sigttou is not None:
                    signal.signal(signal.SIGTTOU, old_sigttou)
                proc.wait()
                set_exit_code(_exit_from_returncode(proc.returncode))
                return
        finally:
            if old_sigttou is not None:
                signal.signal(signal.SIGTTOU, old_sigttou)
        try:
            while True:
                try:
                    _, status = os.waitpid(proc.pid, os.WUNTRACED)
                except ChildProcessError:
                    break
                if os.WIFSTOPPED(status):
                    # Re-insert at the original position so `jobs` keeps a
                    # stable order (append would move the job to the end).
                    jobs.insert(min(idx, len(jobs)), job)
                    _restore_terminal_to_shell(tty_fd, shell_pgrp)
                    print(
                        f"[{job['id']}]+  Stopped                 {job.get('cmd', '')}",
                        file=sys.stderr,
                    )
                    set_exit_code(128 + signal.SIGTSTP)
                    return
                if os.WIFEXITED(status):
                    _restore_terminal_to_shell(tty_fd, shell_pgrp)
                    for p in procs[1:]:  # pipeline job: reap the other stages too
                        try:
                            p.wait()
                        except Exception:
                            pass
                    code = os.WEXITSTATUS(status)
                    # Sync the consumed status into the Popen (ECHILD would
                    # otherwise make a later poll() report 0).
                    proc.returncode = code
                    set_exit_code(code)
                    return
                if os.WIFSIGNALED(status):
                    _restore_terminal_to_shell(tty_fd, shell_pgrp)
                    for p in procs[1:]:
                        try:
                            p.wait()
                        except Exception:
                            pass
                    proc.returncode = -os.WTERMSIG(status)
                    set_exit_code(128 + os.WTERMSIG(status))
                    return
        except KeyboardInterrupt:
            # Interrupted while waiting: put the job back, give the terminal
            # to the shell, reap what we can, and re-raise.
            jobs.insert(min(idx, len(jobs)), job)
            _restore_terminal_to_shell(tty_fd, shell_pgrp)
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass
            set_exit_code(130)
            raise
    for p in procs:
        try:
            p.wait()
            set_exit_code(_exit_from_returncode(p.returncode))
        except Exception:
            pass


def _run_builtin_bg(jobs: list, job_spec: str | None = None) -> str:
    """Resume a stopped job in the background. job_spec: None or '' = most recent; '%n' or 'n' = job id n.
    On Unix sends SIGCONT to the job's process group. Returns 'ok', 'no_job', or 'not_stopped'."""
    job, _ = _find_job(jobs, job_spec)
    if job is None:
        return "no_job"
    procs = job.get("procs", [])
    if not procs:
        return "no_job"
    pid = procs[0].pid
    status = _job_status(procs, pid)
    if status != "stopped":
        return "not_stopped"
    pgid = job.get("pgid", pid)
    if os.name != "nt" and pgid is not None:
        try:
            os.kill(-pgid, signal.SIGCONT)
        except (ProcessLookupError, OSError):
            pass
    return "ok"


def _parse_kill_signal(s: str) -> int | None:
    """Parse a signal spec (e.g. '9', 'KILL', 'SIGTERM') to signal number. None if invalid."""
    s = s.strip().upper()
    if s.startswith("SIG"):
        s = s[3:]
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        pass
    name = "SIG" + s
    if hasattr(signal, name):
        return int(getattr(signal, name))
    return None


def _run_builtin_kill(args: list[str], jobs: list, set_exit_code: Any) -> None:
    """kill [-signal] pid | %jobid [...]. Default signal is SIGTERM."""
    sig = signal.SIGTERM
    targets = []
    i = 0
    while i < len(args):
        a = args[i]
        if a.startswith("-"):
            spec = a[1:].lstrip()
            if spec and (parsed := _parse_kill_signal(spec)) is not None:
                sig = parsed
                i += 1
                continue
        targets.append(a)
        i += 1
    if not targets:
        print("pyshell: kill: usage: kill [-signal] pid | %jobid [...]", file=sys.stderr)
        set_exit_code(1)
        return
    any_fail = False
    for t in targets:
        t = t.strip()
        if t.startswith("%"):
            try:
                jid = int(t[1:].strip())
            except ValueError:
                print(f"pyshell: kill: invalid job id: {t}", file=sys.stderr)
                any_fail = True
                continue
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
                    print(f"pyshell: kill: {e}", file=sys.stderr)
                    any_fail = True
        else:
            try:
                pid = int(t)
            except ValueError:
                print(f"pyshell: kill: invalid pid: {t}", file=sys.stderr)
                any_fail = True
                continue
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                print(f"pyshell: kill: {pid}: no such process", file=sys.stderr)
                any_fail = True
            except OSError as e:
                print(f"pyshell: kill: {e}", file=sys.stderr)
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
