# pyshell design document

This document describes the architecture, data flow, and key design decisions for pyshell. It should be updated when behavior or structure changes significantly.

---

## 1. Overview

pyshell is a command-line shell that accepts both **Python-like code** and **shell-style commands**. The REPL classifies each input line as Python or shell (command/pipeline), then either executes it in a persistent Python namespace or runs it as external commands with redirects, pipelines, and conditionals.

**Design principle**: Prefer Python semantics where the line is valid Python; otherwise treat as shell. Users can mix both in the same session.

---

## 2. Architecture

### 2.1 Module roles

| Module | Role |
|--------|------|
| **shell** | Entry point (`main`), REPL loop (`Shell`), line reading (prompt_toolkit-based), history load/save, startup config (`.pyshellrc`), and orchestration: AST-aware dispatch (Python vs shell) → executor. |
| **line_reader** | TTY input via **prompt_toolkit** (`LineEditor`, session cached across reads); pipe fallback uses ``readline()``. |
| **tokenizer** | Tokenize command lines into ``Word`` (a ``str`` subclass carrying quote context and an escape mask); split operators (``\|``, ``\|\|``, ``&&``, ``&``, redirects) regardless of spacing; skip ``#`` comments. Also ``has_top_level_shell_op`` for dispatch. |
| **parser** | Classify line (Python vs command vs pipeline vs conditional), split command lists, pipelines and conditionals, extract redirects/background. Built on **tokenizer**. No execution. |
| **executor** | Run Python (`run_python`), run builtins and external commands (`run_command`), run pipelines (`run_pipeline`), apply redirects, manage namespace, aliases, jobs, prompt, directory stack. |
| **builtins** | Implementations of built-in commands (mkdir, cat, echo, ls/dir on Windows) and factory for Python-callable builtins (cd, pwd, run, help, etc.). |
| **expansion** | Expand `$VAR`/`${VAR}` and `~` in strings; glob expansion for argv. Used by executor before running commands and for redirect paths. |
| **subprocess_env** | Build environment dict for child processes (strip mismatched ``VIRTUAL_ENV`` after ``cd``). |
| **command_resolve** | Resolve command names on PATH; ``program`` / ``program.`` → ``program.py`` when needed. |

### 2.2 Data flow (single line)

1. **shell**: User input → `_read_line()` (prompt_toolkit on TTYs) → optional continuation until `_line_complete()` (backslash, unclosed delimiters, Python block header).
2. **shell**: `_eval(line)` → alias expansion → subshell check (**_parse_subshell**: `( ... )` with trailing redirects runs in a child pyshell process; pipeline/background/list tails need forked job control and are reported as unsupported) → `_wants_python(line)` (AST-aware dispatch) → `run_python` or `_run_shell_line`.
3. **shell**: `_run_shell_line` expands command substitution (output is protected from re-tokenization per word — see **_protect_substitution_output**), then `parse_redirects(line)` yields `(argv, redirects, background)`; `;` and bare-`&` lists go to `_eval_command_list` (**parser.split_command_list**; each segment re-dispatched via `_eval_one`, `&` segments in the background), `&&`/`||` to `_eval_conditional`, unquoted, unescaped `|` to `run_pipeline` (each stage carrying its own redirects), otherwise `run_command`. Operator detection goes through **tokenizer.is_operator** / **is_plain_word**, so backslash-escaped operators (`\;`, `\|`, `\&`) are literal arguments, never operators.
4. **executor**: For Python: `run_python(source, line)` (AST parse, eval/exec in namespace). For command: `run_command(argv, redirects, background)`. For pipeline: `run_pipeline(segments, redirects, background)`.
5. **executor**: Commands: expand argv and redirect paths (expansion, quote-aware), resolve builtins vs PATH, apply redirects (`_apply_redirects`), run subprocess or builtin; set `_last_exit_code`.
6. **shell**: Result printed if non-empty; line added to history; loop continues.

### 2.3 Key types

