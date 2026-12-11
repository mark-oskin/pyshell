"""Tests for command name resolution (.py scripts on PATH)."""

import os
import stat
import sys
import tempfile
import unittest
import unittest.mock

from pyshell.command_resolve import (
    lookup_command,
    path_lookup_names,
    resolve_command_argv,
)


class TestPathLookupNames(unittest.TestCase):
    def test_plain_name_adds_py(self):
        self.assertEqual(path_lookup_names("program"), ["program", "program.py"])

    def test_trailing_dot(self):
        self.assertEqual(path_lookup_names("program."), ["program.py"])

    def test_existing_extension_unchanged(self):
        self.assertEqual(path_lookup_names("foo.py"), ["foo.py"])
        self.assertEqual(path_lookup_names("foo.sh"), ["foo.sh"])


class TestResolveCommandArgv(unittest.TestCase):
    def _with_path(self, *dirs: str) -> str:
        return os.pathsep.join(dirs)

    def test_falls_back_to_py_on_path(self):
        with tempfile.TemporaryDirectory() as bindir:
            script = os.path.join(bindir, "program.py")
            with open(script, "w", encoding="utf-8") as f:
                f.write("print('ok')\n")
            path_env = self._with_path(bindir)
            resolved = resolve_command_argv(["program"], path_env=path_env)
            self.assertEqual(resolved, [sys.executable, script])

    def test_prefers_executable_over_py(self):
        with tempfile.TemporaryDirectory() as bindir:
            exe = os.path.join(bindir, "program")
            script = os.path.join(bindir, "program.py")
            open(exe, "w").close()
            open(script, "w").close()
            os.chmod(exe, stat.S_IRWXU)
            path_env = self._with_path(bindir)
            resolved = resolve_command_argv(["program"], path_env=path_env)
            self.assertEqual(resolved, [exe])

    def test_trailing_dot_resolves_py(self):
        with tempfile.TemporaryDirectory() as bindir:
            script = os.path.join(bindir, "program.py")
            with open(script, "w", encoding="utf-8") as f:
                f.write("print('ok')\n")
            path_env = self._with_path(bindir)
            resolved = resolve_command_argv(["program."], path_env=path_env)
            self.assertEqual(resolved, [sys.executable, script])

    def test_path_qualified_dot(self):
        with tempfile.TemporaryDirectory() as d:
            script = os.path.join(d, "agent.py")
            with open(script, "w", encoding="utf-8") as f:
                f.write("print('ok')\n")
            rel = os.path.join(".", "agent.")
            cwd = os.getcwd()
            try:
                os.chdir(d)
                resolved = resolve_command_argv([rel])
                self.assertEqual(resolved[0], sys.executable)
                self.assertTrue(os.path.samefile(resolved[1], script))
            finally:
                os.chdir(cwd)

    def test_not_found(self):
        with tempfile.TemporaryDirectory() as bindir:
            resolved = resolve_command_argv(
                ["missing"],
                path_env=self._with_path(bindir),
            )
            self.assertIsNone(resolved)

    def test_lookup_command_returns_script_path(self):
        with tempfile.TemporaryDirectory() as bindir:
            script = os.path.join(bindir, "program.py")
            open(script, "w").close()
            path_env = self._with_path(bindir)
            self.assertEqual(lookup_command("program", path_env=path_env), script)

    def test_lookup_cache_hits_only(self):
        """Successful lookups are cached; misses are not (late arrivals resolve)."""
        from pyshell import command_resolve

        path_env = os.environ.get("PATH", "")
        path = command_resolve.lookup_command("sh")
        self.assertIsNotNone(path, "expected sh on PATH")
        self.assertEqual(command_resolve.lookup_command("sh"), path)
        self.assertIn(("sh", path_env), command_resolve._lookup_cache)
        missing = "definitely_not_a_command_xyz"
        self.assertIsNone(command_resolve.lookup_command(missing))
        self.assertNotIn((missing, path_env), command_resolve._lookup_cache)


class TestPathQualifiedFixes(unittest.TestCase):
    """bash parity for path-qualified names and non-executable PATH files."""

    def test_no_py_fallback_for_extensionless_path(self):
        """bash: ./prog with only ./prog.py present is command not found —
        the .py suffix is a PATH-search convenience for unqualified names."""
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "prog.py"), "w", encoding="utf-8") as f:
                f.write("print('ok')\n")
            rel = os.path.join(".", "prog")
            cwd = os.getcwd()
            try:
                os.chdir(d)
                self.assertIsNone(resolve_command_argv([rel]))
            finally:
                os.chdir(cwd)

    def test_explicit_py_execs_directly(self):
        """An explicit ./prog.py execs as given: a non-executable file then
        fails with permission denied (126) like bash instead of being
        silently re-run through the interpreter."""
        with tempfile.TemporaryDirectory() as d:
            script = os.path.join(d, "prog.py")
            with open(script, "w", encoding="utf-8") as f:
                f.write("#!/usr/bin/env python3\nprint('ok')\n")
            os.chmod(script, stat.S_IRWXU)
            rel = os.path.join(".", "prog.py")
            cwd = os.getcwd()
            try:
                os.chdir(d)
                self.assertEqual(resolve_command_argv([rel]), [rel])
                os.chmod(script, stat.S_IRUSR | stat.S_IWUSR)  # drop +x
                self.assertEqual(resolve_command_argv([rel]), [rel])
            finally:
                os.chdir(cwd)

    def test_nonexec_on_path_resolves_to_self(self):
        """bash: a non-executable file on PATH is permission denied (126),
        not command not found (127) — resolve to it so exec reports EACCES."""
        with tempfile.TemporaryDirectory() as bindir:
            prog = os.path.join(bindir, "prog")
            with open(prog, "w", encoding="utf-8") as f:
                f.write("")
            os.chmod(prog, stat.S_IRUSR)  # readable, not executable
            resolved = resolve_command_argv(["prog"], path_env=bindir)
            self.assertEqual(resolved, [prog])

    def test_missing_still_none(self):
        with tempfile.TemporaryDirectory() as bindir:
            self.assertIsNone(
                resolve_command_argv(["definitely_missing_xyz"], path_env=bindir)
            )
