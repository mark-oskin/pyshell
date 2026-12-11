"""Parse user input: distinguish Python-like code from shell commands.

All functions in this module operate on raw input lines; they do not execute
anything. Tokenization lives in pyshell.tokenizer; this module classifies
lines (parse_line), extracts redirects (parse_redirects), and splits
conditionals and pipelines. Use parse_line to classify, parse_redirects to
get argv/redirects, and split_conditional / _split_pipeline for conditionals
and pipelines.
"""

import ast
import keyword
import os

from pyshell.tokenizer import (
    AND_AND,
    BACKGROUND,
    BARE_DUP_RE,
    FD_DUP_RE,
    FD_REDIRECT_RE,
    PIPE,
    PIPE_OR,
    REDIRECT_OPS,
    Word,
    has_top_level_shell_op,  # re-exported for convenience
    is_comment_at,
    is_operator,
    is_plain_word,
    subst_span_end,
    tokenize,
)

# Bare Python operators that, appearing between identifiers, mark a line as
# an expression (a + b, x * y) rather than a shell command (ls -la, git log -1).
_PY_OPERATOR_PARTS = frozenset({
    "+", "-", "*", "/", "//", "%", "**", "@", "&", "|", "^", "~",
    ">>", "<<", ">", "<", ">=", "<=", "==", "!=", "=", ":=",
    "and", "or", "not", "in", "is",
})


def is_complete_python(source: str) -> bool:
    """Return True if ``source`` is syntactically complete Python (module mode)."""
    try:
        ast.parse(source)
        return True
    except SyntaxError:
        return False


def python_block_continuation_needed(source: str) -> bool:
    """Return True when ``source`` is a Python compound header still missing its body."""
    s = source.rstrip()
    if not s or is_complete_python(s):
        return False
    try:
        ast.parse(s)
        return False
    except SyntaxError as e:
        msg = getattr(e, "msg", "") or str(e)
        if "expected an indented block" in msg:
            return True
        if "unexpected EOF" in msg and s.endswith(":"):
            return True
    return False


def parse_line(line: str) -> tuple[str, str | list | list[list[str]]]:
    """Classify a line as Python-like code, a command, or a pipeline.

    Args:
        line: Raw input line (may be stripped by caller).

    Returns:
        ("python", source) if the line is valid Python.
        ("command", argv) for a single command; argv words are
        :class:`~pyshell.tokenizer.Word` (str-compatible).
        ("pipeline", [[argv1, ...], [argv2, ...], ...]) for cmd1 | cmd2.
    """
    line_stripped = line.strip()
    if not line_stripped:
        return ("python", "")

    words = tokenize(line)

    # Unquoted | means pipeline (e.g. "ls|wc"); prefer over Python so we don't
    # run "ls|wc" as Python (which would treat | as bitwise or). Lines with a
    # top-level &&/|| are conditional lists, not pipelines — bash binds |
    # tighter than the connectors; the shell routes those through
    # split_conditional, where each connector segment may itself be a pipeline.
    if any(is_operator(w, PIPE) for w in words) and not has_conditional(line):
        segments = _split_pipeline(line)
        if len(segments) >= 2:
            return ("pipeline", [tokenize(seg) for seg in segments])

    # Path-qualified commands (dir/script, ./tool, /bin/foo) must not parse as
    # Python (e.g. ollama-test/agent --help → ollama - test / agent - -help).
    if _looks_like_path_command(line):
        return ("command", words)

    # Single identifier (e.g. ls, pwd) → command (or pipeline).
    if _is_single_identifier(line_stripped):
        return ("command", words)

    # Multiple tokens starting with an identifier (e.g. ls -la) → command,
    # but not if it looks like Python (assignment, call, or compound statement)
    # and not if bare Python operators appear between words (a + b, x * y).
    if "=" not in line_stripped and "(" not in line_stripped:
        parts = line_stripped.split()
        if len(parts) >= 2 and parts[0].isidentifier():
            if _is_python(line_stripped) and not _is_shell_command_expression(line_stripped):
                return ("python", line)
            return ("command", words)

    if _is_python(line_stripped):
        return ("python", line)
    return ("command", words)


def _looks_like_path_command(line: str) -> bool:
    """Return True when argv[0] is a filesystem path to a program.

    A separator-containing word only counts as a path when it clearly names
    one — ``~/...``, ``/abs/...``, ``./...``, ``../...``, or an existing
    directory as the first component — so arithmetic like ``1/0`` stays
    Python instead of becoming "command not found".
    """
    argv = tokenize(line)
    if not argv:
        return False
    name = argv[0]
    if name.startswith("~") or os.path.isabs(name):
        return True
    if os.path.sep in name or (os.path.altsep and os.path.altsep in name):
        if name.startswith("./") or name.startswith("../"):
            return True
        head = name.split(os.path.sep)[0]
        if os.path.altsep:
            head = head.split(os.path.altsep)[0]
        return os.path.isdir(head)
    return False