- **Word** (`tokenizer`): `str` subclass carrying `quote` (`""`/`"'"`/`'"'`) and `esc` (per-character escape mask). Compares equal to plain strings, so token lists flow through existing APIs unchanged.
- **Redirects**: `list[tuple[str, Word | None]]` — e.g. `[(">", "file"), ("<<<", "string")]`. Ops: `>`, `>>`, `1>`, `1>>`, `<`, `<<<`, `2>`, `2>>`, `2>&1`, `>&2`, `1>&2`, other bare `>&N` duplicates (only `>&2` is applied; the rest are warned and ignored), and other fd forms (warned and ignored). An fd prefix counts only when the digits are bare — `"2">f` passes `2` as an argument and redirects stdout (bash), like `\2>f`.
- **Namespace**: Single dict shared for Python execution; updated with env vars (refreshed from `os.environ` on every `_get_namespace()` call; never shadowing builtins or shell-managed names), `last_exit_code`, and `shell` helper; builtins injected on first use.

---

## 3. Parsing and classification

### 3.1 Python vs shell (AST-aware dispatch)

`Shell._wants_python(line)` decides, in order:

- **Shell** when the line has a top-level unquoted `|`, `&&`, `||`, or trailing `&` (**tokenizer.has_top_level_shell_op**; quotes, triple-quoted strings, `#` comments, and bracketed regions are skipped).
- **Shell** when a command name is glued to a list operator (`pwd;`, `history; pwd`) — the tokenized words are checked before the Python-parse rule, because `pwd;` parses as Python yet names a command (bash: a command list).
- **Python** when the line is an incomplete block (compound header missing its body or unclosed delimiters), so the user gets a clear SyntaxError rather than "command not found".
- **Shell** when the line does not parse as Python at all.
- Otherwise the first word decides: a path-like word, an alias, or a builtin/command name (in `BUILTIN_NAMES` or resolvable on PATH) → shell; a bare name present in the namespace (variables, `last_exit_code`, user functions) → Python; anything else (e.g. `2 + 3`, new assignment targets, typos) → Python. A separator-containing word counts as a path only when it clearly names one — `~/...`, `/abs/...`, `./...`, `../...`, or an existing directory as the first component (**shell._path_like** / **parser._looks_like_path_command**) — so arithmetic like `1/0` stays Python instead of becoming "command not found".

Consequences: `total` (a variable) → Python; `ls -la` → command; `a + b` → Python; `x = 1 if a > 2 else 3` → Python (`>` stays a comparison); `ls > out` → command with redirect (resolution decides, not the `>` character).

### 3.2 Tokenization

- **tokenizer.tokenize**: Splits into `Word`s; strips quotes (recording context), resolves backslash escapes outside single quotes (recording an escape mask), splits operators (`|`, `||`, `&&`, `&`, `>`, `>>`, `<`, `<<<`, fd forms `2>`, `2>>`, `2>&1`, `>&2`, `1>&2`) into standalone words regardless of spacing (`>file`, `2>err`, `cmd&`), and drops `#` comments that start a word. A `#` starts a comment only at a true word start — after an empty quoted word (`echo ""#x` passes the literal `#x`, bash-style) the `#` is an argument character. Digits form an fd prefix only when bare (unquoted, unescaped); quoted or escaped digits (`"2">f`, `\2>f`) are an argument followed by a plain redirect. An unclosed quote at end of input keeps the quote character in the word (`echo don't` passes `don't`; bash errors instead, pyshell stays lenient). Empty quoted words (`""`, `''`) are kept as real arguments (bash: `set -- ""; echo $#` → 1; `cd ""` is then a no-op, not bare `cd`).
- **parser.parse_redirects**: Consumes words; builds argv, `(op, target)` redirects (target keeps its `Word` so expansion honors quoting), and trailing `&` flag. Here-string `<<<` takes the next word as the string content. Operators with no target, and `<<` (heredoc, unsupported), stay in argv instead of raising.

### 3.3 Conditionals and pipelines

