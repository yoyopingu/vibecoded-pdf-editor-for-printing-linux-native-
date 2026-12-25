"""
Hygiene: things about the source that no runtime test would reach.

These exist because splitting the big modules moved imports around, and an
import that ended up in the wrong module only fails on the line that needs it —
which may be an error path, a printer fallback, or a paint routine that runs
once a session. Two such NameErrors sat in tools/printing for exactly that
reason: preview.py called QTimer.singleShot in showEvent without importing
QTimer, and dialog.py called pil_to_qpixmap while preview.py was the module
that imported it.
"""
import ast
import builtins
import pathlib
import symtable
import string
import subprocess
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent
TOOLS = REPO / "tools"
_BUILTINS = set(dir(builtins))


def _sources():
    return sorted(TOOLS.rglob("*.py"))


def test_every_global_name_has_a_module_level_binding():
    """A name a function reads out of module scope has to be bound there.

    symtable settles what the eye cannot: for every scope it reports whether a
    name is local, a parameter, imported, assigned or free. Anything left over
    is read from the module's own namespace, so the module must define it —
    otherwise the line raises NameError the first time it runs."""
    missing = []
    for f in _sources():
        st = symtable.symtable(f.read_text(), str(f), "exec")
        module_names = {s.get_name() for s in st.get_symbols()}

        def walk(tab, path):
            for sym in tab.get_symbols():
                name = sym.get_name()
                if not sym.is_referenced():
                    continue
                if (sym.is_local() or sym.is_parameter() or sym.is_imported()
                        or sym.is_free() or sym.is_assigned()):
                    continue
                if name in module_names or name in _BUILTINS or name.startswith("__"):
                    continue
                missing.append(f"{f.relative_to(REPO)}: {'.'.join(path)} reads {name}")
            for child in tab.get_children():
                walk(child, path + (child.get_name(),))

        walk(st, ())
    assert not missing, "names read from module scope but never bound there:\n  " + \
                        "\n  ".join(missing)


def test_no_import_is_left_unused():
    """An import nothing references is the other half of the same mistake: the
    name landed in a module that does not need it, and usually the module that
    does went without."""
    unused = []
    for f in _sources():
        if f.name == "__init__.py":
            continue          # re-export surface: bound on purpose, used elsewhere
        src = f.read_text()
        lines = src.splitlines()
        tree = ast.parse(src)
        bound = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for a in node.names:
                    if a.name != "*":
                        bound.append((a.asname or a.name.split(".")[0], node.lineno))
        used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        for n in ast.walk(tree):
            if isinstance(n, ast.Attribute):
                root = n
                while isinstance(root, ast.Attribute):
                    root = root.value
                if isinstance(root, ast.Name):
                    used.add(root.id)
        for name, line in sorted(set(bound), key=lambda kv: kv[1]):
            if name in used or "noqa" in lines[line - 1]:
                continue
            unused.append(f"{f.relative_to(REPO)}:{line} imports {name}")
    assert not unused, "imports nothing uses:\n  " + "\n  ".join(unused)


def test_no_local_import_repeats_the_module_s_own():
    """Re-importing at the top of a function what the module already imported
    unconditionally does nothing but hide where the name comes from."""
    dupes = []
    for f in _sources():
        tree = ast.parse(f.read_text())
        top = {}
        for node in tree.body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for a in node.names:
                    top[a.asname or a.name.split(".")[0]] = (
                        getattr(node, "module", None), a.name)
        seen = set()
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Import, ast.ImportFrom)) or node in tree.body:
                continue
            if id(node) in seen:
                continue            # ast.walk reaches nested functions twice
            seen.add(id(node))
            mod = getattr(node, "module", None)
            for a in node.names:
                name = a.asname or a.name.split(".")[0]
                if top.get(name) == (mod, a.name):
                    dupes.append(f"{f.relative_to(REPO)}:{node.lineno} re-imports {name}")
    assert not dupes, "local imports the module already has:\n  " + "\n  ".join(dupes)


