"""Plugin Manager v3"""
import os, sys, importlib.util, logging, shutil, tempfile
from PyQt6.QtWidgets import (
    QVBoxLayout, QPushButton,
    QListWidget, QListWidgetItem, QTextEdit, QFileDialog, QGroupBox
)
from PyQt6.QtCore import Qt
from tools._base import BasePanel, make_label
from tools.i18n import tr

PLUGIN_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "plugins")


def _install_plugin(src, dest):
    """Publish a complete plugin while keeping any old version on failure."""
    directory = os.path.dirname(os.path.abspath(dest))
    os.makedirs(directory, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.folio-plugin-', dir=directory) as stage:
        candidate = os.path.join(stage, 'plugin.py')
        shutil.copy2(src, candidate)
        os.replace(candidate, dest)


def _plugin_files(plugin_dir):
    """List installed files without importing or executing them."""
    try:
        filenames = sorted(os.listdir(plugin_dir))
    except FileNotFoundError:
        return []
    except OSError:
        logging.warning("Could not read plugin directory %s", plugin_dir, exc_info=True)
        return []
    return [name for name in filenames if name.endswith('.py') and not name.startswith('_')]


def discover_plugins(plugin_dir=PLUGIN_DIR):
    # Discovery runs during window construction, including from read-only
    # installations. Creating the directory belongs to install/open, not scan.
    results = []
    for fname in _plugin_files(plugin_dir):
        fpath = os.path.join(plugin_dir, fname)
        try:
            spec   = importlib.util.spec_from_file_location(f"plugins.{fname[:-3]}", fpath)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            for attr in dir(module):
                obj = getattr(module, attr)
                if (isinstance(obj, type) and issubclass(obj, BasePanel)
                        and obj is not BasePanel and hasattr(obj, "PLUGIN_NAME")):
                    icon  = getattr(obj, "PLUGIN_ICON", "Plugin")
                    results.append((f"{icon}  {obj.PLUGIN_NAME}", obj))
                    break
        except Exception as exc:
            print(f"[Plugin] {fname}: {exc}", file=sys.stderr)
    return results


class PluginManagerPanel(BasePanel):
    TITLE    = "Plugin-Manager"
    SUBTITLE = "Eigene Werkzeuge installieren und verwalten."

    def build_ui(self, layout):
        ib = QGroupBox(tr("WIE PLUGINS FUNKTIONIEREN"))
        il = QVBoxLayout(ib)
        il.addWidget(make_label(tr("Plugin-Ordner:  {p0}").format(p0=PLUGIN_DIR), dim=True))
        il.addWidget(make_label(tr(
            "Lege eine .py-Datei mit einer BasePanel-Unterklasse und PLUGIN_NAME "
            "in den Plugin-Ordner. Nach einem Neustart erscheint das Plugin in der Seitenleiste."), dim=True))
        ob = QPushButton(tr("Plugin-Ordner öffnen"))
        ob.setObjectName("secondaryBtn"); ob.clicked.connect(self._open_folder); il.addWidget(ob)
        layout.addWidget(ib)
        layout.addWidget(make_label(tr("Installierte Plugins:"), dim=True))
        self.plugin_list = QListWidget(); self.plugin_list.setMinimumHeight(120)
        self.plugin_list.currentItemChanged.connect(self._show_details)
        layout.addWidget(self.plugin_list)
        self.detail = QTextEdit(); self.detail.setReadOnly(True); self.detail.setMaximumHeight(90)
        self.detail.setPlaceholderText(tr("Plugin auswählen für Details..."))
        layout.addWidget(self.detail)
        self._refresh()

    def build_action_row(self, row):
        ib = QPushButton(tr("Plugin installieren (.py)..."))
        ib.setObjectName("secondaryBtn"); ib.clicked.connect(self._install); row.addWidget(ib)
        row.addStretch()
        rb = QPushButton(tr("Liste aktualisieren"))
        rb.setObjectName("actionBtn"); rb.clicked.connect(self._refresh); row.addWidget(rb)

    def _refresh(self):
        self.plugin_list.clear()
        # Refresh and installation must not run arbitrary plugin module code:
        # the interface promises that plugins become active on the next launch.
        plugins = _plugin_files(PLUGIN_DIR)
        if not plugins:
            self.plugin_list.addItem(tr("  (keine Plugins installiert)")); return
        for filename in plugins:
            item = QListWidgetItem("  " + filename)
            item.setData(Qt.ItemDataRole.UserRole, filename)
            self.plugin_list.addItem(item)

    def _show_details(self, current, _):
        filename = current.data(Qt.ItemDataRole.UserRole) if current else None
        if not filename:
            self.detail.clear()
            return
        self.detail.setPlainText(
            tr("Datei: {p0}\nPlugins werden beim Start geladen.").format(p0=filename))

    def _install(self):
        from PyQt6.QtWidgets import QMessageBox
        src, _ = QFileDialog.getOpenFileName(self,tr("Plugin auswählen"),"",tr("Python-Dateien (*.py)"))
        if not src: return
        dest = os.path.join(PLUGIN_DIR, os.path.basename(src))
        # Every step here can fail on a real machine — an unreadable source, a
        # read-only plugin folder — and an exception in a slot takes the app
        # down rather than reporting a failed install.
        if os.path.abspath(src) == os.path.abspath(dest):
            self.log.log(tr("Plugin ist bereits installiert."))
            return
        if os.path.lexists(dest):
            if QMessageBox.question(
                    self, tr("Plugin ersetzen?"),
                    tr('"{p0}" ist bereits installiert. Ersetzen?').format(
                        p0=os.path.basename(dest))) != QMessageBox.StandardButton.Yes:
                return
        try:
            _install_plugin(src, dest)
        except Exception as e:
            self.log.log(tr('Installation fehlgeschlagen: {p0}').format(p0=e), error=True)
            QMessageBox.warning(self, tr("Installation fehlgeschlagen"), str(e))
            return
        self.log.log(tr("Installiert. Nach Neustart aktiv."))
        self._refresh()

    def _open_folder(self):
        import subprocess
        try:
            os.makedirs(PLUGIN_DIR, exist_ok=True)
            subprocess.Popen(["xdg-open", PLUGIN_DIR])
        except Exception as e:
            # No xdg-open on a bare desktop, or the folder cannot be created.
            self.log.log(tr('Ordner konnte nicht geoeffnet werden: {p0}\n{p1}').format(
                p0=PLUGIN_DIR, p1=e), error=True)

    def _run_action(self): return tr("Buttons oben verwenden.")
