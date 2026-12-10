"""Execute Python code and shell commands.

The Executor holds the Python namespace, aliases, jobs, prompt template,
and callbacks. It runs Python via run_python, and shell commands/pipelines
via run_command and run_pipeline. Redirects are applied in _apply_redirects.
"""

import ast
import io
import os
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
)
from pyshell.expansion import expand_command_argv, expand_redirect_path
from pyshell.parser import parse_line
from pyshell.command_resolve import lookup_command, resolve_command_argv
from pyshell.subprocess_env import subprocess_env

# Type for redirect list: (op, path or None for 2>&1)
Redirects = list[tuple[str, str | None]]

BUILTIN_NAMES = frozenset({
    "cd", "pwd", "exit", "env", "run", "run_capture", "history", "alias", "unalias",
    "prompt", "help", "jobs", "fg", "bg", "kill", "pushd", "popd", "dirs", "source", "type", "which",
    "true", "false", "mkdir",
}) | (frozenset({"ls", "dir", "cat", "echo"}) if os.name == "nt" else frozenset())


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
        if "PATH" not in self._namespace:
            for k, v in os.environ.items():
                # Environment variables must not shadow builtins or other
                # namespace entries (e.g. an env var named "cd").
                if k not in self._namespace:
                    self._namespace[k] = v
        if "sys" not in self._namespace:
            self._namespace["sys"] = sys
        # Expose last command exit code (updated after each command/pipeline)
        self._namespace["last_exit_code"] = self._last_exit_code
        if self._shell_helper is not None:
            self._namespace["shell"] = self._shell_helper
        return self._namespace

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
                state = "Terminated" if rc is not None and rc < 0 else "Done"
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
            raise SyntaxError(f"Invalid Python: {e}") from e

        if _is_expression_statement(tree):
            tree = ast.parse(original_line.strip(), mode="eval")
            value = eval(compile(tree, "<pyshell>", "eval"), ns)
            # Bare name that is callable → call it (e.g. pwd → pwd())
            if callable(value) and _is_bare_name(tree):
                value = value()
            return value
        # Statement(s)
        exec(compile(tree, "<pyshell>", "exec"), ns)
        return None

    def _run_python_pipeline_stage(self, source: str, stdin_text: str | None) -> str:
        """Run a Python pipeline stage; return captured stdout for the next stage.

        A reader thread drains the output pipe while the stage runs, so large
        output cannot deadlock; the thread owns and closes the read end on
        every path (including SystemExit and stage errors).
        """
        enc = getattr(sys.stdout, "encoding", None) or "utf-8"
        rfd, wfd = os.pipe()
        out_buf = open(wfd, "w", encoding=enc)  # noqa: SIM115
        old_stdin = sys.stdin
        old_stdout = sys.stdout
        chunks: list[str] = []

        def drain() -> None:
            try:
                with os.fdopen(rfd, "r", encoding=enc) as inf:
                    chunks.append(inf.read())
            except OSError:  # pragma: no cover - defensive
                pass

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        if stdin_text is not None:
            sys.stdin = io.TextIOWrapper(io.BytesIO(stdin_text.encode(enc)), encoding=enc)
        sys.stdout = out_buf
        failed = False
        try:
            self.run_python(source, source)
            self._set_exit_code(0)
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            self._set_exit_code(1)
            failed = True
        finally:
            out_buf.flush()
            out_buf.close()
            sys.stdout = old_stdout
            sys.stdin = old_stdin
        reader.join()
        return "" if failed else "".join(chunks)

    def run_command(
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
            background: If True, run in background and add to jobs.

        Returns:
            Output string for some builtins (e.g. pwd, dirs); None otherwise.
        """
        redirects = redirects or []
        if not argv:
            self._set_exit_code(0)
            return None
        env = self._get_namespace()
        argv = expand_command_argv(argv, env)
        redirects = [(op, expand_redirect_path(path, env)) for op, path in redirects]
        name, args = argv[0], argv[1:]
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
            else:
                rest = " ".join(args)
                if "=" in rest:
                    n, v = rest.split("=", 1)
                    self._aliases[n.strip()] = v.strip()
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
                path = expand_command_argv([" ".join(args)], self._get_namespace())[0]
                path = os.path.expanduser(path)
                if not os.path.isdir(path):
                    print(f"pyshell: pushd: {path}: Not a directory", file=sys.stderr)
                    self._set_exit_code(1)
                    return None
                self._dir_stack.append(cwd)
                os.chdir(path)
            else:
                if not self._dir_stack:
                    print("pyshell: pushd: directory stack empty", file=sys.stderr)
                    self._set_exit_code(1)
                    return None
                target = self._dir_stack[-1]
                self._dir_stack[-1] = cwd
                os.chdir(target)
            self._set_exit_code(0)
            return None
        if name == "popd":
            if not self._dir_stack:
                print("pyshell: popd: directory stack empty", file=sys.stderr)
                self._set_exit_code(1)
                return None
            target = self._dir_stack.pop()
            os.chdir(target)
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
                self._source_callback(path)
            except SystemExit:
                raise
            except Exception as e:
                print(f"pyshell: source: {e}", file=sys.stderr)
                self._set_exit_code(1)
            else:
                self._set_exit_code(0)
            return None
        if os.name == "nt" and name in ("cat", "echo"):
            try:
                out = run_cat(argv) if name == "cat" else run_echo(argv)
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
                    self._set_exit_code(0)
                    return out
            finally:
                if stdout_f is not None and stdout_f != sys.stdout:
                    stdout_f.close()
                if stderr_f is not None and stderr_f != sys.stderr:
                    stderr_f.close()
                if stdin_f is not None and stdin_f != sys.stdin:
                    stdin_f.close()
            self._set_exit_code(0)
            return None
        if os.name == "nt" and name in ("ls", "dir"):
            try:
                out = run_ls_dir(argv)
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
                    self._set_exit_code(0)
                    return out
            finally:
                if stdout_f is not None and stdout_f != sys.stdout:
                    stdout_f.close()
                if stderr_f is not None and stderr_f != sys.stderr:
                    stderr_f.close()
                if stdin_f is not None and stdin_f != sys.stdin:
                    stdin_f.close()
            self._set_exit_code(0)
            return None
        try:
            result = run_builtin_command(name, args)
        except SystemExit:
            raise
        if result is not None:
            self._set_exit_code(0)
            if result != "":
                return result
            return None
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
                # Background job: on Unix, keep in same session but its own process group
                # (preexec_fn=_child_own_process_group) so fg/bg and signals work.
                # On Windows, use start_new_session for isolation (no job control).
                popen_kwargs: dict[str, Any] = {
                    "args": argv,
                    "shell": False,
                    "env": subprocess_env(),
                    "stdout": stdout_f or subprocess.DEVNULL,
                    "stderr": stderr_f if not stderr_to_stdout else subprocess.STDOUT,
                    "stdin": stdin_f or subprocess.DEVNULL,
                    "text": True,
                }
                if os.name != "nt":
                    popen_kwargs["preexec_fn"] = _child_own_process_group
                else:
                    popen_kwargs["start_new_session"] = True
                proc = subprocess.Popen(**popen_kwargs)  # type: ignore[arg-type]
                job_id = self._next_job_id
                self._next_job_id += 1
                job = {"id": job_id, "procs": [proc], "cmd": " ".join(argv)}
                if os.name != "nt":
                    job["pgid"] = proc.pid
                self._jobs.append(job)
                print(f"[{job_id}] {proc.pid}")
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
                self._set_exit_code(proc.returncode if proc.returncode is not None else 0)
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

    def run_pipeline(
        self,
        segments: list[list[str]],
        redirects: Redirects | None = None,
        background: bool = False,
        segment_sources: list[str] | None = None,
    ) -> Any:
        """Run a pipeline.

        Foreground: redirects apply to the last stage only (stdin to the
        first). Background: an all-external pipeline runs as one job holding
        every stage process; pipelines containing Python stages run in the
        foreground with a warning (no job-control handoff for them).

        Args:
            segments: List of argv lists (one per stage).
            redirects: Optional; applied to last stage.
            background: If True, run in background and add to jobs.
            segment_sources: Original segment text per stage (enables Python stages).

        Returns:
            Last command output or None.
        """
        redirects = redirects or []
        if not segments:
            self._set_exit_code(0)
            return None
        if len(segments) == 1:
            return self.run_command(segments[0], redirects=redirects, background=background)
        env = self._get_namespace()
        if background:
            seg_texts = [
                (segment_sources[i].strip() if segment_sources and i < len(segment_sources) else "")
                for i in range(len(segments))
            ]
            if any(t and parse_line(t)[0] == "python" for t in seg_texts):
                print(
                    "pyshell: warning: background pipelines with Python stages run in the foreground",
                    file=sys.stderr,
                )
            else:
                return self._run_pipeline_background(segments, redirects)
        try:
            stdout_f, stderr_f, stdin_f, stderr_to_stdout = _apply_redirects(redirects)
        except OSError as e:
            _report_redirect_error(e)
            self._set_exit_code(1)
            return None
        out_target = stdout_f or sys.stdout
        # When capturing (command substitution uses a pipe, not the real stdout), don't pass sys.stderr to Popen (Windows can close it).
        capturing = out_target is not getattr(sys, "__stdout__", sys.stdout) or not _has_fileno(out_target)
        try:
            last_stdout: str | None = None
            last_code = 0
            last_stage_python = False
            for i, argv in enumerate(segments):
                if not argv:
                    continue
                seg_text = (
                    segment_sources[i].strip()
                    if segment_sources and i < len(segment_sources)
                    else ""
                )
                if seg_text and parse_line(seg_text)[0] == "python":
                    last_stdout = self._run_python_pipeline_stage(
                        seg_text, last_stdout if i > 0 else None
                    )
                    last_code = self._last_exit_code
                    last_stage_python = True
                    if last_code != 0:
                        break
                    continue
                last_stage_python = False
                argv = expand_command_argv(argv, env)
                name, args = argv[0], argv[1:]
                if name in ("true", "false"):
                    last_stdout = ""
                    last_code = 0 if name == "true" else 1
                    continue
                if os.name == "nt" and name in ("cat", "echo", "ls", "dir"):
                    # Same builtins run_command uses on Windows.
                    try:
                        if name == "cat":
                            if len(argv) > 1:
                                out = run_cat(argv)  # explicit file args
                            elif last_stdout is not None:
                                out = last_stdout  # piped input, not sys.stdin
                            else:
                                out = ""  # no prior stage: nothing to read
                        elif name == "echo":
                            out = run_echo(argv)
                        else:
                            out = run_ls_dir(argv)
                    except OSError as e:
                        print(f"pyshell: {name}: {e}", file=sys.stderr)
                        last_stdout = ""
                        last_code = 1
                        continue
                    last_stdout = out
                    last_code = 0
                    continue
                try:
                    result = run_builtin_command(name, args)
                except SystemExit:
                    raise
                if result is not None:
                    out = (result if isinstance(result, str) else "") or ""
                    last_stdout = out
                    last_code = 0
                    continue
                resolved = resolve_command_argv(argv)
                if resolved is None:
                    last_code = 127
                    self._set_exit_code(127)
                    print(f"pyshell: command not found: {name}", file=sys.stderr)
                    break
                is_first = i == 0
                is_last = i == len(segments) - 1
                out_target = stdout_f or sys.stdout
                use_pipe_for_last = is_last and not _has_fileno(out_target)
                proc_stdin: Any = None
                if is_first and stdin_f is not None:
                    proc_stdin = stdin_f
                elif last_stdout is not None:
                    proc_stdin = subprocess.PIPE
                elif proc_stdin is None:
                    proc_stdin = subprocess.DEVNULL if (capturing and is_first) else _safe_stdin()
                # When passing our capture pipe to the last stage, pass a duplicate fd so
                # communicate() does not close the original (which is sys.stdout in _run_and_capture).
                if is_last and not use_pipe_for_last and capturing:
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
                elif not stderr_to_stdout:
                    proc_stderr = sys.stderr
                    if is_last and stderr_f is not None:
                        proc_stderr = stderr_f
                else:
                    proc_stderr = subprocess.STDOUT
                try:
                    proc = subprocess.Popen(
                        resolved,
                        stdin=proc_stdin,
                        stdout=proc_stdout,
                        stderr=proc_stderr,
                        env=subprocess_env(),
                        text=True,
                    )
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
                    last_code = proc.returncode if proc.returncode is not None else 0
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
            if last_stage_python and last_stdout:
                target = stdout_f if stdout_f is not None else sys.stdout
                try:
                    target.write(last_stdout)
                    if hasattr(target, "flush"):
                        target.flush()
                except OSError:
                    pass
            return None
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

    def _run_pipeline_background(self, segments: list, redirects: Redirects) -> None:
        """Start an all-external pipeline as one background job; do not wait.

        Stages are chained with pipes and the job holds every stage process.
        On Unix all stages join one process group (the first stage's pid), so
        fg/bg/kill act on the whole job; on Windows stages are signaled by pid.
        An unresolvable stage keeps the 127 exit code. Redirects: stdin to
        the first stage, stdout/stderr to the last.
        """
        env = self._get_namespace()
        try:
            stdout_f, stderr_f, stdin_f, stderr_to_stdout = _apply_redirects(redirects)
        except OSError as e:
            _report_redirect_error(e)
            self._set_exit_code(1)
            return None
        procs: list[Any] = []
        prev_out: Any = None  # previous stage's stdout pipe feeding this stdin
        group_pid: int | None = None  # unix: the job's shared process group
        first = True
        code = 0
        try:
            for i, argv in enumerate(segments):
                if not argv:
                    continue
                argv = expand_command_argv(argv, env)
                name = argv[0]
                if name in ("true", "false"):
                    # No-op stages need no process; keep the chain unbroken.
                    prev_out = subprocess.DEVNULL
                    continue
                resolved = resolve_command_argv(argv)
                if resolved is None:
                    print(f"pyshell: command not found: {name}", file=sys.stderr)
                    code = 127
                    break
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
                else:
                    proc_stdout = subprocess.PIPE
                if is_last and stderr_to_stdout:
                    proc_stderr: Any = subprocess.STDOUT
                elif is_last and stderr_f is not None:
                    proc_stderr = stderr_f
                elif _has_fileno(sys.stderr):
                    proc_stderr = sys.stderr
                else:
                    proc_stderr = subprocess.DEVNULL
                if not first and prev_out is not None:
                    proc_stdin: Any = prev_out
                elif stdin_f is not None:
                    proc_stdin = stdin_f
                else:
                    proc_stdin = subprocess.DEVNULL
                kwargs: dict[str, Any] = {
                    "args": resolved,
                    "shell": False,
                    "env": subprocess_env(),
                    "stdin": proc_stdin,
                    "stdout": proc_stdout,
                    "stderr": proc_stderr,
                    "text": True,
                }
                if os.name != "nt":
                    # Every stage joins the job's group: the first stage
                    # becomes its leader, later stages join it by pid.
                    kwargs["preexec_fn"] = (
                        _child_own_process_group
                        if group_pid is None
                        else _join_process_group(group_pid)
                    )
                proc = subprocess.Popen(**kwargs)  # type: ignore[arg-type]
                procs.append(proc)
                if os.name != "nt" and group_pid is None:
                    group_pid = proc.pid
                prev_out = proc.stdout if not is_last else None
                first = False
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
                print(f"[{job_id}] {procs[0].pid}")
            self._set_exit_code(code)
        finally:
            if stdout_f is not None and stdout_f != sys.stdout:
                stdout_f.close()
            if stderr_f is not None and stderr_f != sys.stderr:
                stderr_f.close()
            if stdin_f is not None and stdin_f != sys.stdin:
                stdin_f.close()
        return None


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
            "<<<", "2>", "2>>", "2>&1"; other fd forms are warned and ignored.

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


def _process_stopped(pid: int) -> bool:
    """True if process pid is stopped (Unix only). Uses WNOHANG so does not reap."""
    if not hasattr(os, "WIFSTOPPED"):
        return False
    try:
        _, st = os.waitpid(pid, os.WNOHANG | os.WUNTRACED)
        return os.WIFSTOPPED(st)
    except (ChildProcessError, OSError):
        return False


def _job_status(procs: list, pid: int | None) -> str:
    """Return 'running', 'stopped', or 'done' for a job's processes."""
    if not procs or pid is None:
        return "done"
    if all(p.poll() is not None for p in procs):
        return "done"
    if procs[0].poll() is None:
        return "stopped" if (hasattr(os, "WIFSTOPPED") and _process_stopped(pid)) else "running"
    return "running"  # first stage finished; later stages still going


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


def _child_own_process_group() -> None:
    """Run in child before exec: put process in its own process group (same session).
    So the parent can tcsetpgrp(tty, pid) and Ctrl+Z goes to the child.
    """
    os.setpgid(0, 0)


def _join_process_group(pgid: int) -> Any:
    """Return a preexec_fn that joins an existing process group.

    Used for background pipeline stages so every stage shares the job's
    process group (the first stage's pid) and fg/bg/kill act on the whole job.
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
    # Child runs _child_own_process_group before exec so it's in its own pg (same session).
    proc = subprocess.Popen(
        argv,
        shell=False,
        env=subprocess_env(),
        stdout=out_target,
        stderr=err_target,
        stdin=stdin_f or _safe_stdin(),
        text=True,
        preexec_fn=_child_own_process_group if os.name != "nt" else None,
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
        set_exit_code(proc.returncode if proc.returncode is not None else 0)
        return (True, next_job_id)
    if old_sigttou is not None:
        signal.signal(signal.SIGTTOU, old_sigttou)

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
            print(f"[{job_id}]+  Stopped                 {' '.join(argv)}")
            set_exit_code(128 + signal.SIGTSTP)  # e.g. 146 (macOS) / 148 (Linux)
            return (True, next_job_id)
        if os.WIFEXITED(status):
            _restore_terminal_to_shell(tty_fd, shell_pgrp)
            code = os.WEXITSTATUS(status)
            set_exit_code(code)
            return (True, next_job_id)
        if os.WIFSIGNALED(status):
            _restore_terminal_to_shell(tty_fd, shell_pgrp)
            sig = os.WTERMSIG(status)
            set_exit_code(128 + sig)
            return (True, next_job_id)
    return (True, next_job_id)


def _run_builtin_jobs(jobs: list) -> None:
    """Print the list of background jobs (id, pid, status, cmd)."""
    for j in jobs:
        procs = j.get("procs", [])
        pid = procs[0].pid if procs else "?"
        status = _job_status(procs, procs[0].pid if procs else None)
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
                set_exit_code(proc.returncode if proc.returncode is not None else 0)
                return
        finally:
            if old_sigttou is not None:
                signal.signal(signal.SIGTTOU, old_sigttou)
        while True:
            try:
                _, status = os.waitpid(proc.pid, os.WUNTRACED)
            except ChildProcessError:
                break
            if os.WIFSTOPPED(status):
                jobs.append(job)
                _restore_terminal_to_shell(tty_fd, shell_pgrp)
                print(f"[{job['id']}]+  Stopped                 {job.get('cmd', '')}")
                set_exit_code(128 + signal.SIGTSTP)
                return
            if os.WIFEXITED(status):
                _restore_terminal_to_shell(tty_fd, shell_pgrp)
                for p in procs[1:]:  # pipeline job: reap the other stages too
                    try:
                        p.wait()
                    except Exception:
                        pass
                set_exit_code(os.WEXITSTATUS(status))
                return
            if os.WIFSIGNALED(status):
                _restore_terminal_to_shell(tty_fd, shell_pgrp)
                for p in procs[1:]:
                    try:
                        p.wait()
                    except Exception:
                        pass
                set_exit_code(128 + os.WTERMSIG(status))
                return
    for p in procs:
        try:
            p.wait()
            set_exit_code(p.returncode if p.returncode is not None else 0)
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
                targets = [-pgid]
            else:
                # Windows: signal every stage process by pid.
                targets = [p.pid for p in procs]
            for pid_or_pgid in targets:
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