def test_no_module_imports_itself_in_a_circle():
    """Four cycles used to run through tools.viewer.tab and tools.render, and
    each one was held together by function-level imports that existed only to
    postpone the loop past module load. They are broken structurally now — a
    marker base class in tools/viewer/tab_base.py, and a geometry helper filed
    where its caller lives — so the graph should stay acyclic on its own.

    Deferred imports count here. An import inside a function is still a
    dependency; hiding it from the module loader does not make the design
    acyclic, it makes the cycle harder to see."""
    graph = {}
    for f in _sources():
        mod = str(f.relative_to(REPO).with_suffix("")).replace("/", ".")
        mod = mod.removesuffix(".__init__")
        tree = ast.parse(f.read_text())
        targets, seen = set(), set()
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Import, ast.ImportFrom)) or id(node) in seen:
                continue
            seen.add(id(node))
            if isinstance(node, ast.ImportFrom):
                if node.module and node.module.startswith("tools"):
                    targets.add(node.module)
            else:
                targets.update(a.name for a in node.names if a.name.startswith("tools"))
        graph[mod] = targets

    cycles, stack, state = [], [], {}
    def visit(node):
        state[node] = "open"
        stack.append(node)
        for nxt in sorted(graph.get(node, ())):
            if nxt not in graph:
                continue
            if state.get(nxt) == "open":
                cycles.append(" -> ".join(stack[stack.index(nxt):] + [nxt]))
            elif nxt not in state:
                visit(nxt)
        stack.pop()
        state[node] = "done"
    for mod in sorted(graph):
        if mod not in state:
            visit(mod)
    assert not cycles, "import cycles:\n  " + "\n  ".join(sorted(set(cycles)))


def test_print_imposition_builds_without_pyqt():
    script = r'''
import sys
import tempfile
class BlockQt:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "PyQt6" or fullname.startswith("PyQt6."):
            raise ImportError("PyQt6 blocked for headless test")
        return None
sys.meta_path.insert(0, BlockQt())
import os
import pikepdf
from tools.printing.handling import (
    build_poster_pdf, build_nup_pdf, build_booklet_pdf)
with tempfile.TemporaryDirectory() as folder:
    src = os.path.join(folder, "src.pdf")
    doc = pikepdf.new()
    doc.add_blank_page(page_size=(200, 300))
    doc.save(src)
    doc.close()
    build_poster_pdf(src, None, (200, 300), 100, 0, False, False,
                     os.path.join(folder, "poster.pdf"))
    build_nup_pdf(src, None, (200, 300), 4, "h", False, False,
                  os.path.join(folder, "nup.pdf"))
    build_booklet_pdf(src, None, (400, 300), "left", "both", 1, 0,
                      False, os.path.join(folder, "booklet.pdf"))
'''
    result = subprocess.run([sys.executable, "-c", script], cwd=REPO,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr


def test_english_catalog_covers_literal_messages_and_preserves_fields():
    from tools.i18n import _EN

    # Python silently overwrites duplicate keys before runtime lookup.
    tree = ast.parse((TOOLS / "i18n.py").read_text(encoding="utf-8"))
    catalog = next(node.value for node in tree.body
                   if isinstance(node, ast.AnnAssign) and node.target.id == "_EN")
    assert len(catalog.keys) == len(_EN), "duplicate English translation key"

    def fields(message):
        return sorted(field for _, field, _, _ in string.Formatter().parse(message)
                      if field is not None)

    for source, translation in _EN.items():
        assert fields(source) == fields(translation), source
    missing = []
    for path in _sources():
        for call in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                    and call.func.id == "tr" and call.args
                    and isinstance(call.args[0], ast.Constant)
                    and call.args[0].value not in _EN):
                missing.append((path.name, call.lineno, call.args[0].value))
    assert not missing, missing