- **parser.has_conditional** / **split_conditional**: Split by unquoted, unescaped `&&` and `||` outside `#` comments; segments are raw text (quotes and backslash escapes preserved) and re-dispatched individually (a segment may be Python). bash semantics: a segment runs only when the connector before it agrees with the last *executed* segment's status, so `false && echo A || echo B` runs `echo B`. All splitting scanners (`split_conditional`, `split_sequential`, `split_command_list`, `_split_pipeline`) honor backslash escapes outside quotes (and escape pairs inside double quotes — an escaped `\"` does not end the quoted region), and stop at a `#` comment (**tokenizer.is_comment_at** — a newline counts as whitespace before the `#`, so recalled multi-line history cannot split inside a comment), so operators inside comments never split or execute. **split_command_list** additionally ends a segment on a bare `&` (terminator `"&"`, run in background) as well as `;` — but a `&` written right after a bare `>` belongs to an fd-duplicate redirect (`2>&1`, `>&2`) and stays inside its segment; `&&`/`||` stay inside their segments as conditional connectors.
- **parser.parse_line**: Classifies as python / command / pipeline. The pipeline classification applies only when the line has no top-level `&&`/`||` — bash binds `|` tighter than the connectors (`a || b | c` is `a || (b | c)`), and the shell routes conditional lines through `split_conditional`, where each connector segment may itself be a pipeline.
- **parser._split_pipeline**: Split by unquoted, unescaped `|` — a `||` connector is kept in the segment text, not a split point; each segment is a command line. Executor runs stages in a pipeline with pipes between them. Stage classification: when the caller passes **segment_python** (the shell passes its own `_wants_python` decision per segment), a stage runs as Python exactly like the same line standalone — a bare namespace name (`x = 5` then `x | cat`) is a Python stage, not "command not found". Without it, **segment_sources** text is classified with **parse_line**. Python stages run via **executor._run_python_pipeline_stage** instead of a subprocess. `true`/`false` stages are no-ops; on Windows the `ls`/`dir`/`cat`/`echo` builtins work as stages too.

---

## 4. Execution

### 4.1 Python execution

- **executor.run_python**: Parse with `ast.parse`; if single expression, compile as eval and run; bare callable names (e.g. `pwd`) are called. Otherwise exec in namespace.
- Namespace is built by `_get_namespace()`: env vars, builtins (via **builtins.make_builtins**), `last_exit_code`, `shell` (ShellHelper). Env-injected names are refreshed from `os.environ` on every call (**_refresh_env_in_namespace**), so `os.environ["X"] = "v"` in Python is visible to `$X`; removed env vars leave the namespace, and a name Python reassigned is never overwritten.

### 4.2 Commands

- **executor.run_command**: Expand argv and redirect paths (expansion module); then: builtins (type, which, cd, pwd, exit, alias, jobs, fg, bg, prompt, pushd, popd, dirs, source, history, true, false, mkdir, and on Windows ls/dir/cat/echo) run through redirect-aware dispatch (**_run_builtin_with_redirects** → **_run_builtin_dispatch**) so their output honors the command's redirects (bash: `pwd > f` writes f; `type x 2>e` writes e); `history` without a history callback and `env` with operands fall through to external resolution (bash: `env FOO=1 cmd` runs cmd — the builtin is bare `env` only); a backgrounded builtin runs synchronously (no fork) and a contained SystemExit keeps the shell alive (bash: `exit &` ends only the backgrounded subshell); else **command_resolve.resolve_command_argv** (PATH lookup: ``program`` then ``program.py``; ``program.`` → ``program.py``; non-executable ``.py`` runs via ``sys.executable``; a non-executable non-``.py`` file found on PATH resolves to itself so the exec reports permission denied (126), bash-style. Path-qualified names (``./prog``) try the literal path only — no ``.py`` fallback (bash: ``./prog`` with only ``./prog.py`` is 127) — and an explicit ``./prog.py`` execs directly (non-executable → 126)) and run subprocess. **run_command** and **run_pipeline** flush **sys.stdout** at entry, so Python output buffered earlier reaches the pipe before child output (source order). Child processes receive **subprocess_env()** (copy of the environment with ``VIRTUAL_ENV`` dropped when it does not match ``<cwd>/.venv``, so tools like ``uv`` are not confused after ``cd`` to another project). Redirects applied by `_apply_redirects` (files or here-string pipe for `<<<`). **cd** and **pushd** treat all arguments as a single path (joined by spaces) so directories with spaces work whether quoted or not; args arrive already expanded (quote-aware) and pushd does **not** re-expand them (a single-quoted `$dir` in the path stays literal). For **cd** the join does **not** strip (bash: trailing spaces are part of the path): `cd "  "` is a bad-path error (rc 1), `cd ""` is a no-op (rc 0), no args = home, and a missing directory is a bash-style error — no retry under home. Every successful **cd**, **pushd**, or **popd** records the directory it left in `OLDPWD`; `cd -` returns there and prints the new directory (exit 2 with a bash-style `pyshell: cd: OLDPWD not set` when `OLDPWD` is unset). Builtins may return an **int** from `run_builtin_command` to set the exit code directly instead of returning output (e.g. `cd -` without `OLDPWD` → 2, `help nosuchtopic` → 1). **get_prompt** returns the prompt with placeholders expanded; paths (cwd, base) use normal space and come from `os.getcwd()` (symlinks are resolved, so the prompt shows the target directory name). The shell writes the full prompt with `sys.stdout.write` before reading input so prompts containing spaces (e.g. cwd `Local Settings`) are never truncated.

