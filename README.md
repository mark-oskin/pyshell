# pyshell

A command-line shell written in Python with **Python-like syntax**. Use Python expressions and statements interactively, or run external commands the same way you would in a traditional shell.

## Features

- **Python syntax**: Assign variables, evaluate expressions, call functions, use `print()`, etc. A bare name that exists in the namespace (`total`, `last_exit_code`) evaluates as Python; everything else that isn’t a command runs as Python too.
- **Shell commands**: Type a command and arguments (e.g. `ls -la`, `git status`); when the first word is an alias, builtin, or resolves on PATH, the line runs as a command even if it also parses as Python.
- **Multiline input**: Pure Python blocks get automatic `...` prompts; shell pipelines with Python stages use `\` at the end of each line (see [Multiline input at the prompt](#multiline-input-at-the-prompt)).
- **Built-in commands**: `cd`, `pwd`, `exit`, `env`, `alias`, `unalias`, `jobs`, `fg`, `bg`, `help` (as commands or from Python). You can type `pwd` or `pwd()` — both work.
- **PATH**: External commands (e.g. `ls`) are resolved using your `PATH`. On **Windows**, `ls`, `dir`, `cat`, and `echo` are built-in (Unix-style) when not on PATH.
- **true / false**: Built-in no-ops that set exit code 0 or 1 (e.g. for `false || echo failed`).
- **mkdir**: Built-in `mkdir` supports `-p` / `--parents`, `-v`, `-m MODE` (octal) and `--` on all platforms.
- **Aliases**: `alias ll='ls -la'` then type `ll`; `unalias ll` to remove. Use `alias` with no args to list, `alias name` to print one definition (exit 1 if missing).
- **Redirects**: `> file`, `>> file`, `< file`, `<<< string` (here-string), `2> err`, `2>> err`, `2>&1`, `>&2`, `&> both`, `&>> both` (e.g. `echo hi > out.txt`, `echo err >&2`, `cat <<< "hello"`). A redirect with no command (`> file`) still creates/truncates the file.
- **Background jobs**: End a command (or a whole pipeline) with `&` to run in background; `jobs` to list, `fg` to bring last job to foreground. Finished jobs are dropped with a `[id] Done`/`Terminated` notice on the next prompt. Ctrl-Z stops a running foreground command or pipeline of external commands (`[1]+ Stopped …`); `bg` resumes it in the background and `fg` brings it back. `kill` accepts `-SIG`, `-s SIG`, `-n N` and job specs (`%1`, `%%`).
- **Sequential commands**: `cmd1; cmd2` runs each segment in order, each with its own redirects and background flag; the exit code is the last segment's. A failing segment reports its error and the list continues (bash). A bare `&` also separates (`cmd1 & cmd2` backgrounds the first, like bash). A `#` that starts a word begins a comment — operators inside it are ignored (bash-style).
- **Custom prompt**: `prompt(">>> ")` or `prompt("{base} $ ")`; placeholders: `{cwd}`, `{base}`, `{user}`, `{hostname}`, `{time}`, `{exit}`, `{jobs}` (see [Prompt placeholders](#prompt-placeholders)).
- **Tab completion**: Commands (builtins + PATH), filenames (including `~/...` against your home directory), and variables.
- **Pipelines**: `cmd1 | cmd2` (e.g. `pwd | cat`). Redirects apply per stage (`echo a > f1 | cat > f2`). Builtins work as stages, and `exit` in a stage ends the stage — not the shell (bash runs stages in subshells). Stages that are valid Python run in the REPL namespace with prior stdout on `sys.stdin` (e.g. `cat file | for line in sys.stdin: ...`). **Python scripts on PATH**: if `program` is not found but `program.py` is, pyshell runs it (``program.`` also resolves to ``program.py``). **History** (persistent in `~/.pyshell_history`) and **last exit code** (`last_exit_code`, also `$?`). **Scripts**: `pyshell script.psh` (extra arguments are available to the script as `sys.argv[1:]`).
- **Startup config**: Put commands or Python in `~/.pyshellrc` or `./.pyshellrc`; they run automatically when the REPL starts.
- **Glob expansion**: Command arguments like `*.py` or `src/**/*.py` are expanded to matching paths. A backslash-escaped `*` or `?` (e.g. `a\*`) stays literal while the rest of the word still globs (bash judges each character on its own).
- **~ expansion**: `~` and `~user` in command arguments expand to home directories (e.g. `cd ~`, `cat ~/.pyshellrc`).
- **$VAR expansion**: In commands, `$HOME`, `${PATH}`, etc. are expanded from the environment (e.g. `echo $PATH`). Mutating `os.environ` from Python is reflected in later expansions. Unsupported parameter expansions (`${X:-def}`, `${#X}`, `$*`, `$1`) warn on stderr naming the construct instead of silently going empty.
- **Variable assignment**: `x=$(echo hello)` or `X=$Y` stores a shell variable in the shared namespace (visible to `$VAR` expansion and your Python code); its status is the substitution's (`x=$(false)` sets `$?` to 1). Assigning a name that is already in the environment updates the environment too (`PATH=$PATH:~/bin` reaches child processes). `FOO=bar cmd` sets `FOO` in that command’s environment only, for that command. Lines that parse as Python stay Python — `X=abc` is a Python assignment, and `id = 5` binds a variable rather than running `/usr/bin/id`.
- **export**: `export NAME=value`, or `export NAME` for an existing shell variable, puts it in the environment of every later command; `export -n NAME` takes it out again; `export` alone lists exported variables.
- **Command substitution and arithmetic**: `$(cmd)` and `` `cmd` `` insert a command's output (each runs in a forked child, so `cd` inside it does not leak; substitutions in a `;`/`&&` list run when their own segment runs). `$((expr))` evaluates a **Python** expression over shell variables — `$((n + 1))`, `$((7 // 2))`; an unset name counts as 0.
- **Subshell**: Wrap a command in parentheses to run it in a new pyshell process: `( cd /tmp && pwd )`, also as one part of a list (`(cd build && make) || echo failed`). Changes (e.g. `cd`, variables) inside the subshell do not affect the current shell. Distinct from `$( ... )` (command substitution). A parenthesized line that is Python — `(1 + 2) * 3`, `(a, b) = 1, 2` — stays Python.
- **Negation**: `! cmd` runs `cmd` and inverts its exit status.

## Installation

From the project directory:

```bash
pip install -e .
```

Or run without installing:

```bash
python -m pyshell
```

After install, run:

```bash
pyshell
```

## Usage examples

### Python at the prompt

You can write normal Python: expressions are evaluated and printed, and statements (assignments, loops, etc.) run in a persistent namespace.

```text
>>> 2 + 3
5
>>> 10 ** 2
100
>>> name = "pyshell"
>>> print("Hello,", name)
Hello, pyshell
>>> items = [1, 2, 3]
>>> [x * 2 for x in items]
[2, 4, 6]
>>> d = {"a": 1, "b": 2}
>>> d["a"] + d["b"]
3
```

Conditionals and loops:

```text
>>> x = 42
>>> "big" if x > 10 else "small"
'big'
>>> for i in range(3):
...     print(i * i)
...
0
1
4
>>> n = 0
>>> while n < 3:
...     print(n)
...     n += 1
...
0
1
2
```

Imports and simple functions:

```text
>>> import os
>>> os.path.basename(pwd())
'pyshell'
>>> from pathlib import Path
>>> list(Path(".").glob("*.py"))
[PosixPath('script.py'), ...]   # paths of .py files in cwd
>>> def greet(who):
...     return f"Hi, {who}"
...
>>> greet("world")
'Hi, world'
```

Environment and shell integration (env vars and `last_exit_code` are in the namespace):

```text
>>> print(PATH[:50] + "..." if len(PATH) > 50 else PATH)
/usr/bin:/bin:...
>>> pwd()
'/home/you'
>>> cd /tmp
>>> run("ls")
>>> last_exit_code
0
>>> run_capture("echo", "hi")
('hi\n', '', 0)
>>> out, err, code = run_capture("false")
>>> code
1
```

**Script API**: The `shell` object exposes the same machinery to Python and scripts. Use it for job control and for running commands with full shell parsing (redirects, `&`, etc.):

```text
>>> shell.run("sleep 5", background=True)
0
>>> shell.jobs()
[{'id': 1, 'cmd': 'sleep 5', 'status': 'running', 'pid': 12345}]
>>> shell.fg()                    # bring job to foreground; blocks until it finishes
>>> shell.run("sleep 10 &")
>>> shell.kill("%1")              # or shell.kill("-9", "%1")
>>> shell.exit_code()
0
>>> shell.prompt("{base} $ ")
```

In the REPL, run `help('shell')` for the full script API (run, capture, jobs, fg, bg, kill, exit_code, prompt, cd, pwd, pushd, popd, dirs).

### Multiline input at the prompt

pyshell reads one **logical line** per command. Each time you press Enter, one physical line is submitted; the REPL keeps asking until the logical line is complete.

| Situation | How to continue |
|-----------|-----------------|
| Pure Python (`for`, `def`, `if`, …) | After a header ending in `:`, pyshell shows `...` for the body; the block ends at a blank line or at your first line typed back at the header's indentation (e.g. your next command). |
| Unclosed quotes or brackets | Automatic `...` until delimiters balance. A command line with a stray quote (`echo don't`) runs as-is — the quote is an argument. |
| Explicit line split | End the line with `\`; the next prompt is `...`. In Python the `\` is Python's own line continuation (`total = 1 + \` then `2`); when joining would not parse, it simply means "more input". On a shell command it is bash's continuation (`cp a \` then `   b`). A `\` at the end of a comment does not continue. |
| Quoted text across lines | A command argument whose quote opens at the start of a word continues until it closes, as in bash (`python3 -c "` … `"`). |
| `else`, `except`, decorators | `else:`/`elif`/`except`/`finally` typed at the header's indentation continue the block; a decorator line waits for its `def`. |
| Shell command `\|` multiline Python | The line is a pipeline, not pure Python — use `\` at the end of **every** line until the full pipeline is typed (including right after `\|`). |

Pure Python (automatic `...` after `:`):

```text
>>> for i in range(3):
...     print(i * i)
...
0
1
4
```

Pipeline with a Python stage (prior stage stdout on `sys.stdin`; `\` on each continued line):

```text
>>> cat README.md | \
... x = 0 \
... for f in sys.stdin: \
...     x = x + len(f.split(' ')) \
... print(x)
2141
```

Split a long expression with `\`:

```text
>>> total = 1 + 2 + 3 + \
...     4 + 5
>>> total
15
```

Recalled history entries that contain embedded newlines (Up arrow) are submitted as one block. Run `help('multiline')` in the shell for a short reference.

### Shell commands

Run external commands by typing them as you would in bash (no commas, no quotes unless needed):

```text
>>> ls -la
>>> git status
>>> alias ll='ls -la'
>>> ll
>>> echo hello > /tmp/out.txt
>>> echo $HOME
/home/you
>>> cd ~
>>> ls *.py
>>> pwd | cat
/home/you/projects/pyshell
>>> python -c "import time; time.sleep(2)" &
[1] 12345
>>> jobs
>>> fg
```

Pipelines can end in Python — use `\` to continue past the pipe, then write normal Python that reads `sys.stdin`:

```text
>>> cat README.md | \
... n = 0 \
... for line in sys.stdin: \
...     n += len(line.split()) \
... print(n)
2141
```

Create `~/.pyshellrc` or `./.pyshellrc` to run commands at startup (e.g. set aliases, variables).

### Custom prompt

Set the REPL prompt with `prompt(...)` in Python or the `prompt` command:

```text
>>> prompt(">>> ")
>>> prompt("{base} $ ")
pyshell $
>>> prompt("[{cwd}] >>> ")
[/home/you/projects] >>>
>>> prompt()
```

Call `prompt()` with no arguments to restore the default. In the shell: `help prompt` or `help('prompt')` for full details.

#### Prompt placeholders

| Placeholder  | Description |
|-------------|-------------|
| `{cwd}`     | Full path of current directory |
| `{base}`    | Last component of current directory (e.g. project name) |
| `{user}`    | Username (`USER` or `USERNAME` env) |
| `{hostname}`| Machine hostname |
| `{time}`    | Current time (HH:MM:SS) |
| `{exit}`    | Last command exit code |
| `{jobs}`    | Number of background jobs |

Examples: `prompt("{user}@{hostname} {base} $ ")`, `prompt("[{time}] >>> ")`.

### Quoting

- **Single quotes** (`'...'`) group words into one argument and make everything inside **literal** — no `$VAR`, `~`, or glob expansion (e.g. `awk '{print $1}'`).
- **Double quotes** (`"..."`) group words and allow `$VAR` / `${VAR}` expansion, but not globs or `~`.
- **Backslash** (`\`) escapes the next character outside single quotes (including newline for line continuation); `\$` and `\~` stay literal, and `hello\ world` is one argument.
- **Expansion**: After splitting the line, `$VAR`, `${VAR}`, and `$?` (the last exit code) are replaced from the environment, and `~` / `~user` expand to home directories — per the quoting rules above. This applies to command arguments and to redirect paths (including here-strings).
- **Comments**: A `#` that starts a word begins a comment; the rest of the line is ignored (as in bash).
- In the shell, run `help quoting` or `help('quoting')` for a short reference.

### Windows vs Unix

- **Line editing**: Interactive input uses **prompt_toolkit** (standard readline-style keys: Ctrl+A/E/K/U/W/D, history search, tab completion). Works consistently on macOS, Linux, and Windows. Prompts containing spaces (e.g. cwd `Local Settings`) display correctly.
- **History**: Command history is saved to `~/.pyshell_history` on exit and loaded at startup (on Windows, `~` is your user profile directory). The last 2000 entries are kept.
- **Commands**: On Windows, `ls`, `dir`, `cat`, and `echo` are built in when not on PATH. On Unix they are run from PATH. `mkdir -p` is built in on all platforms.

Run `help windows` or `help('windows')` in the shell for a short summary.

### Builtins and variables for scripts

In Python at the prompt or in `.pyshellrc` / script files, these are available in the namespace:

| Name | Description |
|------|-------------|
| `run(cmd, *args)` | Run an external command; returns exit code (e.g. `run('ls', '-la')`). |
| `run_capture(cmd, *args)` | Run a command and return `(stdout, stderr, returncode)` (e.g. `out, err, code = run_capture('git', 'status')`). |
| `cd(path)` | Change current directory; no args = home, `'-'` = previous (`OLDPWD`). `path` supports `~`. |
| `pwd()` | Return current working directory as a string. |
| `exit(code=0)` | Exit the shell with the given code. |
| `env()` | Return the environment as a dict (copy of `os.environ`). |
| `history()` | Return the list of previously executed input lines. |
| `alias()`, `alias(name, value)`, `unalias(name)` | List aliases, set one, or remove one. |
| `prompt(s)` | Set the REPL prompt; use `{cwd}` and `{base}` for current dir. `prompt()` = default. |
| `help()`, `help('name')` | Short help for builtins. |
| `last_exit_code` | Exit code of the last run command (0 on success, etc.). |
| `PATH`, `HOME`, … | All environment variables are in the namespace (e.g. `print(PATH)`). |
| `shell` | Helper object: `run()`, `capture()`, `jobs()`, `fg()`, `bg()`, `kill()`, `exit_code()`, `prompt()`, `cd()`, `pwd()`, `pushd()`, `popd()`, `dirs()` (see below). Run `help('shell')` for the full script API. |

### Accessing shell functions from Python

You can call shell-related behavior from Python code in two ways: **direct builtins** (same namespace as the REPL) and the **`shell`** helper object. Both work at the prompt and in script files.

#### Direct builtins (function calls)

Use `run`, `run_capture`, `cd`, `pwd`, etc. as normal Python functions. Arguments are passed as separate strings; no shell parsing (so no pipelines or redirects from these calls).

```text
>>> cd("~/projects")
>>> pwd()
'/home/you/projects'
>>> run("ls", "-la")           # exit code goes to last_exit_code
>>> last_exit_code
0
>>> out, err, code = run_capture("git", "status")
>>> code
0
>>> print(out.strip()[:80])
On branch main...
>>> run_capture("echo", "hello")
('hello\n', '', 0)
```

Change directory and run a command from Python:

```text
>>> cd("/tmp")
>>> run("pwd")                 # runs in same shell; output goes to terminal
>>> pwd()
'/tmp'
```

Exit code and environment:

```text
>>> run("false")
>>> last_exit_code
1
>>> "HOME" in env()
True
>>> env()["USER"]
'you'
```

#### The `shell` object (full command lines)

The name **`shell`** in the namespace is a helper that lets you run **entire command lines** as strings (so pipelines, redirects, and shell syntax are interpreted). Useful when you want to pass a single string or build commands dynamically.

| Method | Description |
|--------|-------------|
| `shell.run(cmd, background=False)` | Run one command line. Returns exit code. Use `background=True` to run in background (adds to job list). |
| `shell.capture(cmd)` | Run command line and capture stdout. Returns `(output_string, exit_code)`. |
| `shell.jobs()` | List of jobs: each dict has `id`, `cmd`, `status` ('running'\|'stopped'\|'done'), `pid`. |
| `shell.fg(spec=None)` | Bring job to foreground; blocks until it finishes. `spec` is `None` (most recent) or `'%1'`, etc. |
| `shell.bg(spec=None)` | Resume a stopped job in the background. |
| `shell.kill(*args)` | Send signal to process or job. E.g. `shell.kill('%1')`, `shell.kill('-9', '%1')`. |
| `shell.exit_code()` | Exit code of the last command or pipeline. |
| `shell.prompt(template=None)` | Get current prompt, or set it (e.g. `shell.prompt('{base} $ ')`). |
| `shell.cd(path)` | Change directory; no args = home, `'-'` = previous (`OLDPWD`). |
| `shell.pwd()` | Current working directory. |
| `shell.pushd(path)` | Push cwd onto stack, cd to path; no path = swap with top. |
| `shell.popd()` | Pop directory from stack and cd to it. |
| `shell.dirs()` | Directory stack as a single string (cwd first). |

Examples:

```text
>>> shell.run("ls -la")        # full line; returns exit code
0
>>> out, code = shell.capture("git rev-parse --short HEAD")
>>> out.strip()
'a1b2c3d'
>>> shell.run("echo hello > /tmp/out.txt")
0
>>> shell.capture("cat /tmp/out.txt")
('hello\n', 0)
>>> shell.run("pwd | cat")     # pipeline
0
>>> shell.cd("/tmp")
>>> shell.pwd()
'/tmp'
>>> shell.pushd("/var")
>>> shell.dirs()
'/var /tmp'
>>> shell.popd()
>>> shell.pwd()
'/tmp'
```

#### When to use which

- **`run(cmd, arg1, ...)` / `run_capture(cmd, arg1, ...)`** — You have the command and args as separate values; no need for shell parsing. No pipelines or redirects in the call.
- **`shell.run(cmd)` / `shell.capture(cmd)`** — You have a single command string (e.g. from user input or a config); pipelines and redirects work. Same shell environment (cwd, vars) as the rest of your Python.

Example script that uses both styles:

```text
# in script.psh or at the prompt
cd("~/projects")
out, err, code = run_capture("git", "status")
if code != 0:
    print("git failed:", err)
    exit(1)
print(out)
# run a full line (e.g. with pipe) from a variable
cmd = "git log -1 --oneline"
summary, code = shell.capture(cmd)
print("Last commit:", summary.strip())
```

## Requirements

- Python 3.10+

## License

MIT
