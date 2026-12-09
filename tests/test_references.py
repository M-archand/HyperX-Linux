"""Paths named in the docs, docstrings and comments exist: moving or renaming a file can't leave a
reference to it behind. Checks repository paths (hyperx_linux/…, docs/…, tests/… and the other top
folders, with an optional :line) and relative Markdown links; URLs are left alone."""
import glob
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOURCES = ("README.md", "CONTRIBUTING.md", "SUPPORTED.md", "install.sh", "pyproject.toml",
           "docs", "hyperx_linux", "tests", "tools", "packaging", "data", "udev", ".github")
SUFFIXES = (".py", ".md", ".sh", ".yml", ".toml", ".in", ".rules", ".xml")
FOLDERS = ("hyperx_linux", "docs", "tests", "tools", "packaging", "data", "udev", ".github")
# a path that starts at one of those folders: not inside a URL or a longer path (nothing before it)
PATH = re.compile(rf"(?<![\w./-])((?:{'|'.join(re.escape(f) for f in FOLDERS)})/[\w.*/-]*[\w*/])")
LINK = re.compile(r"\]\(([^)\s#]+)(?:#[^)]*)?\)")  # [text](target), without the #anchor
# named next to a link to the project that has them, not files of this repository
OTHER_PROJECTS = {"docs/protocol/universal.md"}  # ngenuity-linux-cli's protocol notes
PACKAGE_RELATIVE = {"pyproject.toml"}  # its package-data paths start in hyperx_linux/, the others at the root


def source_files():
    for name in SOURCES:
        path = os.path.join(ROOT, name)
        if os.path.isfile(path):
            yield path
        for folder, dirs, files in os.walk(path):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            yield from (os.path.join(folder, f) for f in sorted(files)
                        if f.endswith(SUFFIXES) and os.path.join(folder, f) != os.path.abspath(__file__))


def exists(path: str) -> bool:
    """A file or folder, a glob that matches one, or a module's attribute (tests/fakes.FakeNode)."""
    full = os.path.join(ROOT, path.rstrip("/"))
    if "*" in path:
        return bool(glob.glob(full, recursive=True))
    return os.path.exists(full) or os.path.exists(full.rsplit(".", 1)[0] + ".py")


class References(unittest.TestCase):
    def test_every_named_path_exists(self):
        missing, checked = [], 0
        for file in source_files():
            where = os.path.relpath(file, ROOT)
            with open(file, encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
            for number, line in enumerate(lines, 1):
                for m in PATH.finditer(line):
                    path = m.group(1)
                    checked += 1
                    if where in PACKAGE_RELATIVE and exists(f"hyperx_linux/{path}"):
                        continue
                    if path not in OTHER_PROJECTS and not exists(path):
                        missing.append(f"{where}:{number}: {path}")
                for m in LINK.finditer(line) if file.endswith(".md") else ():
                    target = m.group(1)
                    if "://" in target or target.startswith("mailto:"):
                        continue
                    checked += 1
                    relative = os.path.relpath(os.path.join(os.path.dirname(file), target), ROOT)
                    if not exists(relative):
                        missing.append(f"{where}:{number}: link to {target}")
        self.assertGreater(checked, 50)  # the patterns still find the references
        self.assertEqual(missing, [], "named but not in the repository: fix the path, or add the file")

    def test_it_finds_a_stale_one(self):  # this file's own examples aren't checked
        line = "see `hyperx_linux/drivers/gone.py:12` and https://example.org/docs/elsewhere.md"
        self.assertEqual([m.group(1) for m in PATH.finditer(line)], ["hyperx_linux/drivers/gone.py"])
        self.assertFalse(exists("hyperx_linux/drivers/gone.py"))
        self.assertTrue(exists("tests/fakes.FakeNode"))


if __name__ == "__main__":
    unittest.main()
