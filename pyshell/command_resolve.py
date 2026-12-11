"""Resolve shell command names to executables, including ``.py`` scripts on PATH."""

from __future__ import annotations

import os
import shutil
import sys


def path_lookup_names(name: str) -> list[str]:
    """Return command names to try on PATH, in order.

    ``program`` tries ``program`` then ``program.py``. ``program.`` tries
    ``program.py`` only (trailing dot with no extension).

    Args:
        name: Command token from argv[0] (no path separators).

    Returns:
        Ordered lookup names for ``shutil.which`` / PATH scan.
    """
    if name.endswith(".") and not name.endswith(".."):
        base = name[:-1]
        if base:
            return [base + ".py"]
        return [name]
    names = [name]
    if not os.path.splitext(name)[1]:
        names.append(name + ".py")
    return names


def _path_file_candidates(name: str) -> list[str]:
    """Return filesystem paths to try for a path-qualified command.

    bash tries the literal path only: ``./prog`` does NOT fall back to
    ``./prog.py`` (that pair is a PATH-search convenience for unqualified
    names). The trailing-dot form (``prog.``) is pyshell's own shorthand
    for ``prog.py`` and keeps its synthesized candidate.
    """
    if name.endswith(".") and not name.endswith(".."):
        base = name[:-1]
        if base:
            return [base + ".py", base]
        return [name]
    candidates = [name]
    if os.name == "nt":
        candidates.append(name + ".exe")
    return candidates


def _find_py_on_path(py_name: str, path_env: str) -> str | None:
    """Find ``name.py`` on PATH even when the file is not executable."""
    if not py_name.endswith(".py"):
        py_name = py_name + ".py"
    for d in path_env.split(os.pathsep):
        if not d:
            continue
        candidate = os.path.join(d, py_name)
        if os.path.isfile(candidate):
            return candidate
    return None


def _argv_for_script(path: str) -> list[str]:
    """Build argv prefix to run a script (direct exec or via Python)."""
    if os.access(path, os.X_OK):
        return [path]
    return [sys.executable, path]


def _resolve_on_path(name: str, path_env: str) -> list[str] | None:
    for lookup in path_lookup_names(name):
        resolved = shutil.which(lookup, path=path_env)
        if resolved is not None:
            return [resolved]
    for lookup in path_lookup_names(name):
        if not lookup.endswith(".py"):
            continue
        found = _find_py_on_path(lookup, path_env)
        if found is not None:
            return _argv_for_script(found)
    # bash: a file found on PATH that is not executable yields "permission
    # denied" (126), not "command not found" (127). which() skipped it for
    # lacking +x; return it anyway so the exec raises PermissionError.
    for d in path_env.split(os.pathsep):
        if not d:
            continue
        candidate = os.path.join(d, name)
        if os.path.isfile(candidate):
            return [candidate]
    return None


def _resolve_path_qualified(name: str) -> list[str] | None:
    for path in _path_file_candidates(name):
        if os.path.isfile(path):
            # Only a synthesized trailing-dot candidate (`prog.` → `prog.py`)
            # may run via the interpreter when not executable. An explicit
            # `./prog.py` is exec'd directly, so a non-executable file fails
            # with permission denied (126) like bash instead of silently
            # running through Python.
            if path.endswith(".py") and path != name:
                return _argv_for_script(path)
            return [path]
    return None


def resolve_command_argv(
    argv: list[str],
    *,
    path_env: str | None = None,
) -> list[str] | None:
    """Resolve argv[0] to an executable; return full argv or None.

    Unqualified names use PATH (``program`` then ``program.py``). A trailing
    dot (``program.``) resolves to ``program.py``. Non-executable ``.py``
    scripts on PATH run via ``sys.executable``; other non-executable files
    on PATH resolve to themselves so the exec reports permission denied
    (126), like bash. Path-qualified names (``./prog``) try the literal
    path only — they never fall back to ``./prog.py``, and an explicit
    ``./prog.py`` execs directly (non-executable → permission denied).

    Args:
        argv: Command vector ``[name, arg1, ...]``.
        path_env: PATH override (default: ``os.environ["PATH"]``).

    Returns:
        Resolved argv, or None if the command was not found.
    """
    if not argv:
        return argv
    name = argv[0]
    path_env = path_env if path_env is not None else os.environ.get("PATH", "")

    if os.path.isabs(name) or os.path.sep in name or (
        os.path.altsep and os.path.altsep in name
    ):
        prefix = _resolve_path_qualified(name)
    else:
        prefix = _resolve_on_path(name, path_env)

    if prefix is None:
        return None
    return prefix + argv[1:]


# Successful lookups only, keyed by (name, PATH): repeated dispatch is cheap,
# and misses are never cached so a command that appears later still resolves.
_lookup_cache: dict[tuple[str, str], str] = {}


def lookup_command(name: str, *, path_env: str | None = None) -> str | None:
    """Return the path shown by ``which`` / ``type`` for ``name``.

    Successful PATH lookups are cached (keyed by name and PATH) and
    re-validated on every hit: a cached file that has disappeared is
    dropped and looked up again, so ``type``/``which`` never report a
    deleted command. Misses are not cached, so a command that appears later
    in the session still resolves. Path-qualified names (``./prog``) are
    never cached — they are relative to the current directory.

    Args:
        name: Command name.
        path_env: PATH override (default: ``os.environ["PATH"]``).

    Returns:
        Resolved script path, or None if not found.
    """
    path_env = path_env if path_env is not None else os.environ.get("PATH", "")
    qualified = os.path.isabs(name) or os.path.sep in name or bool(
        os.path.altsep and os.path.altsep in name
    )
    key = (name, path_env)
    if not qualified:
        cached = _lookup_cache.get(key)
        if cached is not None:
            if os.path.isfile(cached):
                return cached
            del _lookup_cache[key]  # stale: the file is gone
    resolved = resolve_command_argv([name], path_env=path_env)
    if resolved is None:
        return None
    if len(resolved) >= 2 and resolved[0] == sys.executable:
        result = resolved[1]
    else:
        result = resolved[0]
    if not qualified:
        _lookup_cache[key] = result
    return result
