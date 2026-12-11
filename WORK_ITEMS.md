# pyshell – work items (missing / limited features)

Numbered for reference. Priorities are suggestions.

Triaged under the **Python-first** philosophy (docs/DESIGN.md §1.1): a bash construct is kept only if it removes friction for Python users or removes a surprise for people coming from bash. Items failing that test are closed with the rationale recorded; closed items keep their numbers.

---

## Input / redirects

1. **Heredoc** – `<<EOF` / `<<'EOF'` for multi-line stdin. (The tokenizer already emits `<<` as an operator word; it currently stays in argv.) *Downgraded 2026-12 (Medium → Low): here-strings (`<<<`) and Python string literals cover most multi-line-stdin needs; weak friction case for a Python-first user.*
2. ~~**Command substitution** – `$(cmd)` or `` `cmd` `` to substitute command output into the command line.~~ *(Done: quote-aware — single-quoted regions stay literal, substitutions inside double quotes expand, reader-thread capture, recursion guard. Round-3 audit (2026-12): on POSIX the substitution runs in a **forked child** — side effects (cd, aliases, assignments) die with it, like bash's `$( )`; Windows falls back to in-process capture, a documented limitation.)*
3. ~~**Here-strings over 64KB** – `<<<` writes through a pipe before anything reads it.~~ *(Done: a writer thread feeds the pipe, so large content cannot block.)*

---

## Line editing

1. ~~**History search** – e.g. Ctrl+R reverse search.~~ *(Done: prompt_toolkit `enable_history_search`.)*
2. ~~**Line editor session caching** – a fresh `PromptSession` was built per input line.~~ *(Done: `line_reader.LineEditor` caches the session; typed-line history and Ctrl+R state persist across reads.)*

---

## Shell conveniences

4. **`read` builtin** – Read a line from stdin into a variable (for scripts). *Kept (Medium, 2026-12 triage): interactive-script convenience; the help text should point at Python's `input()` as the Python-first path.*
5. **`export` builtin** – Export a variable into the environment for child processes from shell syntax. *(Environment mutations made from Python (`os.environ[...]`) are already visible to `$VAR` expansion and child processes; `export` would add the shell-syntax side.)* *Kept (Medium, 2026-12): the shell-syntax pair to Python's `os.environ[...]`. Shell-side assignment landed 2026-12 (bare `X=$(cmd)`/`X=$Y` store namespace shell variables; `FOO=bar cmd` is a per-command prefix) — `export` is the missing persist half: it would promote a shell variable into child environments.*
6. ~~**`exec` builtin** – Replace shell with command.~~ *(Closed 2026-12: out of scope under Python-first — a bash-scripting idiom; `os.execv*` is available from the namespace for the rare case it is needed. Fails the admission test (DESIGN.md §1.1 rule 2).)*
7. ~~**Sequential commands (`;`)** – `cmd1; cmd2`.~~ *(Done: `;` is a tokenizer operator; `_eval_command_list` runs segments in order, each with its own redirects/background; the exit code is the last segment's. A bare `&` also separates lists — `cmd1 & cmd2` backgrounds the first segment.)*

17. ~~**`;`-list output semantics**~~ *(Closed 2026-12: stale — verified that `_eval_command_list` prints every segment's result (`pwd; echo B` shows the directory then `B`) and that segments re-dispatch individually, so mixed shell/Python lists work. No design decision pending.)*

---

## Advanced expansion

7. ~~**Brace expansion** – `{a,b,c}` or `{1..10}`.~~ *(Closed 2026-12: pure bash idiom with no Python counterpart — the clearest fail of the admission test (DESIGN.md §1.1 rule 2). Revisit only if script users ask.)*

---

## Job / process control

8. ~~**Suspend (e.g. Ctrl+Z)** – Suspend foreground process and put in job list.~~ *(Done: Unix/Linux/WSL only; Windows has no suspend; unit tests for both.)*
9. ~~**Job control in pipelines** – per-stage vs single job.~~ *(Done: a background pipeline runs as one job holding every stage process; all stages join one process group on Unix, so `fg` hands the terminal to the whole job, `kill` signals the group, and `jobs` reports the job's overall status. Pipelines containing Python stages warn and run in the foreground.)*
10. ~~**Finished-job pruning** – completed jobs stay in the job list.~~ *(Done: finished jobs are dropped with a bash-style `[id] Done` notice on stderr at the start of the next input line.)*
11. **Pipeline subshell semantics** – builtins like `cd` in a pipeline stage affect the current shell (bash runs stages in subshells). *(Kept (Medium, 2026-12): an isolation/correctness issue, philosophy-neutral — side effects leaking out of a stage surprise every user. Verified 2026-12: `cd pd1 | pwd` leaves the parent shell in `pd1`. External stages are now fd-chained; builtin/Python stages still run in-process.)*
12. ~~**fd redirects other than 0/1/2** – e.g. `3>file` parses but is warned-and-ignored (subprocess wiring only supports the standard fds).~~ *(Closed/parked 2026-12: advanced bash-scripting surface with no Python-first friction case; the warning already makes the gap loud.)*

---

## Scripting / robustness

13. ~~**`set -e` style** – Option to exit script on first command failure.~~ *(Closed 2026-12: bash-scripting culture — Python scripts already fail fast via exceptions, and shell-syntax lines intentionally continue after failures. Fails the admission test.)*
14. ~~**`trap`** – Shell-level signal handlers (e.g. cleanup on INT/TERM).~~ *(Closed 2026-12: Python's `signal` module is the Python-first path and is available in the namespace.)*
15. ~~**`ulimit`** – Interface to resource limits.~~ *(Closed 2026-12: rarely used even in bash scripts; no Python-first justification.)*

---

## Documentation / polish

16. **History file format** – Document format (escaping, one entry per line, max entries) in README or help.

---

## Suggested priority order

| #  | Item | Priority |
|----|------|----------|
| 4  | `read` builtin | Medium |
| 5  | `export` builtin | Medium |
| 11 | Pipeline subshell semantics | Medium (isolation fix) |
| 1  | Heredoc | Low (downgraded 2026-12) |
| 16 | History file format docs | Low |
| 6, 7, 12–15, 17 | Closed 2026-12 under Python-first triage (rationale inline) | — |