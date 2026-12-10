# pyshell – work items (missing / limited features)

Numbered for reference. Priorities are suggestions.

---

## Input / redirects

1. **Heredoc** – `<<EOF` / `<<'EOF'` for multi-line stdin. (The tokenizer already emits `<<` as an operator word; it currently stays in argv.)
2. ~~**Command substitution** – `$(cmd)` or `` `cmd` `` to substitute command output into the command line.~~ *(Done: quote-aware — single-quoted regions stay literal, substitutions inside double quotes expand, reader-thread capture, recursion guard.)*
3. ~~**Here-strings over 64KB** – `<<<` writes through a pipe before anything reads it.~~ *(Done: a writer thread feeds the pipe, so large content cannot block.)*

---

## Line editing

1. ~~**History search** – e.g. Ctrl+R reverse search.~~ *(Done: prompt_toolkit `enable_history_search`.)*
2. ~~**Line editor session caching** – a fresh `PromptSession` was built per input line.~~ *(Done: `line_reader.LineEditor` caches the session; typed-line history and Ctrl+R state persist across reads.)*

---

## Shell conveniences

4. **`read` builtin** – Read a line from stdin into a variable (for scripts).
5. **`export` builtin** – Export a variable into the environment for child processes from shell syntax. *(Environment mutations made from Python (`os.environ[...]`) are already visible to `$VAR` expansion and child processes; `export` would add the shell-syntax side.)*
6. **`exec` builtin** – Replace shell with command.
7. ~~**Sequential commands (`;`)** – `cmd1; cmd2`.~~ *(Done: `;` is a tokenizer operator; `_eval_command_list` runs segments in order, each with its own redirects/background; the exit code is the last segment's. A bare `&` also separates lists — `cmd1 & cmd2` backgrounds the first segment.)*

17. **`;`-list output semantics** – Only the last segment's result is printed; intermediate builtin results are dropped (`pwd; echo B` shows just `B`, while bash shows the directory then `B`). A list that parses as valid Python (`pwd; pwd`) runs through `exec` and prints nothing at all. *(Design decision needed: print every segment like bash, or keep the Python-REPL semantics — currently the latter, per the "prefer Python where the line is valid Python" principle.)*

---

## Advanced expansion

7. **Brace expansion** – `{a,b,c}` or `{1..10}`.

---

## Job / process control

8. ~~**Suspend (e.g. Ctrl+Z)** – Suspend foreground process and put in job list.~~ *(Done: Unix/Linux/WSL only; Windows has no suspend; unit tests for both.)*
9. ~~**Job control in pipelines** – per-stage vs single job.~~ *(Done: a background pipeline runs as one job holding every stage process; all stages join one process group on Unix, so `fg` hands the terminal to the whole job, `kill` signals the group, and `jobs` reports the job's overall status. Pipelines containing Python stages warn and run in the foreground.)*
10. ~~**Finished-job pruning** – completed jobs stay in the job list.~~ *(Done: finished jobs are dropped with a bash-style `[id] Done` notice on stderr at the start of the next input line.)*
11. **Pipeline subshell semantics** – builtins like `cd` in a pipeline stage affect the current shell (bash runs stages in subshells). *(Design decision needed.)*
12. **fd redirects other than 0/1/2** – e.g. `3>file` parses but is warned-and-ignored (subprocess wiring only supports the standard fds).

---

## Scripting / robustness

13. **`set -e` style** – Option to exit script on first command failure.
14. **`trap`** – Shell-level signal handlers (e.g. cleanup on INT/TERM).
15. **`ulimit`** – Interface to resource limits.

---

## Documentation / polish

16. **History file format** – Document format (escaping, one entry per line, max entries) in README or help.

---

## Suggested priority order

| #  | Item | Priority |
|----|------|----------|
| 1  | Heredoc | Medium |
| 4  | `read` builtin | Medium |
| 5  | `export` builtin | Medium |
| 11 | Pipeline subshell semantics | Medium (design) |
| 17 | `;`-list output semantics | Lower (design) |
| 3, 6–10, 12–16 | Remainder | Lower |