def _is_single_identifier(line: str) -> bool:
    """Return True if the line is exactly one identifier (e.g. ls, pwd).

    Such lines are run as commands rather than Python.

    Args:
        line: Input line (typically stripped).

    Returns:
        True if a single token that is a valid Python identifier.
    """
    s = line.strip()
    if not s:
        return False
    parts = s.split()
    if len(parts) != 1:
        return False
    return parts[0].isidentifier()


def _is_shell_command_expression(line: str) -> bool:
    """True when ast parses the line as a simple expression like ``ls -la`` (shell flags).

    Lines with bare Python operators between words (``a + b``, ``x * y``) are
    expressions, not shell commands, and return False.
    """
    s = line.strip()
    parts = s.split()
    if len(parts) < 2:
        return False
    if keyword.iskeyword(parts[0]):
        return False
    if s.endswith(":"):
        return False
    if any(p in _PY_OPERATOR_PARTS for p in parts[1:]):
        return False
    try:
        tree = ast.parse(s)
    except SyntaxError:
        return False
    return len(tree.body) == 1 and isinstance(tree.body[0], ast.Expr)


def _is_python(line: str) -> bool:
    """Return True if the line is valid Python (expression, statement, or block header)."""
    if is_complete_python(line):
        return True
    if python_block_continuation_needed(line):
        return True
    # Also try as expression only (e.g. "2 + 3")
    try:
        ast.parse(line, mode="eval")
        return True
    except SyntaxError:
        pass
    return False


def has_unquoted_redirect_or_background(line: str) -> bool:
    """Return True if the line has redirect tokens or trailing & outside quotes.

    Used to decide whether to run the line as shell (with redirects) or as
    Python. Respects quotes, backslash escapes, and # comments via the
    tokenizer; malformed input (an operator with no target) is recognized
    without raising.

    Args:
        line: Full input line.

    Returns:
        True if an unquoted >, >>, <, <<<, fd form (2>, 2>>, 2>&1, >&N),
        or trailing & is present.
    """
    words = tokenize(line)
    for idx, w in enumerate(words):
        if not is_plain_word(w):
            continue  # quoted or escaped: a literal argument, never an operator
        t = str(w)
        if (
            t in REDIRECT_OPS
            or t in ("&>", "&>>")
            or BARE_DUP_RE.match(t)
            or FD_REDIRECT_RE.match(t)
            or FD_DUP_RE.match(t)
        ):
            return True
        if t == BACKGROUND and idx == len(words) - 1:
            return True
    return False


def _split_pipeline(line: str) -> list[str]:
    """Split line by unquoted, unescaped | into pipeline segment strings.

    Backslash escapes are preserved in the segment text (``\\|`` stays a
    literal argument, not a split point); inside single quotes every
    character is literal, inside double quotes escape pairs are kept so the
    segment re-tokenizes identically.

    Args:
        line: Full pipeline line (e.g. "cmd1 | cmd2").

    Returns:
        List of segment strings, one per stage; quotes and backslash respected.
    """
    segments: list[str] = []
    current: list[str] = []
    quote: str | None = None
    depth = 0  # unquoted ( ) nesting: operators inside a group never split
    i = 0
    n = len(line)
    while i < n:
        c = line[i]
        if quote:
            if c == "\\" and quote == '"' and i + 1 < n:
                current.append(line[i : i + 2])
                i += 2
                continue
            if quote == '"' and c in "$`":
                end = subst_span_end(line, i)
                if end != -1:
                    current.append(line[i:end])
                    i = end
                    continue
            if c == quote:
                current.append(c)
                quote = None
                i += 1
                continue
            current.append(c)
            i += 1
            continue
        if c in ("'", '"'):
            quote = c
            current.append(c)
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            current.append(line[i : i + 2])
            i += 2
            continue
        if c in "$`":
            end = subst_span_end(line, i)
            if end != -1:
                current.append(line[i:end])
                i = end
                continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth = max(0, depth - 1)
        if is_comment_at(line, i):
            break  # comment: the rest of the line cannot split
        if c == "|" and depth == 0:
            if i + 1 < n and line[i + 1] == "|":
                # "||" is a conditional connector, not a pipeline split
                # point (bash binds | tighter than ||): keep it in the
                # segment text so no empty stage is produced.
                current.append(PIPE_OR)
                i += 2
                continue
            segments.append("".join(current).strip())
            current = []
            i += 1
            continue
        current.append(c)
        i += 1
    if current:
        segments.append("".join(current).strip())
    return segments