### 4.3 Redirects

- **executor._apply_redirects**: Opens files for `>`, `>>`, `1>`, `1>>`, `<`, `2>`, `2>>`; for `<<<` creates a pipe, writes string + newline, passes read end as stdin; for `>&2`/`1>&2` shares the already-open stderr file when there is one, else duplicates the real stderr fd (never `sys.stderr` itself, so callers can always close what they get). Redirects are honored **in order**: `2>&1` records what stdout was at that position, so `cmd 2>&1 > f` sends stderr to the terminal and stdout to `f`, while `cmd > f 2>&1` sends both to `f`; a later `2>` file overrides an earlier `2>&1`. Unknown fd forms print a warning. Caller attaches these to subprocess or builtin output: for builtins, **_run_builtin_with_redirects** points sys.stdout / sys.stderr / sys.stdin at the targets for the builtin's duration (restoring and closing them afterwards, via **_close_stream**), and output the builtin *returns* (pwd, dirs, `cd -`) is written to a stdout target (newline-terminated) — with no stdout redirect it is returned to the caller for printing, preserving the existing contract. On a failed open (bad path, permission), every stream already opened for the set is closed before the `OSError` is re-raised; callers report it via **_report_redirect_error** (bash-style `pyshell: <target>: <strerror>`), set exit code 1, and abort the command. A redirect with **no command** (`> f`) still applies: the file is created/truncated and the exit code is 0 (1 when the target cannot open).

### 4.4 Pipelines and jobs

