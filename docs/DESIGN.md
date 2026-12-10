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
| **parser** | Classify line (Python vs command vs pipeline vs conditional), split pipelines and conditionals, extract redirects/background. Built on **tokenizer**. No execution. |
| **executor** | Run Python (`run_python`), run builtins and external commands (`run_command`), run pipelines (`run_pipeline`), apply redirects, manage namespace, aliases, jobs, prompt, directory stack. |
| **builtins** | Implementations of built-in commands (mkdir, cat, echo, ls/dir on Windows) and factory for Python-callable builtins (cd, pwd, run, help, etc.). |
| **expansion** | Expand `$VAR`/`${VAR}` and `~` in strings; glob expansion for argv. Used by executor before running commands and for redirect paths. |
| **subprocess_env** | Build environment dict for child processes (strip mismatched ``VIRTUAL_ENV`` after ``cd``). |
| **command_resolve** | Resolve command names on PATH; ``program`` / ``program.`` → ``program.py`` when needed. |

### 2.2 Data flow (single line)

1. **shell**: User input → `_read_line()` (prompt_toolkit on TTYs) → optional continuation until `_line_complete()` (backslash, unclosed delimiters, Python block header).
2. **shell**: `_eval(line)` → alias expansion → subshell check → `_wants_python(line)` (AST-aware dispatch) → `run_python` or `_run_shell_line`.
3. **shell**: `_run_shell_line` expands command substitution (output is protected from re-tokenization — see **_protect_substitution_output**), then `parse_redirects(line)` yields `(argv, redirects, background)`; `;` lists go to `_eval_sequential` (each segment re-dispatched via `_eval_one`), `&&`/`||` to `_eval_conditional`, unquoted, unescaped `|` to `run_pipeline`, otherwise `run_command`. Operator detection goes through **tokenizer.is_operator** / **is_plain_word**, so backslash-escaped operators (`\;`, `\|`, `\&`) are literal arguments, never operators.
4. **executor**: For Python: `run_python(source, line)` (AST parse, eval/exec in namespace). For command: `run_command(argv, redirects, background)`. For pipeline: `run_pipeline(segments, redirects, background)`.
5. **executor**: Commands: expand argv and redirect paths (expansion, quote-aware), resolve builtins vs PATH, apply redirects (`_apply_redirects`), run subprocess or builtin; set `_last_exit_code`.
6. **shell**: Result printed if non-empty; line added to history; loop continues.

### 2.3 Key types

- **Word** (`tokenizer`): `str` subclass carrying `quote` (`""`/`"'"`/`'"'`) and `esc` (per-character escape mask). Compares equal to plain strings, so token lists flow through existing APIs unchanged.
- **Redirects**: `list[tuple[str, Word | None]]` — e.g. `[(">", "file"), ("<<<", "string")]`. Ops: `>`, `>>`, `1>`, `1>>`, `<`, `<<<`, `2>`, `2>>`, `2>&1` (other fd forms are warned and ignored).
- **Namespace**: Single dict shared for Python execution; updated with env vars (never shadowing builtins), `last_exit_code`, and `shell` helper; builtins injected on first use.

---

## 3. Parsing and classification

### 3.1 Python vs shell (AST-aware dispatch)

`Shell._wants_python(line)` decides, in order:

- **Shell** when the line has a top-level unquoted `|`, `&&`, `||`, or trailing `&` (**tokenizer.has_top_level_shell_op**; quotes, triple-quoted strings, `#` comments, and bracketed regions are skipped).
- **Python** when the line is an incomplete block (compound header missing its body or unclosed delimiters), so the user gets a clear SyntaxError rather than "command not found".
- **Shell** when the line does not parse as Python at all.
- Otherwise the first word decides: a path-like word, an alias, or a builtin/command name (in `BUILTIN_NAMES` or resolvable on PATH) → shell; a bare name present in the namespace (variables, `last_exit_code`, user functions) → Python; anything else (e.g. `2 + 3`, new assignment targets, typos) → Python.

Consequences: `total` (a variable) → Python; `ls -la` → command; `a + b` → Python; `x = 1 if a > 2 else 3` → Python (`>` stays a comparison); `ls > out` → command with redirect (resolution decides, not the `>` character).

