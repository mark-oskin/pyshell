# pyshell – work items (missing / limited features)

Numbered for reference. Priorities are suggestions.

---

## Input / redirects

1. **Heredoc** – `<<EOF` / `<<'EOF'` for multi-line stdin. (The tokenizer already emits `<<` as an operator word; it currently stays in argv.)
2. ~~**Command substitution** – `$(cmd)` or `` `cmd` `` to substitute command output into the command line.~~ *(Done: quote-aware — single-quoted regions stay literal, substitutions inside double quotes expand, reader-thread capture, recursion guard.)*
3. **Here-strings over 64KB** – `<<<` writes through a pipe before anything reads it; very large here-strings can block. *(Low priority.)*

---

## Line editing

1. ~~**History search** – e.g. Ctrl+R reverse search.~~ *(Done: prompt_toolkit `enable_history_search`.)*
2. **Line editor session caching** – a fresh `PromptSession` is built per input line; caching one would be faster and keep completion-menu state. *(Low priority.)*

---

## Shell conveniences

4. **`read` builtin** – Read a line from stdin into a variable (for scripts).
5. **`export` builtin** – Export a variable into the environment for child processes from shell syntax.
6. **`exec` builtin** – Replace shell with command.

---

## Advanced expansion

7. **Brace expansion** – `{a,b,c}` or `{1..10}`.

---

## Job / process control

8. ~~**Suspend (e.g. Ctrl+Z)** – Suspend foreground process and put in job list.~~ *(Done: Unix/Linux/WSL only; Windows has no suspend; unit tests for both.)*
9. ~~**Job control in pipelines** – per-stage vs single job.~~ *(Done: a background pipeline runs as one job holding every stage process; `fg` reaps all stages; `kill` signals each stage. Pipelines containing Python stages warn and run in the foreground.)*
10. **Finished-job pruning** – completed jobs stay in the job list (as `done`) until the shell exits; bash notifies and drops them. *(Low priority.)*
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
| 3, 6–10, 12–16 | Remainder | Lower |