def has_conditional(line: str) -> bool:
    """Return True if the line contains unquoted, unescaped && or ||.

    Args:
        line: Input line.

    Returns:
        True if at least one && or || is outside quotes, not backslash-escaped,
        and not inside a # comment.
    """
    quote: str | None = None
    depth = 0  # unquoted ( ) nesting: connectors inside a group don't count
    i = 0
    n = len(line)
    while i < n:
        c = line[i]
        if quote:
            if c == "\\" and quote == '"' and i + 1 < n:
                i += 2
                continue
            if quote == '"' and c in "$`":
                end = subst_span_end(line, i)
                if end != -1:
                    i = end
                    continue
            if c == quote:
                quote = None
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            i += 2
            continue
        if c in "$`":
            end = subst_span_end(line, i)
            if end != -1:
                i = end
                continue
        if c in ("'", '"'):
            quote = c
            i += 1
            continue
        if is_comment_at(line, i):
            break  # comment: the rest of the line cannot split
        if c == "(":
            depth += 1
        elif c == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and i + 1 < n and line[i : i + 2] in (AND_AND, PIPE_OR):
            return True
        i += 1
    return False


def split_sequential(line: str) -> list[str]:
    """Split line by unquoted top-level ';' into raw segments.

    Segments keep their quotes and backslash escapes; empty segments are
    dropped. Used for ``cmd1; cmd2`` command lists — the outermost grammar
    construct, split before conditionals and pipelines.

    Args:
        line: Input line (e.g. "echo a; echo b").

    Returns:
        List of raw segment strings.
    """
    segments: list[str] = []
    current: list[str] = []
    quote: str | None = None
    depth = 0  # unquoted ( ) nesting: operators inside a group never split
    i = 0
    n = len(line)
    while i < n:
        c = line[i]
        if quote:
            if c == "\\" and quote == '"' and i + 1 < n:
                current.append(line[i : i + 2])
                i += 2
                continue
            if quote == '"' and c in "$`":
                end = subst_span_end(line, i)
                if end != -1:
                    current.append(line[i:end])
                    i = end
                    continue
            if c == quote:
                quote = None
            current.append(c)
            i += 1
            continue
        if c in ("'", '"'):
            quote = c
            current.append(c)
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            current.append(line[i : i + 2])
            i += 2
            continue
        if c in "$`":
            end = subst_span_end(line, i)
            if end != -1:
                current.append(line[i:end])
                i = end
                continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth = max(0, depth - 1)
        if is_comment_at(line, i):
            break  # comment: the rest of the line cannot split
        if c == ";" and depth == 0:
            segments.append("".join(current).strip())
            current = []
            i += 1
            continue
        current.append(c)
        i += 1
    segments.append("".join(current).strip())
    return [s for s in segments if s]


def split_command_list(line: str) -> list[tuple[str, str | None]]:
    """Split line by top-level ';' and single '&' into (segment, terminator).

    Like split_sequential, but a bare unquoted '&' (not '&&') also ends a
    segment — with terminator "&" — so ``cmd1 & cmd2`` runs cmd1 in the
    background. '&&'/'||' are conditional connectors, not list separators,
    and stay inside their segments. Quotes, escapes, and comments are honored
    exactly as in split_sequential.

    Args:
        line: Input line (e.g. "echo a & echo b; pwd").

    Returns:
        List of (segment, terminator); terminator is ";", "&", or None for
        the last segment. Empty segments are dropped.
    """
    result: list[tuple[str, str | None]] = []
    current: list[str] = []
    quote: str | None = None
    depth = 0  # unquoted ( ) nesting: operators inside a group never split
    i = 0
    n = len(line)
    while i < n:
        c = line[i]
        if quote:
            if c == "\\" and quote == '"' and i + 1 < n:
                current.append(line[i : i + 2])
                i += 2
                continue
            if quote == '"' and c in "$`":
                end = subst_span_end(line, i)
                if end != -1:
                    current.append(line[i:end])
                    i = end
                    continue
            if c == quote:
                quote = None
            current.append(c)
            i += 1
            continue
        if c in ("'", '"'):
            quote = c
            current.append(c)
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            current.append(line[i : i + 2])
            i += 2
            continue
        if c in "$`":
            end = subst_span_end(line, i)
            if end != -1:
                current.append(line[i:end])
                i = end
                continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth = max(0, depth - 1)
        if is_comment_at(line, i):
            break  # comment: the rest of the line cannot split
        if c == ";" and depth == 0:
            result.append(("".join(current).strip(), ";"))
            current = []
            i += 1
            continue
        if i + 1 < n and line[i : i + 2] == AND_AND:
            # "&&" is a conditional connector: keep both characters in the
            # segment (the second & must not look like a bare terminator).
            current.append(AND_AND)
            i += 2
            continue
        if c == "&" and depth == 0:
            if i + 1 < n and line[i + 1] == ">":
                # `&>file` is a redirect (stdout+stderr), not a terminator.
                current.append(c)
                i += 1
                continue
            # A "&" written right after a bare ">" is part of an
            # fd-duplicate redirect (2>&1, >&2) — tokenize keeps it as one
            # operator word, so it must not end a segment here. (An escaped
            # "\>" lands in current as a two-char escape pair, so it never
            # matches this test.)
            if current and current[-1] == ">":
                current.append(c)
                i += 1
                continue
            result.append(("".join(current).strip(), "&"))
            current = []
            i += 1
            continue
        current.append(c)
        i += 1
    result.append(("".join(current).strip(), None))
    return [(s, t) for s, t in result if s]