- **executor.run_pipeline**: Redirects apply **per stage** — the shell passes each segment's own list (**segment_redirects**); legacy callers with a single list keep the old wiring via **_normalize_stage_redirects** (stdin ops → first stage, output ops → last). Non-Python stages run as subprocesses (or builtins); stdout of stage N feeds stage N+1 via `communicate(input=...)` (no pre-write deadlock). Builtins run in-process as stages (raw argv — `run_command` expands once) and their output is delivered like any stage's (newline-terminated when it feeds a pipe); `exit` in a stage ends the stage with its code, not the shell. Python stages run in the REPL namespace via **executor._run_python_pipeline_stage**: a stage is Python when the caller's **segment_python** says so (the shell passes its `_wants_python` decision per segment, so a stage runs exactly like the same line standalone — a bare namespace name, not "command not found"), else **parse_line** on the **segment_sources** text decides; prior stage stdout is wired to **sys.stdin**, captured stdout becomes input to the next stage; a stage's own `<` redirect beats piped input (wired to sys.stdin, owned and closed by the caller); the stage's expression value becomes its output — a string passes through verbatim (the value IS pipe data), other values print REPL-style (`2 + 2 | cat` carries 4 into the pipe); a SystemExit in a Python stage ends that stage (**_system_exit_code**: None → 0, int → itself, other → 1). If the last stage is Python and prints, that output is flushed to the terminal (or redirect target). Background: a single command runs in a new process group; an all-external pipeline runs as **one job holding every stage process** (`_run_pipeline_background`, chained with pipes, not waited, each stage applying its own redirects — a non-last stage with a stdout redirect writes to the target and creates **no** pipe, so the next stage sees EOF, bash-style; `true`/`false` stages still create/truncate their redirect targets; an unresolvable stage keeps the 127 exit code); a pipeline containing Python stages — or builtin stages other than `true`/`false` no-ops, which would otherwise mis-resolve to 127 or to an unrelated external program of the same name — warns and runs in the foreground. The parent closes each pipe read end (**_close_stream**) right after handing it to the next child, so unread pipes cannot leak fds or block a writer forever (`yes | true &`). Background output goes to **sys.stdout** when it has a fileno (bash prints background output on the terminal), else it is discarded; **all job notices** (`[id] pid`, `Stopped`, `Done`) go to **stderr** so they never pollute captured stdout (`$(cmd &)`, `shell.capture`). On Unix **every stage joins one process group** (the first stage's pid, via `_join_process_group`), so `fg` hands the terminal to the whole job, `kill` signals the group, and job status reflects all stages. Raw `os.waitpid` peeks in the job-control paths sync consumed statuses into `proc.returncode` so `Popen.poll()`/`wait()` cannot hit ECHILD and misreport 0 (**_process_stopped** and the `fg` wait loops). Every returncode → exit-code conversion (foreground run, pipeline stages, job-control paths, subshell children) goes through **_exit_from_returncode**: None → 0, negative (killed by signal N) → 128 + N, bash-style. **executor** tracks jobs for `jobs`/`fg`/`bg`; `fg` reaps all stage processes; finished jobs are pruned with a bash-style `[id] Done` notice on stderr (`_prune_finished_jobs`, called at the start of every `Shell._eval`).
- Capture paths (`_run_and_capture`, `_run_python_pipeline_stage`) drain their pipes from a **reader thread** while the writer runs, so output larger than the pipe buffer cannot deadlock; here-strings (`<<<`) are fed from a writer thread for the same reason. `_run_and_capture` contains SystemExit (**_system_exit_code**) so `exit` inside `$(...)` ends only the substitution (bash: `echo a $(exit 1)` prints "a" and the shell survives); its code becomes the capture's exit status.

---

## 5. Line reading and history

### 5.1 REPL loop

- **shell.Shell.run**: Load history from `~/.pyshell_history`, then loop: `_read_line()` → strip → `_add_history` → `_eval` → print result. On exit, save history in `finally`.

### 5.2 Line reading