### 3.2 Tokenization

- **tokenizer.tokenize**: Splits into `Word`s; strips quotes (recording context), resolves backslash escapes outside single quotes (recording an escape mask), splits operators (`|`, `||`, `&&`, `&`, `>`, `>>`, `<`, `<<<`, fd forms `2>`, `2>>`, `2>&1`) into standalone words regardless of spacing (`>file`, `2>err`, `cmd&`), and drops `#` comments that start a word.
- **parser._split_command**: Thin wrapper returning `tokenize(line)`.
- **parser.parse_redirects**: Consumes words; builds argv, `(op, target)` redirects (target keeps its `Word` so expansion honors quoting), and trailing `&` flag. Here-string `<<<` takes the next word as the string content. Operators with no target, and `<<` (heredoc, unsupported), stay in argv instead of raising.

### 3.3 Conditionals and pipelines

- **parser.has_conditional** / **split_conditional**: Split by unquoted, unescaped `&&` and `||`; segments are raw text (quotes and backslash escapes preserved) and re-dispatched individually (a segment may be Python). bash semantics: a segment runs only when the connector before it agrees with the last *executed* segment's status, so `false && echo A || echo B` runs `echo B`. All splitting scanners (`split_conditional`, `split_sequential`, `_split_pipeline`) honor backslash escapes outside quotes (and escape pairs inside double quotes — an escaped `\"` does not end the quoted region), and stop at a `#` comment (**tokenizer.is_comment_at**), so operators inside comments never split or execute.
- **parser._split_pipeline**: Split by unquoted, unescaped `|`; each segment is a command line. Executor runs stages in a pipeline with pipes between them. When **segment_sources** text for a stage classifies as Python (**parse_line**), that stage runs via **executor._run_python_pipeline_stage** instead of a subprocess. `true`/`false` stages are no-ops; on Windows the `ls`/`dir`/`cat`/`echo` builtins work as stages too.

---

## 4. Execution

### 4.1 Python execution

- **executor.run_python**: Parse with `ast.parse`; if single expression, compile as eval and run; bare callable names (e.g. `pwd`) are called. Otherwise exec in namespace.
- Namespace is built by `_get_namespace()`: env vars, builtins (via **builtins.make_builtins**), `last_exit_code`, `shell` (ShellHelper).

### 4.2 Commands

- **executor.run_command**: Expand argv and redirect paths (expansion module); then: builtins (type, which, cd, pwd, exit, alias, jobs, fg, bg, prompt, pushd, popd, dirs, source, history, true, false, mkdir, and on Windows ls/dir/cat/echo) are handled inline; else **builtins.run_builtin_command** for Python-callable builtins; else **command_resolve.resolve_command_argv** (PATH lookup: ``program`` then ``program.py``; ``program.`` → ``program.py``; non-executable ``.py`` runs via ``sys.executable``) and run subprocess. Child processes receive **subprocess_env()** (copy of the environment with ``VIRTUAL_ENV`` dropped when it does not match ``<cwd>/.venv``, so tools like ``uv`` are not confused after ``cd`` to another project). Redirects applied by `_apply_redirects` (files or here-string pipe for `<<<`). **cd** and **pushd** treat all arguments as a single path (joined by spaces) so directories with spaces work whether quoted or not. **get_prompt** returns the prompt with placeholders expanded; paths (cwd, base) use normal space and come from `os.getcwd()` (symlinks are resolved, so the prompt shows the target directory name). The shell writes the full prompt with `sys.stdout.write` before reading input so prompts containing spaces (e.g. cwd `Local Settings`) are never truncated.

### 4.3 Redirects

- **executor._apply_redirects**: Opens files for `>`, `>>`, `1>`, `1>>`, `<`, `2>`, `2>>`; for `<<<` creates a pipe, writes string + newline, passes read end as stdin. Redirects are honored **in order**: `2>&1` records what stdout was at that position, so `cmd 2>&1 > f` sends stderr to the terminal and stdout to `f`, while `cmd > f 2>&1` sends both to `f`; a later `2>` file overrides an earlier `2>&1`. Unknown fd forms print a warning. Caller attaches these to subprocess or builtin output. On a failed open (bad path, permission), every stream already opened for the set is closed before the `OSError` is re-raised; callers report it via **_report_redirect_error** (bash-style `pyshell: <target>: <strerror>`), set exit code 1, and abort the command.

