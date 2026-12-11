# pyshell API index

Quick index of modules and functions for navigation and tooling. Use “Search in workspace” for symbol names. Docstrings in code are the source of truth; this file is a map.

---

## pyshell (package)

- **__version__**: str — Package version.
- **main()** → int — CLI entry; run REPL, script, or `-c` command. See `shell.main`.
- **Shell** — REPL and orchestration. See `shell.Shell`.

---

## pyshell.shell

### Functions

| Function | Description |
|----------|-------------|
| **main()** → int | Parse argv; run interactive REPL, script (extra args → `sys.argv[1:]`), or `-c` command. Returns exit code. |
| **_print_usage()** → None | Print usage and options to stdout. |
| **run_script(path, script_args=None)** → int | Execute a pyshell script file; script_args are exposed as sys.argv[1:] (restored afterwards). Returns exit code. |
| **_ends_with_odd_backslashes(s)** → bool | True when s ends with a live continuation backslash (odd trailing run); an even run is a series of escaped backslashes — a complete line, bash-style. |
| **_ends_with_continuation(text)** → bool | **_ends_with_odd_backslashes**, unless the backslash run sits inside a comment (`# C:\out\` ends the line, bash and Python). |
| **_protect_substitution_output(text, in_dq)** → str | Make substitution output survive re-tokenization: inside double quotes escape ``\\``, ``"``, ``$``, backtick; outside, protection is **per word** — split on IFS whitespace, single-quote-wrap (``'\\''`` trick for embedded quotes) only the fields containing shell syntax chars, splice the rest through verbatim so field splitting and globbing still apply (bash semantics). A field that looks like an assignment (``X=1``) is quoted too, so substituted text never becomes an assignment word (bash: ``$(echo X=1) cmd`` runs a command named ``X=1``). |

### Class: ShellHelper

Exposed as `shell` in the Python namespace. **Script API** for Python code and pyshell scripts (see also `help('shell')` in the REPL).

| Method | Description |
|--------|-------------|
| **run(cmd, background=False)** → int | Run one shell command line; return exit code. background=True runs in background (adds to job list). An unresolvable command reports bash-style and returns 127 (the NameError Python dispatch would raise); builtin output that is *returned* (pwd, `cd -`) is printed here too. |
| **capture(cmd)** → tuple[str, int] | Run command, return (stdout string, exit code). |
| **cd(path)** | Change directory; no args = home, `'-'` = previous (`OLDPWD`). Tracks `OLDPWD` on every successful change. |
| **pwd()** → str | Current working directory. |
| **pushd(path)** | Push cwd onto stack, cd to path; no path = swap. |
| **popd()** | Pop directory from stack and cd to it. |
| **dirs()** → str | Directory stack (cwd + pushd) as string. |
| **jobs()** → list[dict] | List of jobs: id, cmd, status ('running'\|'stopped'\|'done'), pid. |
| **fg(spec=None)** → int | Bring job to foreground; spec None or '%n'. Blocks until job finishes. |
| **bg(spec=None)** → int | Resume stopped job in background; spec None or '%n'. |
| **kill(\*args)** → int | Send signal to process/job. E.g. kill('%1'), kill('-9', '%1'). |
| **exit_code()** → int | Exit code of last command or pipeline. |
| **prompt(template=None)** → str | Get current prompt, or set prompt if template given (then return ''). |

### Class: Shell

| Method | Description |
|--------|-------------|
| **run(run_rc)** → int | Run REPL loop. run_rc=False skips .pyshellrc. Returns exit code. |
| **_run_file_in_current_shell(path)** | Run script in current namespace (source / .pyshellrc). Like bash: a failing line is reported once (`Error: …`, $?=1) and the file continues; only SystemExit stops it; $? after sourcing is the last evaluated line's (empty file → 0). File-read failures raise `OSError("cannot read …")`, reported once by the source dispatch. |
| **_run_startup_config()** | Run .pyshellrc from cwd or home if present. Delegates to **_run_file_in_current_shell**, so rc errors follow the ``source`` contract: reported once on stderr (``Error: …``, $?=1) and the file continues; an unreadable file is reported once; ``exit()`` still ends the shell at startup. |
| **_print_banner()** | Print startup banner. |
| **_add_history(line)** | Append line to in-memory history. |
| **_load_history()** | Load history from ~/.pyshell_history. |
| **_save_history()** | Write history to ~/.pyshell_history (last 2000 entries). |
| **_get_completions(line, cursor)** → list[str] | Tab completion list (commands, paths, $vars) for word at cursor. Path prefixes expand `~` (a `~/...` prefix completes against the home directory); path completion matches the word's *file part* (`sub/al` completes `sub/alpha.txt`), case-insensitively. |
| **_has_unclosed_delimiters(text)** → bool | True if more input needed (unclosed quotes/brackets). |
| **_find_matching_paren(s, open_idx)** → int | Index of matching ')'; -1 if not found. |
| **_is_subshell(line)** → bool | True if line is ( ... ) subshell form. |
| **_extract_subshell_content(line)** → str | Content between ( and ) for subshell. |
| **_parse_subshell(line)** → tuple[str, Redirects, bool] \| None | Split a leading `( ... )` form into (inner, trailing redirects, unsupported). `unsupported` is True when a pipeline, background, list, or conditional operator follows the closing `)` (needs forked job control). |
| **_run_subshell(inner, redirects=None)** | Run the inner line in a child pyshell process; with redirects (bash: `(echo hi) > f`) the child's streams wire to the targets instead of being captured and echoed. Exit code set via **_exit_from_returncode**. |
| **_eval(line)** | Evaluate one logical line: prune finished jobs → alias expansion → subshell → **_wants_python** dispatch → `run_python` or **_run_shell_line**. |
| **_eval_command_list(line)** | Run `;`- and bare-`&`-separated segments in order (**parser.split_command_list**); a `&` segment runs in the background; each is dispatched on its own; every segment's returned output prints as it runs and only the last result is returned (the REPL prints it), so the last segment's result/exit code wins. A segment that raises is reported once (``Error: …``, $?=1) and the list continues (bash and REPL-loop semantics); SystemExit (``exit``) and Ctrl-C still stop everything. |
| **_wants_python(line)** → bool | AST-aware dispatch: a Python statement that is not a bare expression (assignment, import, block, …) is always Python (**_python_owns_line** — `id = 5`, `x = a \| b`); otherwise shell wins on top-level `\|`/`&&`/`\|\|`/trailing `&`, when a command name is glued to `;`/`&` (`pwd;` is a command list), or when the first word names a command (alias, builtin, path, PATH-resolvable); bare namespace names and everything else valid run as Python. A separator-containing word is a path only when it starts `./`, `../`, `~`, `/`, or its first component is an existing directory — arithmetic like `1/0` stays Python. **_command_word** splits a glued redirect off the first word (`pwd>out`). |
| **_run_shell_line(line, expand_subst=True, background=False)** | Run a shell line. A bash-only control-flow keyword at a command position (**_bash_control_flow_keyword**, checked on the raw line, substitutions opaque) is reported once — *bash control-flow syntax isn't supported — use Python blocks (found: 'kw')*, $?=1 — and nothing runs. `;`/`&` lists and `&&`/`\|\|` chains are split on the **raw** text (substitutions opaque, parentheses respected) and each segment is dispatched via **_eval_one**, so its substitutions run at its own turn and substituted text is never re-read as Python. A single segment is substituted, then a leading `!` negates its status; pipelines get per-stage redirects; otherwise **run_command**, told the substitution's status (`x=$(false)` → 1). |
| **_bash_control_flow_keyword(line)** → str \| None | First bash-only control-flow keyword (`if/then/else/elif/fi`, `while/until/do/done`, `case/esac`) at a command position: the first word of a `;`/`&`/`|`-separated segment, unquoted (a quoted keyword is an argument, as in bash). Comments are ignored by the splitters; `for` is not in the set (Python owns it — a bash `for` loop is caught by its `do`/`done`). |
| **_eval_conditional(chain)** | Run &&/|| chain with bash semantics (skipped segments do not change the tracked status); every executed segment's returned output prints as it runs, only the last is returned. A segment that raises is reported once (`Error: …`) and counts as a failure ($?=1). A trailing `&` on the whole chain runs the chain in the foreground without detaching a phantom background job (backgrounding a chain needs fork). |
| **_eval_one(cmd_line, background=False)** | Dispatch one raw list/chain segment: alias expansion, subshell, Python, or **_run_shell_line** (which substitutes it). |
| **_read_editable(prompt)** → str \| None | Read one line with the prompt_toolkit (TTY). |
| **_read_line()** → str \| None | Read one logical line (backslash continuation joined by **_join_backslash**, unclosed delimiters per **_delimiters_incomplete**, decorators; then block mode: blank line or dedented line ends it unless the line still belongs to the block — **_continues_block**; dedented lines are pushed back via `_pending_lines`); multiline history bypasses re-prompting. |
| **_line_complete(line)** → bool | False when the line ends with an odd run of `\` outside a comment (**_ends_with_continuation** — an even run is escaped backslashes, a complete line), has unclosed delimiters (**_delimiters_incomplete**: for a command line only a quote opened at a word start), is a Python block header missing its body, or ends with a decorator awaiting its `def`. |
| **_join_backslash(acc, cont)** → str | Join a continuation line onto text ending in `\`: plain newline after a top-level shell operator; backslash kept on a shell command; on Python, the explicit joining when it parses, else the newline reading when that parses, else the joining. |
| **_continues_block(block, raw, header_indent)** → bool | True when a line at or left of a block header's indentation still belongs to the block: `else`/`elif`/`except`/`finally` at the header's indentation, a comment line, or text inside a still-open string/bracket. |
| **_is_python_paren_line(line, inner)** → bool | True when a `(`-led line is Python (`(1 + 2) * 3`, `(a, b) = 1, 2`, `(y := 3)`), not a subshell. |
| **_iter_script_lines(content)** | Iterator of logical lines for scripts/`.pyshellrc`/`source` files, same rules as the REPL: backslash joining per **_join_backslash** (a comment line never continues), quotes opened at a word start, decorators, and block headers accumulate while lines stay indented deeper or still belong to the block (**_continues_block**); the first other dedented line ends the block and is re-processed. |
| **_run_and_capture(line)** → tuple[str, int] | Run one line and capture its stdout; returns (output, exit code). On POSIX it **forks** (**_run_and_capture_forked**): the child inherits the namespace (so `$(pwd)` works) but its side effects — cwd, aliases, os.environ, assignments — die with it (bash-subshell semantics); it rebinds fds 1/2 to capture pipes, contains SystemExit (`exit` inside `$(...)` ends only the substitution), reports a failing line once on stderr with code 1, and exits via `os._exit`; the parent drains both pipes on reader threads (large output cannot deadlock), waits, and forwards the child's stderr. On Windows (or if fork fails) it falls back to the in-process path (**_run_and_capture_inline**: stdout wired to a real pipe, SystemExit contained, `_running` restored) — there side effects leak. |
| **_capture_substitution(sub)** → str | Run one command substitution with a recursion guard; return its stdout. Its exit code is recorded on the executor ($?) and in `_last_subst_code`, which a command-less line (`x=$(false)`) reports as its status. |
| **_expand_command_substitution(line)** → str | Replace ``$(...)``, backtick and ``$((...))`` substitutions (quote-aware scan via **tokenizer.subst_span_end**; single-quoted and ``$'…'`` text is literal; an unquoted ``#`` comment ends the scan, so nothing in a comment runs). Backtick bodies get bash's backslash processing (**_unescape_backtick**). Output is passed through **_protect_substitution_output** so syntax characters in it are not re-parsed as operators or re-expanded. In an assignment RHS — leading ``NAME=`` words, or ``NAME=`` operands of export/declare/local/readonly/typeset — or a redirect target, every substitution in the word is quoted as one field (**_quote_substitution_field**) — bash never word-splits there, so ``x=$(echo a b)$(echo c d)`` binds "a bc d". A depth guard (**_SUBST_MAX_DEPTH** = 20) stops runaway nesting: at the limit the line is left unexpanded with a stderr warning. |
| **_eval_arithmetic(expr)** → str \| None | ``$((expr))``: nested substitutions and ``$VAR`` expand first, then expr is evaluated as a **Python expression** with bare names resolved in the shell namespace (numeric strings read as numbers, unset names are 0 — **_ArithNames**). A bool prints as 1/0; an error is reported (`pyshell: arithmetic: …`) and expands to nothing (None). |
| **get_history()** → list[str] | Return history list (for history builtin). |
| **request_exit(code)** | Set _running=False and raise SystemExit. |

#### Multiline input (`_read_line`)

Continuation while the line is incomplete (**_line_complete**): an odd trailing run of `\` outside a comment (**_ends_with_continuation**), unclosed delimiters (quotes/brackets; `#` comments skipped; on a command line only a quote opened at a word start), a decorator awaiting its `def`, or a Python block header missing its body. A trailing `\` is joined per **_join_backslash** (plain newline after a shell operator; kept on a shell command; on Python, explicit joining when it parses, else the newline reading). Block headers keep reading until a blank line or a dedented line (pushed back for the next logical line) — `else`/`elif`/`except`/`finally`, comments and text inside an open string continue the block.

Embedded `\n` from recalled history skips all of this. Pipeline lines with unquoted `|` need `\` on each continued line because block detection does not apply to shell prefixes like `cat f |`.

---

## pyshell.line_reader

| Function | Description |
|----------|-------------|
| **LineEditor** | Class: reads editable lines with a cached prompt_toolkit session (history/search state persists across reads). TTY: prompt_toolkit; pipe: ``readline()``; tests: ``key_source``. |
| **read_editable_line(prompt, \*, history, complete, key_source=None)** → str \| None | Thin wrapper: ``LineEditor(...).read(prompt)``. |
| **word_at_cursor(line, cursor)** → tuple[str, int] | Word ending at cursor and its start index. |
| **apply_completion(line, pos, replacement, \*, append_space=True)** → tuple[str, int] | Replace word at cursor with completion. |
| **IterableKeySource** | Test helper: feed normalized key events from an iterable. |

---

## pyshell.tokenizer

| Function | Description |
|----------|-------------|
| **Word** | ``str`` subclass carrying ``quote`` (``""``/``"'"``/``'"'``, whole-word summary) and ``esc``, a per-character quoting mask: ``"n"`` unquoted, ``"l"`` backslash-escaped, ``"s"`` single-quoted or ``$'…'``, ``"d"`` double-quoted. Built with a quote and no mask, every character gets that quote's context. Compares equal to plain strings. |
| **tokenize(line)** → list[Word] | Split into words: strips quotes (recording context), resolves backslash escapes outside single quotes, decodes ``$'…'``, removes backslash-newline, keeps ``$(…)``/backtick spans whole, splits operators (``\|``, ``\|\|``, ``&&``, ``&``, ``>``, ``>>``, ``<``, ``<<<``, ``&>``, ``&>>``, fd forms) regardless of spacing, drops ``#`` comments that start a word. Digits form an fd prefix only when bare — quoted/escaped digits (``"2">f``, ``\2>f``) are an argument plus a plain redirect (bash). ``#`` after an empty quoted word (``""#x``) is a literal argument character. An unclosed quote at end of input keeps the quote character in the word (``echo don't`` → ``don't``; bash errors, pyshell stays lenient). |
| **is_plain_word(word)** → bool | True when ``word`` carries no quote or backslash-escape context (plain ``str`` items count as plain). Operators act only on plain words. |
| **is_operator(word, text)** → bool | True when ``word`` is the unquoted, unescaped operator ``text`` (a word produced from backslash escapes is a literal argument, never an operator). |
| **is_comment_at(line, i)** → bool | True when ``line[i]`` is a ``#`` starting a comment (line start, after whitespace including a newline, or after an operator; callers must be outside quotes). |
| **subst_span_end(line, i)** → int | End index (exclusive) of the ``$(…)`` or backtick substitution starting at ``line[i]`` — quote- and nesting-aware — or -1 when there is none or it is unterminated. Used by every splitter so substitutions are opaque. |
| **ansi_c_span(line, i)** → tuple[str, int] \| None | Decode the ``$'…'`` span starting at ``line[i]``: (decoded text, end index), or None when unterminated. |
| **has_top_level_shell_op(line)** → bool | True when the line has an unquoted top-level ``\|``, ``&&``, ``\|\|``, or trailing ``&`` (quotes, triple-quoted strings, comments, and bracketed regions skipped; redirects deliberately excluded). |

Constants: **QUOTE_NONE/QUOTE_SINGLE/QUOTE_DOUBLE**, **PIPE/PIPE_OR/AND_AND/BACKGROUND**, **REDIRECT_OPS**, **FD_REDIRECT_RE**, **FD_DUP_RE**.

---

## pyshell.parser

| Function | Description |
|----------|-------------|
| **parse_line(line)** → tuple | Classify line: ("python", source) or ("command", argv) or ("pipeline", list of argv). argv words are **tokenizer.Word** (str-compatible). Path-qualified argv[0] (``dir/script``) is always a command; bare Python operators between words (``a + b``) classify as Python. Lines with a top-level ``&&``/``\|\|`` are never classified as pipelines (bash binds ``\|`` tighter; the shell routes conditionals through **split_conditional**). |
| **is_complete_python(source)** → bool | True if source is syntactically complete Python (module mode). |
| **python_block_continuation_needed(source)** → bool | True when source is a compound header (e.g. `for`/`while`/`if`) still missing its body. |
| **_is_single_identifier(line)** → bool | True if line is exactly one identifier. |
| **_is_python(line)** → bool | True if line parses as valid Python. |
| **_is_shell_command_expression(line)** → bool | True when ast parses the line as a simple expression like ``ls -la`` (shell flags); False when bare Python operators appear between words. |
| **has_unquoted_redirect_or_background(line)** → bool | True if redirect tokens (including bare ``>&N`` duplicates) or trailing & are present outside quotes and escapes (tokenizer-based; malformed input does not raise). |
| **_split_pipeline(line)** → list[str] | Split by unquoted, unescaped \| respecting quotes and backslash escapes (escape pairs preserved in segment text); ``\|\|`` connectors stay in segment text (not split points); segment strings. |
| **has_conditional(line)** → bool | True if unquoted, unescaped && or \|\| outside ``#`` comments. |
| **split_conditional(line)** → list[tuple] | Split by unquoted, unescaped &&/\|\|; [(segment, connector), ...]; segments are raw text (quotes and backslash escapes preserved). |
| **split_sequential(line)** → list[str] | Split by unquoted top-level `;` into raw segments; empty segments dropped. |
| **split_command_list(line)** → list[tuple] | Split by top-level `;` and bare `&` (never `&&`/`||`, which are conditional connectors, and never the `&` inside an fd-duplicate redirect `2>&1`/`>&2`, which belongs to the operator) into [(segment, terminator), ...]; terminator is ";", "&", or None for the last segment. Quotes, escapes, and comments honored exactly as in split_sequential; empty segments dropped. |
| **parse_redirects(line)** → tuple | (argv, redirects, background). argv words are **Word**; redirects: (op, target Word or None) with op in `>`, `>>`, `<`, `<<<`, `2>`, `2>>`, `2>&1`, a bare `>&N` duplicate (e.g. `>&2`; other N are warned and ignored by the executor), `1>&2` (target None for the duplicate forms). `&>f`, `&>>f` and `>&f` (non-numeric target) redirect both streams: `(">"|">>", f)` + `("2>&1", None)`. Operators split regardless of spacing; dangling operators and ``<<`` (heredoc, unsupported) stay in argv. |

---

## pyshell.executor

### Class: Executor

| Method | Description |
|--------|-------------|
| **set_shell_helper(helper)** | Set object exposed as `shell` in namespace. |
| **set_exit_callback(callback)** | Callback for exit(code). |
| **set_history_callback(callback)** | Callback returning history list. |
| **set_prompt(s)** | Set prompt template; None = default. Placeholders: {cwd}, {base}, etc. |
| **set_source_callback(callback)** | Callback(path) to run script in current shell. |
| **get_aliases()** → dict | Copy of aliases. |
| **set_alias(name, value)** | Define alias. |
| **unalias(name)** | Remove alias. |
| **_get_namespace()** → dict | Namespace for Python (env, builtins, last_exit_code, shell). Env-injected names are refreshed from **os.environ** on every call (**_refresh_env_in_namespace**): mutations are visible to `$VAR`, removals leave the namespace, and a name Python reassigned is never overwritten. |
| **_set_exit_code(code)** | Set _last_exit_code and namespace["last_exit_code"]. |
| **get_prompt()** → str | Current prompt string (placeholders expanded). |
| **get_jobs()** → list[dict] | Snapshot of job list: id, cmd, status ('running'\|'stopped'\|'done'), pid. |
| **_prune_finished_jobs()** | Drop finished background jobs with a bash-style `[id] Done`/`Exit N`/`Terminated` notice (status from the last stage; command shown as typed) on stderr (wording via **_finished_state**, shared with the ``jobs`` table's **_job_display** so user-facing text never disagrees); called at the start of every Shell._eval. |
| **run_python(source, original_line)** | Execute Python source; return value for expressions. |
| **run_command(argv, redirects, background)** | Run one command (builtin or external). argv entries may be **tokenizer.Word** (quote-aware expansion). Leading `NAME=value` words are shell-side assignments (bash convenience, reached only on lines that cannot parse as Python): every word an assignment → a shell variable stored in the shared namespace, and in os.environ too when the name is already exported (**_assign_shell_variable**); redirects still apply; exit 0, or the substitution's status the shell passes in `_subst_status` (`x=$(false)` → 1); assignments before a command join only that command's environment (os.environ is injected for the duration of the call and restored after) and do not persist — the command's own arguments and redirect targets are expanded first (`FOO=bar echo $FOO` sees the old value); values are var/tilde-expanded (tilde also after unquoted `:`), never globbed; a `NAME=` head must be unquoted (`'X'=1` is a command word); assigning a shell-managed name (`sys`, `shell`, `last_exit_code`) is refused (stderr, exit 1). The assignment-unaware body is **_run_command_impl**. Builtins honor the command's redirects (**_run_builtin_with_redirects**: sys.stdout/sys.stderr/sys.stdin are pointed at the redirect targets for the builtin's duration; returned output like pwd/dirs is written to a stdout target, or returned to the caller when there is none — bash: `pwd > f` writes f). An empty argv with redirects still applies them (bash: `> f` creates/truncates f) with exit code 0, or 1 when a target cannot open. Background output goes to **sys.stdout** when it has a fileno (bash prints background output), else it is discarded; job notices (`[id] pid`) go to **stderr** so they never pollute captured stdout. sys.stdout is flushed at entry so earlier buffered Python output reaches the pipe before child output (source order). |
| **_run_export(args)** → int | The `export` builtin: `export NAME=value …` / `export NAME` move shell variables into the environment; `-n` unexports (the shell variable stays); bare or `-p` lists `declare -x NAME="value"` sorted; an invalid identifier reports `pyshell: export: `x': not a valid identifier` (rc 1); shell-managed names are refused. NAME=value operands are expanded like assignments (no word splitting). |
| **_split_assignments(argv, env)** → (assignments, rest) | Split leading `NAME=value` words from a command's argv (shell-side assignment): returns (name, expanded value) pairs — values via **expand_assignment_value**, never globbed — and the remaining argv. The first non-assignment word ends the run, so `cmd X=1` leaves `X=1` as a plain argument. |
| **run_pipeline(segments, redirects, background, segment_sources=None, segment_redirects=None, segment_python=None)** | Run pipeline. Redirects apply **per stage**: with **segment_redirects** each stage gets its own list; otherwise the legacy single list is split (**_normalize_stage_redirects**: stdin ops to the first stage, output ops to the last). **segment_python** is the caller's per-stage Python classification (the shell passes `_wants_python` per segment so a stage runs exactly like the same line standalone); when absent, stages are classified with **parse_line**. With **segment_sources**, Python stages run in the REPL namespace (prior stdout → **sys.stdin**); builtins run in-process as stages. `exit`/SystemExit in a stage ends the stage with its code, not the shell. Foreground: consecutive external stages are **fd-chained** (launched, not communicated; stdout pipe → next stdin), so a producer that only exits when consumed (`yes \| head -3`) runs concurrently with its consumer instead of deadlocking the shell; deferred stages are reaped best-effort at the end and their captured stderr is drained on a thread. The pipeline's exit code is the last stage's. Background: all-external pipelines run as one job holding every stage; pipelines with Python stages — or builtin stages other than `true`/`false` no-ops — warn and run in the foreground. Leading assignment words split per stage (**_split_assignments**): `FOO=1 cmd` prefixes join only that stage's env (Popen env for external stages; run_command's wrapper for builtin stages), and an all-assignment stage is a silent no-op — bash runs every stage in a subshell, so the variable dies with the stage. |
| **_run_pipeline_background(segments, redirects, segment_redirects=None)** | Start an all-external pipeline as one background job (chained with pipes; not waited). Each stage applies its own redirects; a non-last stage with a stdout redirect writes to the target and creates **no** pipe (the next stage sees EOF, bash-style). `true`/`false` stages still create/truncate their redirect targets. The parent closes each pipe read end after handing it to the next child (no fd leaks; `yes | true &` does not hang). Job notices go to **stderr**. |
| **_run_python_pipeline_stage(source, stdin_text, stdin_file=None)** → str | Execute one Python pipeline stage; return captured stdout for the next stage (reader thread drains the pipe, so large output cannot deadlock). An explicit ``<`` redirect (**stdin_file**, from _apply_redirects) beats piped **stdin_text** and is wired to sys.stdin (the caller owns and closes it). The stage's expression value becomes its output: strings pass through verbatim (pipe data, no added newline), other values print REPL-style — `2 + 2 \| cat` carries 4 into the pipe. |

#### Jobs and job control

- **Starting jobs**  
  - **Foreground**: `run_command(argv, redirects, background=False)` (default). Runs the command and waits; on Unix with a TTY, Ctrl+Z suspends it and adds it to the job list.  
  - **Background**: `run_command(argv, redirects, background=True)` or `run_pipeline(..., background=True)`. Starts the command (or whole pipeline) in the background and adds it to the job list; returns immediately. Output goes where the shell's would (sys.stdout when it has a fileno, a redirect target otherwise).

- **Listing jobs**  
  - **Shell**: `jobs` builtin prints id, pid, status (running/stopped/done), and command.  
  - **API**: `get_jobs()` returns a list of dicts with `id`, `cmd`, `status`, `pid` for programmatic use.

- **Job control (shell builtins)**  
  - **fg [%jobid]** — Bring a job to the foreground; wait for it. Optional `%n` selects job by id; no arg = most recent. On Unix, sends SIGCONT if the job was stopped and restores the terminal.  
  - **bg [%jobid]** — Resume a stopped job in the background (sends SIGCONT). Optional `%n` selects job; no arg = most recent.  
  - **kill [-s SIG | -n N | -SIG] [--] pid | %job [...]**, **kill -l** — Send a signal (default SIGTERM) to process(es) or job(s) (`%N`, `%%`, `%+`, `%-`; negative pids are groups). E.g. `kill -9 %1`, `kill -s HUP %1`. An invalid spec reports and sends nothing (rc 1); a stopped job also gets SIGCONT.

- **Platform**  
  - **Unix (TTY)**: Full job control (suspend with Ctrl+Z, fg/bg with terminal handoff).  
  - **Windows**: Background jobs and `fg` (wait) work; no suspend (Ctrl+Z) or process-group signals.

### Module-level functions

| Function | Description |
|----------|-------------|
| **_safe_stdin()** | stdin for subprocess; DEVNULL if no fileno. |
| **_join_process_group(pgid)** | preexec_fn factory (Python 3.10 fallback only): background pipeline stages join the job's process group. |
| **_process_group_kwargs(pgid)** → dict | Popen kwargs placing the child in the job's process group (POSIX): ``pgid=None`` → the child leads a new group (setpgid(0,0)); otherwise joins ``pgid``. Python 3.11+ passes the native ``process_group`` parameter — setpgid runs in C in the child, avoiding ``preexec_fn``, which CPython documents as unsafe when the parent has threads (pyshell runs drain/feed/writer threads). 3.10 falls back to **_child_own_process_group**/**_join_process_group**; Windows gets ``{}`` (callers pass CREATE_NEW_PROCESS_GROUP). |
| **_finished_state(rc)** → str | Bash-style notice word for a finished job: ``Terminated`` on signal death (rc < 0), ``Exit N`` for a non-zero status, else ``Done``. |
| **_job_display(procs, pid)** → str | User-facing job status for the ``jobs`` table: bash-style capitalized words (``Done``/``Terminated``/``Running``/``Stopped``); the ``shell.jobs()`` API keeps the lowercase **_job_status** contract. |
| **_has_fileno(stream)** → bool | True if stream has fileno(). |
| **_open_redirects(redirects)** → tuple | The fd model behind **_apply_redirects**: evaluates redirects in order as fd operations (``2>e 2>&1 >o``, ``>a 2>&1 >b`` match bash); returns a 5-tuple. |
| **_apply_redirects(redirects)** → tuple | (stdout_f, stderr_f, stdin_f, stderr_to_stdout). Honors redirect order (bash semantics for ``2>&1`` vs ``>``); ``>&2``/``1>&2`` send stdout to the open stderr file when there is one, else a duplicate of the real stderr fd (never ``sys.stderr`` itself, so callers can always close what they get); self-duplicates (``>&1``, ``1>&1``, ``2>&2`` — dst == src) are accepted silently as bash no-ops; other fd-dup forms warn and are ignored. On a failed open, closes every stream already opened for the set and re-raises **OSError** (callers report via **_report_redirect_error** and exit 1). |
| **_report_redirect_error(e)** | Print a bash-style error (``pyshell: <target>: <strerror>``) for a failed redirect open. |
| **_system_exit_code(e)** → int | Exit status for a caught SystemExit: None → 0, an int → itself, anything else → 1. |
| **_exit_from_returncode(code)** → int | Normalize a subprocess returncode into a shell exit code: None → 0, negative (killed by signal N) → 128 + N (bash-style), else unchanged. Used at every returncode → exit-code conversion. |
| **_normalize_stage_redirects(segments, redirects, segment_redirects)** | Per-stage redirect lists for pipelines; returns **segment_redirects** as-is when given, else splits the legacy list (stdin ops → first stage, output ops → last). |
| **_process_stopped(proc)** → bool | True if a Popen-managed child is stopped (WNOHANG peek). Consumed exit/signal statuses are synced into ``proc.returncode`` so a later ``poll()``/``wait()`` cannot hit ECHILD and misreport 0. |
| **_run_builtin_jobs(jobs)** | Print job list (id, pid, status, cmd); status is the bash-style capitalized display word (**_job_display**). |
| **_run_builtin_fg(jobs, set_exit_code, job_spec)** | Bring job to foreground; job_spec None or '%n'. |
| **_run_builtin_bg(jobs, job_spec)** | Resume stopped job in background; returns 'ok'\|'no_job'\|'not_stopped'. |
| **_run_builtin_kill(args, jobs, set_exit_code)** | kill [-s SIG \| -n N \| -SIG] [--] pid \| %job [...]; kill -l. Messages: ``invalid signal specification``, ``arguments must be process or job IDs``, ``(pid) - No such process``. |
| **_is_expression_statement(tree)** → bool | True if AST is single expression. |
| **_is_bare_name(tree)** → bool | True if AST is single Name. |

Command PATH resolution lives in **pyshell.command_resolve** (see below).

---

## pyshell.subprocess_env

| Function | Description |
|----------|-------------|
| **subprocess_env()** → dict[str, str] | Copy of ``os.environ`` for child processes; drops ``VIRTUAL_ENV`` when it does not match ``<cwd>/.venv``. |

---

## pyshell.command_resolve

| Function | Description |
|----------|-------------|
| **path_lookup_names(name)** → list[str] | Ordered PATH names to try (``program`` → ``program``, ``program.py``; ``program.`` → ``program.py``). |
| **resolve_command_argv(argv, \*, path_env=None)** → list \| None | Resolve ``argv[0]``. Unqualified: non-executable ``.py`` on PATH runs via ``sys.executable``; other non-executable files on PATH resolve to themselves so the exec reports permission denied (126, bash-style) instead of command-not-found (127). Path-qualified (``./prog``): the literal path only — no ``.py`` fallback (bash: ``./prog`` with only ``./prog.py`` is 127), and an explicit ``./prog.py`` execs directly (non-executable → 126); the trailing-dot shorthand (``prog.`` → ``prog.py``) may still run via the interpreter. |
| **lookup_command(name, \*, path_env=None)** → str \| None | Path for ``which`` / ``type`` (script path when run via Python). Successful lookups are cached (keyed by name and PATH); misses are not, so late arrivals still resolve. |

---

## pyshell.builtins

### Constants

- **BUILTIN_HELP**: dict[str, str] — One-line help per builtin.
- **EXTENDED_HELP**: dict[str, str] — Long help for prompt, quoting, windows.

### Functions

| Function | Description |
|----------|-------------|
| **run_mkdir(argv)** → bool | Create dirs. Options: ``-p``/``--parents``, ``-v`` (print each created dir), ``-m MODE``/``-mMODE``/``--mode=MODE`` (octal, applied with chmod after creation; a symbolic mode is ``invalid mode``, rc 1), ``--``, and combined flags (``-pv``). Pure Python, so Windows works too. Return True if all ok; False (with a stderr message) on unrecognized options or missing operands. Creation failures report bash-style with plain strerror: ``mkdir: cannot create directory 'md': File exists`` (never the raw errno repr). |
| **run_cat(argv)** → tuple[str, int] | Print file contents (Windows builtin). Returns (contents, exit code): exit 1 when any file could not be read, with a bash-style plain-strerror message on stderr; good files still concatenate. |
| **run_echo(argv)** → str | Print args; -n = no newline (Windows builtin). |
| **run_ls_dir(argv)** → tuple[str, int] | List directory like ls (Windows builtin). Returns (listing, exit code). Errors (missing files, permission denied) go to **stderr** and set the code to 1 while the rest still lists; an unrecognized ``--`` option prints the error plus usage to stderr and lists nothing (exit 1); entries sort interleaved by name (no dirs-first grouping); ``path:`` headers appear only for multiple operands, as bash. |
| **make_builtins(exit_callback, get_history, aliases, set_prompt, set_exit_code)** → dict | Build namespace of Python callables (cd, pwd, run, help, etc.). run()/run_capture() record their exit code via set_exit_code (signal death normalizes to 128+N); run_capture decodes output with ``errors="replace"`` so undecodable bytes cannot crash the shell. |
| **run_builtin_command(name, args)** → str \| int \| None | Run builtin by name; an int return is the exit code (e.g. `cd -` without `OLDPWD` → 2, `help nosuchtopic` → 1); None if not a builtin. `cd` joins args **without** stripping (bash: `cd "  "` is a bad path, rc 1); `cd` with no args goes home, `cd ""` is a no-op (rc 0), and a missing directory is an error (no home fallback). `env` with operands falls through to the external env (bash: `env FOO=1 cmd` runs cmd). |
| **update_pwd_env()** | Set `$PWD` to `os.getcwd()` (physical path). Called after every successful cd/pushd/popd and once at `Shell` startup, so `$PWD` never goes stale (bash syncs PWD on cd). |

---

## pyshell.expansion

| Function | Description |
|----------|-------------|
| **expand_vars_in_string(s, env)** → str | Replace $VAR, ${VAR}, and $? (env["last_exit_code"]) from env. Unsupported forms warn on stderr naming the construct instead of silently going empty (DESIGN.md §3.4): a `${...}` body that is not a simple name (operator `:- :? := :+`, length `#`, substring `%`, positional) expands to empty with a warning; `$1`-style (one digit: `$1st` is `$1` + `st`) expands to empty with a warning; `$*`, `$@`, `$!`, `$-`, `$$` stay literal with a warning. Simple names, `$?`, and masked (quoted/escaped) `$` are silent. |
| **expand_tilde(s)** → str | Expand ~ and ~user to home path. |
| **expand_glob_argv(argv)** → list[str] | Expand tokens containing *, ?, ** to paths. |
| **expand_command_argv(argv, env)** → list[str] | Quote-aware expansion of command words, per character (Word.esc): `$` expands in unquoted and double-quoted text; `~` only in an unquoted prefix; glob only when an unquoted, unescaped `*`/`?` is present, with quoted/escaped glob characters matched literally (`\\*.$ext`, `"$d"/*.txt`). An unquoted word that expands to nothing is dropped (bash); `""` stays an argument. |
| **expand_assignment_value(item, env, offset=0)** → str | Quote-aware expansion of an assignment right-hand side, per character: single-quoted literal; double-quoted/unquoted vars; tilde at the start and after each unquoted `:` (`X=/a:~/bin`). Never globs (bash rule). `offset` skips the `NAME=` prefix of a full assignment word. |
| **expand_redirect_path(path, env)** → str \| None | Quote-aware, per-character expansion (tilde, vars; no glob) of a redirect target or here-string content. |

---

*When adding or changing public functions, update this index and the corresponding docstrings in code.*