def split_conditional(line: str) -> list[tuple[str, str | None]]:
    """Split line by unquoted, unescaped && and || into segments and connectors.

    Backslash escapes are preserved in the segment text so ``\\|``-style
    literals survive re-tokenization; inside double quotes, escape pairs are
    kept (an escaped ``\\"`` does not end the quoted region).

    Args:
        line: Input line (e.g. "cmd1 && cmd2 || cmd3").

    Returns:
        List of (segment, connector). connector is "&&", "||", or None for the
        last. Segments are raw text (quotes preserved).
    """
    result: list[tuple[str, str | None]] = []
    current: list[str] = []
    quote: str | None = None
    depth = 0  # unquoted ( ) nesting: operators inside a group never split
    i = 0
    n = len(line)
    while i < n:
        c = line[i]
        if quote:
            if c == "\\" and quote == '"' and i + 1 < n:
                current.append(line[i : i + 2])
                i += 2
                continue
            if quote == '"' and c in "$`":
                end = subst_span_end(line, i)
                if end != -1:
                    current.append(line[i:end])
                    i = end
                    continue
            if c == quote:
                quote = None
            current.append(c)
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            current.append(line[i : i + 2])
            i += 2
            continue
        if c in "$`":
            end = subst_span_end(line, i)
            if end != -1:
                current.append(line[i:end])
                i = end
                continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth = max(0, depth - 1)
        if c in ("'", '"'):
            quote = c
            current.append(c)
            i += 1
            continue
        if is_comment_at(line, i):
            break  # comment: the rest of the line cannot split
        if depth == 0 and i + 1 < n and line[i : i + 2] == AND_AND:
            result.append(("".join(current).strip(), AND_AND))
            current = []
            i += 2
            continue
        if depth == 0 and i + 1 < n and line[i : i + 2] == PIPE_OR:
            result.append(("".join(current).strip(), PIPE_OR))
            current = []
            i += 2
            continue
        current.append(c)
        i += 1
    if current:
        result.append(("".join(current).strip(), None))
    return result


def parse_redirects(line: str) -> tuple[list[Word], list[tuple[str, Word | None]], bool]:
    """Split line into argv words, redirects, and background flag.

    Operators are split regardless of spacing (">file", "2>err", "cmd&").
    Malformed input (a redirect operator with no target, or "<<" heredoc,
    which is not supported) leaves the tokens in argv instead of raising.

    Args:
        line: Full input line.

    Returns:
        (argv, redirects, background). argv words are
        :class:`~pyshell.tokenizer.Word` carrying quote context for later
        expansion; redirects is a list of (op, target) with op in ">", ">>",
        "<", "<<<", "2>", "2>>", "2>&1", a bare ">&N" duplicate ("> &2" is
        honored; other N are warned and ignored by the executor), "1>&2",
        or other fd forms; target is None for the duplicate forms.
    """
    words = tokenize(line)
    argv: list[Word] = []
    redirects: list[tuple[str, Word | None]] = []
    background = False
    i = 0
    n = len(words)
    while i < n:
        w = words[i]
        t = str(w)
        if is_plain_word(w):
            if t == BACKGROUND and i == n - 1:
                background = True
                i += 1
                continue
            if t in ("&>", "&>>", ">&") and i + 1 < n:
                # bash: `&> f` (and the older `>& f`) send stdout and stderr
                # to f — expressed with the existing ops so every executor
                # path handles it: stdout to f, then stderr to stdout.
                redirects.append((">>" if t == "&>>" else ">", words[i + 1]))
                redirects.append(("2>&1", None))
                i += 2
                continue
            if t == "2>&1" or BARE_DUP_RE.match(t):
                redirects.append((t, None))
                i += 1
                continue
            if t in REDIRECT_OPS or FD_REDIRECT_RE.match(t):
                if i + 1 < n:
                    redirects.append((t, words[i + 1]))
                    i += 2
                    continue
                # Operator with no target: leave in argv (no crash).
            elif FD_DUP_RE.match(t):
                redirects.append((t, None))
                i += 1
                continue
        argv.append(w)
        i += 1
    return (argv, redirects, background)