### 4.4 Pipelines and jobs

- **executor.run_pipeline**: Non-Python stages run as subprocesses (or builtins); stdout of stage N feeds stage N+1 via `communicate(input=...)` (no pre-write deadlock). Python stages (**parse_line** on **segment_sources** text) run in the REPL namespace via **executor._run_python_pipeline_stage**: prior stage stdout is wired to **sys.stdin**, captured stdout becomes input to the next stage. If the last stage is Python and prints, that output is flushed to the terminal (or redirect target). Foreground redirects apply to the last stage only. Background: a single command runs in a new process group; an all-external pipeline runs as **one job holding every stage process** (`_run_pipeline_background`, chained with pipes, not waited; an unresolvable stage keeps the 127 exit code); a pipeline containing Python stages warns and runs in the foreground. On Unix **every stage joins one process group** (the first stage's pid, via `_join_process_group`), so `fg` hands the terminal to the whole job, `kill` signals the group, and job status reflects all stages. **executor** tracks jobs for `jobs`/`fg`/`bg`; `fg` reaps all stage processes; finished jobs are pruned with a bash-style `[id] Done` notice on stderr (`_prune_finished_jobs`, called at the start of every `Shell._eval`).
- Capture paths (`_run_and_capture`, `_run_python_pipeline_stage`) drain their pipes from a **reader thread** while the writer runs, so output larger than the pipe buffer cannot deadlock; here-strings (`<<<`) are fed from a writer thread for the same reason.

---

## 5. Line reading and history

### 5.1 REPL loop

- **shell.Shell.run**: Load history from `~/.pyshell_history`, then loop: `_read_line()` → strip → `_add_history` → `_eval` → print result. On exit, save history in `finally`.

### 5.2 Line reading

- **prompt_toolkit** drives interactive input on TTYs: standard Emacs/readline keybindings (Ctrl+A/E/K/U/W/D, history, completion), cross-platform (including macOS libedit quirks avoided). pyshell writes the full prompt string itself (so paths with spaces display correctly) and passes it to ``PromptSession.prompt()``.
- **line_reader.read_editable_line**: Wraps prompt_toolkit; non-TTY stdin uses plain ``readline()``. Tab completion calls **Shell._get_completions**. Persistent history is loaded into an ``InMemoryHistory`` each read from **Shell._history**; entries are still saved to ``~/.pyshell_history`` on exit.
- **shell._read_editable** / **_read_line**: Wrap the line reader. A logical line continues while (1) it ends with `\` or has **shell._has_unclosed_delimiters** (unclosed quotes/brackets; `#` comments are skipped, so `x = 1  # don't` does not ask for more input), or (2) it is a compound Python header still missing its body (**parser.python_block_continuation_needed**). Each step reads another physical line at the `...` prompt. A trailing `\` joins with a plain newline when the text before it has a top-level shell operator, is a block header, or is already complete Python (**shell._newline_continuation**); otherwise the backslash is kept so Python sees an explicit continuation (`total = 1 + 2 + 3 + \` + `    4 + 5`). Recalled multi-line history (embedded `\n` from prompt_toolkit) is submitted as-is without re-prompting.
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

- **Windows**: Builtins `ls`, `dir`, `cat`, `echo` are implemented in **builtins** so they work without PATH. Line editing uses **prompt_toolkit** (same as Unix).
- **Unix/macOS**: External `ls`/`cat`/etc. from PATH; line editing via **prompt_toolkit** (not raw TTY or libedit bindings).

---

## 8. Extension points

- **Callbacks**: Executor has settable callbacks for exit, history, source, and shell helper; Shell sets these in main or run.
- **Builtins**: New builtins: add to **builtins** (BUILTIN_HELP, handler in run_builtin_command or executor.run_command), and to BUILTIN_NAMES in executor if they should be recognized as commands.
- **Redirects**: New redirect op: add token handling in **parser.parse_redirects** and branch in **executor._apply_redirects**.

---

*Last updated with the codebase as of the initial design doc. When changing architecture or behavior, update this file and keep docs/API.md in sync with public functions.*