- **prompt_toolkit** drives interactive input on TTYs: standard Emacs/readline keybindings (Ctrl+A/E/K/U/W/D, history, completion), cross-platform (including macOS libedit quirks avoided). pyshell writes the full prompt string itself (so paths with spaces display correctly) and passes it to ``PromptSession.prompt()``.
- **line_reader.read_editable_line**: Wraps prompt_toolkit; non-TTY stdin uses plain ``readline()``. Tab completion calls **Shell._get_completions**. Persistent history is loaded into an ``InMemoryHistory`` each read from **Shell._history**; entries are still saved to ``~/.pyshell_history`` on exit.
- **shell._read_editable** / **_read_line**: Wrap the line reader. A logical line continues while (1) it ends with an odd trailing run of `\` (**shell._ends_with_odd_backslashes** — bash: an even run is escaped backslashes and a complete line, `echo a \\` never continues; or the line has **shell._has_unclosed_delimiters** (unclosed quotes/brackets; `#` comments are skipped, so `x = 1  # don't` does not ask for more input), or (2) it is a compound Python header still missing its body (**parser.python_block_continuation_needed**). Each step reads another physical line at the `...` prompt. A trailing `\` joins with a plain newline when the text before it has a top-level shell operator, is a block header, or is already complete Python (**shell._newline_continuation**); otherwise the backslash is kept so Python sees an explicit continuation (`total = 1 + 2 + 3 + \` + `    4 + 5`). Recalled multi-line history (embedded `\n` from prompt_toolkit) is submitted as-is without re-prompting.
- **Multiline blocks**: Once a header is missing its body, the REPL keeps reading until a **blank line** (the Python-REPL convention) or a **dedented line** ends the block; a dedented line is pushed back (`_pending_lines`) and becomes the next logical line. This avoids truncating multi-statement bodies (`while n < 3:` + `print(n)` + `n += 1` parses as complete after one body line).
- **Multiline UX**: prompt_toolkit submits on Enter (**multiline=False**). Pure Python blocks need no `\` at all. Lines containing an unquoted `|` are pipelines: block detection does not apply to a prefix like `cat f |`, so piped multiline Python requires `\` at the end of each physical line until the full pipeline is complete (each `\` there means "plain newline", per _newline_continuation).
- **shell._iter_script_lines**: Scripts (`.psh`), `source`/`.` files, and `.pyshellrc` use the same rules — backslash strip/keep per _newline_continuation, and block headers accumulate while lines stay indented deeper than the header (the first dedented line ends the block and is re-processed as its own line).

### 5.3 History persistence

- **shell._load_history** / **_save_history**: File `~/.pyshell_history`; format one logical line per line in file; newlines/backslashes escaped (`\n`, `\\`). Max 2000 entries; load at startup, save on REPL exit.

---

## 6. Startup and configuration

- **main()**: Parses argv for `-c`, `-h`, `--no-rc`, `-v`, script path. Creates **Shell**, wires callbacks (exit, history, source, shell helper), then either runs `-c` command, script file, or **Shell.run()**. `python -m pyshell` propagates main()'s exit code (`__main__` raises `SystemExit`).
- **Shell.run**: Runs **Shell._run_startup_config** (`.pyshellrc` from cwd or home); prints banner; loads history; runs main loop; saves history on exit.
- **Shell._run_file_in_current_shell** (used by source/.): Runs file in same namespace via **_iter_script_lines**; used for `.pyshellrc` and `source file`.
- **run_script**: Same iterator in a fresh Shell; an explicit `exit(code)` wins over the last command's status (no explicit exit → report `_last_exit_code`). Extra CLI args after the script path are exposed to the script as `sys.argv[1:]` (restored afterwards).

---

## 7. Platform behavior

- **Windows**: Builtins `ls`, `dir`, `cat`, `echo` are implemented in **builtins** so they work without PATH. `run_cat` and `run_ls_dir` return `(output, exit_code)` with errors on **stderr** (plain strerror text, bash-style): `cat` exits 1 when any file could not be read (good files still concatenate); `ls` exits 1 on missing/unreadable operands (the rest still lists), and an unrecognized `--` option prints the error plus usage and lists nothing. `ls` sorts entries interleaved by name (no dirs-first grouping) and shows `path:` headers only for multiple operands. Line editing uses **prompt_toolkit** (same as Unix).
- **Unix/macOS**: External `ls`/`cat`/etc. from PATH; line editing via **prompt_toolkit** (not raw TTY or libedit bindings).

---

## 8. Extension points

- **Callbacks**: Executor has settable callbacks for exit, history, source, and shell helper; Shell sets these in main or run.
- **Builtins**: New builtins: add to **builtins** (BUILTIN_HELP, handler in run_builtin_command or executor.run_command), and to BUILTIN_NAMES in executor if they should be recognized as commands.
- **Redirects**: New redirect op: add token handling in **parser.parse_redirects** and branch in **executor._apply_redirects**.

---

*Last updated with the codebase after the bug-fix pass (builtin output honors redirects, `exit` contained in command substitution, REPL-dispatch stage classification via `segment_python`, background stage stdout redirects and pipe cleanup, job notices on stderr, Windows process-group creationflags, pushd no longer re-expands args) and the round-2 audit pass (quoting fidelity — empty quoted words kept, unclosed quotes lenient, bare fd-prefix digits, `#` comment rule; bare `>&N` dups and `||` splitting in the parser; odd-run backslash continuation parity and glued `;`/`&` dispatch; subshell redirects with an explicit unsupported-form warning; per-word substitution protection and a nesting-depth guard; signal exit codes normalized to 128+N; `cd`/`env`/`help` bash semantics; Windows `ls`/`cat` error streams and exit codes; command_resolve literal-path and non-executable rules). When changing architecture or behavior, update this file and keep docs/API.md in sync with public functions.*
