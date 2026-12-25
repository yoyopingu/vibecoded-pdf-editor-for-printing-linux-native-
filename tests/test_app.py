"""
App.
"""
import os, sys, time
from tools.panels.compress import CompressPanel
from tools.panels.crop_resize import CropResizePanel
from tools.panels.grayscale import GrayscalePanel
from tools.panels.impose import ImposePanel
from tools.panels.page_numbers import PageNumbersPanel
from tools.app_state import AppState
import tools.app as MAIN
import tools.shell.instance as INSTANCE
from tests.support import FX, _TMP, _app, _open, _spin, _wait_for


_HOST_SCRIPT = '''
import sys, os
sys.path.insert(0, {repo!r})
os.environ["QT_QPA_PLATFORM"] = "offscreen"
from PyQt6.QtWidgets import QApplication
from PyQt6.QtCore import QTimer
app = QApplication([])
import tools.app as MAIN
import tools.shell.instance as INSTANCE
INSTANCE._IPC_KEY = {key!r}   # own socket, so a real running app is untouched
win = MAIN.MainWindow(open_file={src!r})
win.show()
seen = []
win._open_multi = lambda files: (seen.append(len(files)),
                                 print("MULTI", len(files), flush=True))
raises = []
_raise = win._raise_to_front
def _raise_to_front(activation_token=""):
    raises.append(activation_token)
    print("TOKEN", activation_token or "-", "x%d" % len(raises), flush=True)
    _raise(activation_token)
win._raise_to_front = _raise_to_front
# open_paths defers the actual open to the next event-loop turn, so report the
# tab count from there rather than straight after the call.
_fwd = win._open_forwarded
def _open_forwarded(paths):
    _fwd(paths)
    if len(paths) == 1:
        print("TABS", win.viewer.tabs.count(), "raises=%d" % len(raises), flush=True)
win._open_forwarded = _open_forwarded
MAIN._listen_for_open_requests(win)
print("READY", int(win._ipc_server.isListening()), flush=True)
QTimer.singleShot(20000, lambda: os._exit(2))
app.exec()
'''


_EXIT_SCRIPT = '''
import sys, os, time
sys.path.insert(0, {repo!r})
os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.argv = ["folio", {src!r}]
import tools.app as MAIN
import tools.shell.instance as INSTANCE
INSTANCE._IPC_KEY = {key!r}   # own socket, so a real running app is untouched
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication

# Quit the way a user does, once the first page has actually rendered. A fixed
# 1.5 s pause paid for empty time on every process and could still be too short
# for a slow machine.
_show = MAIN.MainWindow.show
def show(self):
    self.destroyed.connect(lambda: print("DESTROYED", flush=True))
    _show(self)
    deadline = time.monotonic() + 10
    def after_render():
        tab = self.viewer.tabs.currentWidget()
        single = getattr(tab, "single", None)
        if single is not None and single._last_pm is not None and single._render_task is None:
            print("RENDERED", flush=True)
            QApplication.instance().quit()
        elif time.monotonic() >= deadline:
            os._exit(3)
        else:
            QTimer.singleShot(10, after_render)
    QTimer.singleShot(0, after_render)
MAIN.MainWindow.show = show
try:
    MAIN.main()
except SystemExit as e:
    print("RC", e.code, flush=True)
'''


def test_app_exits_without_crashing():
    """Quitting must not dump core.

    The widget tree used to survive until interpreter finalisation, where PyQt's
    own cleanup_on_exit atexit hook destroyed it — that walk dereferenced a
    wrapper whose C++ object had already gone and segfaulted inside
    sip_api_get_address. It hit *every* quit, and only showed up as a core dump
    after the window had already vanished. Has to run as a real process: the
    fault is in how this one shuts down."""
    import subprocess
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = os.path.join(_TMP, "exit_host.py")
    with open(script, "w") as f:
        f.write(_EXIT_SCRIPT.format(repo=repo, src=FX["normal"],
                                    key=os.path.join(_TMP, "exit.sock")))
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    runs = []
    for _ in range(3):          # the crash was racy — one clean run proves little
        p = subprocess.run([sys.executable, "-u", script], env=env,
                           capture_output=True, text=True, timeout=120)
        assert "RENDERED" in p.stdout, \
            f"app quit before its first page rendered (rc={p.returncode})"
        assert "DESTROYED" in p.stdout.split("RC ")[0], p.stdout
        runs.append(p.returncode)
    bad = [rc for rc in runs if rc != 0]
    assert not bad, (f"app exited with {runs} "
                     f"(negative = killed by signal, -11 = SIGSEGV)")
    return f"{len(runs)} clean exits"


def _expect_line(proc, prefix, timeout=25.0):
    """Read the child's stdout until a line starts with `prefix`."""
    end = time.time() + timeout
    while time.time() < end:
        line = proc.stdout.readline()
        if not line:
            break
        line = line.strip()
        if line.startswith(prefix):
            return line
    raise AssertionError(f"child never reported {prefix!r}")


def test_forwarded_launch_does_not_sweep_live_instance_files():
    import subprocess
    import tempfile
    from unittest.mock import MagicMock, patch
    import tools._base as base
    import tools.pdf_access as access

    class StopAfterSweep(Exception):
        pass

    with tempfile.TemporaryDirectory(dir=_TMP) as root:
        view_dir = os.path.join(root, "view")
        unlock_dir = os.path.join(root, "unlocked")
        os.mkdir(view_dir, 0o700); os.mkdir(unlock_dir, 0o700)
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        view = os.path.join(view_dir, f"view_p{child.pid}_orphan.pdf")
        unlocked = os.path.join(unlock_dir, f"unlocked_p{child.pid}_orphan.pdf")
        for path in (view, unlocked):
            with open(path, "wb") as stream:
                stream.write(b"in use")

        fake_app = MagicMock()
        with patch.object(MAIN, "QApplication", return_value=fake_app), \
             patch.object(MAIN, "install_qt_message_handler"), \
             patch.object(MAIN.AppStyle, "create"), \
             patch.object(MAIN, "install_number_field_behaviour"), \
             patch.object(MAIN, "load_language", side_effect=StopAfterSweep), \
             patch.object(base, "snapshot_dir", return_value=view_dir), \
             patch.object(access, "unlocked_dir", return_value=unlock_dir), \
             patch.object(MAIN.sys, "argv", ["folio"]):
            with patch.object(MAIN, "_forward_to_running_instance", return_value=True):
                MAIN.main()
            assert os.path.isfile(view) and os.path.isfile(unlocked)

            # A real startup still clears leftovers once forwarding fails.
            with patch.object(MAIN, "_forward_to_running_instance", return_value=False):
                try:
                    MAIN.main()
                except StopAfterSweep:
                    pass
                else:
                    raise AssertionError("startup did not reach settings loading")
            assert not os.path.exists(view) and not os.path.exists(unlocked)


def test_single_instance_forwards_files():
    """A second launch must hand its files to the already-running window instead
    of opening another one. Driven as two real processes, which is the case that
    actually broke: opening a PDF from the file manager started a new app."""
    import subprocess
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = os.path.join(_TMP, "ipc_host.py")
    # A private key: the developer's own copy of the app may well be running,
    # and it would answer on the production socket.
    key = os.path.join(_TMP, "forward.sock")
    # Patched where it is read: _forward_to_running_instance resolves
    # _IPC_KEY in its own module, so rebinding main's copy would leave the
    # test talking to the production socket — and to the developer's own
    # running app, which would answer.
    real_key, INSTANCE._IPC_KEY = INSTANCE._IPC_KEY, key
    with open(script, "w") as f:
        f.write(_HOST_SCRIPT.format(repo=repo, src=FX["normal"], key=key))

    # No instance running yet → forwarding must fail so the app opens normally.
    assert MAIN._forward_to_running_instance([FX["normal"]]) is False

    host = subprocess.Popen([sys.executable, "-u", script],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    try:
        assert _expect_line(host, "READY") == "READY 1", "host is not listening"
        # one file → a tab in the window that is already open, and the launcher's
        # XDG activation token travels with it. Without that token a Wayland
        # compositor refuses to let the running instance raise itself, which is
        # why the file used to open silently in the background.
        os.environ["XDG_ACTIVATION_TOKEN"] = "tok-abc123"
        try:
            assert MAIN._forward_to_running_instance([FX["single"]]) is True
        finally:
            os.environ.pop("XDG_ACTIVATION_TOKEN", None)
        got = _expect_line(host, "TOKEN").split()[1]
        assert got == "tok-abc123", f"activation token not forwarded (got {got!r})"
        tab_line = _expect_line(host, "TABS").split()
        tabs = int(tab_line[1])
        # tabs == 2 also proves the token line was not mistaken for a path.
        assert tabs == 2, f"forwarded file did not become a second tab ({tabs})"
        # Exactly one raise. A second, tokenless requestActivate() landing right
        # behind the good one is what left the window blinking instead of
        # coming forward on Wayland.
        raises = int(tab_line[2].split("=")[1])
        assert raises == 1, f"window was raised {raises}x for one delivery"
    finally:
        host.kill(); host.wait(timeout=10)
        INSTANCE._IPC_KEY = real_key


def test_open_paths_routes_by_count():
    """One file goes straight to a tab, several go to the sort/merge preview.
    Driven against the real method with a stand-in window, so it stays
    deterministic (a second MainWindow in this process is not)."""
    class FakeWindow:
        # The real _open_forwarded, so the deferred hand-off is exercised too.
        _open_forwarded = MAIN.MainWindow._open_forwarded
        def __init__(self):
            self.raised = []; self.opened = []; self.multi = None
            self.viewer = self
        def _raise_to_front(self, activation_token=""):
            self.raised.append(activation_token)
        def _switch(self, idx): pass
        def open_file(self, path): self.opened.append(path)
        def _open_multi(self, files): self.multi = list(files)

    def _deliver(w, paths, token=""):
        MAIN.MainWindow.open_paths(w, paths, token)
        _spin(10, 0.0)      # open_paths defers the open by one event-loop turn

    w = FakeWindow()
    _deliver(w, [FX["normal"]], "tok-1")
    assert w.opened == [FX["normal"]] and w.multi is None
    assert w.raised == ["tok-1"], f"raised {w.raised}, expected one raise with the token"

    w = FakeWindow()
    _deliver(w, [FX["normal"], FX["single"]])
    assert w.multi == [FX["normal"], FX["single"]] and w.opened == []
    assert len(w.raised) == 1, f"raised {len(w.raised)}x for one delivery"

    w = FakeWindow()
    _deliver(w, [os.path.join(_TMP, "does_not_exist.pdf")])
    assert w.opened == [] and w.multi is None, "missing files must be ignored"


def _popup_fully_visible(cb):
    """How many of a combo's items are fully inside its open popup."""
    cb.showPopup()
    view = cb.view()
    assert _wait_for(lambda: view.isVisible() and view.viewport().height() > 0), \
        "combo popup never opened"
    vp = view.viewport(); model = view.model()
    n = 0
    for i in range(cb.count()):
        r = view.visualRect(model.index(i, 0))
        if r.top() >= 0 and r.bottom() <= vp.height():
            n += 1
    cb.hidePopup()
    return n


def test_dropdowns_show_all_their_options():
    """Vertical padding on QComboBox makes Qt size the drop-down one row short,
    so even a two-option dropdown had to be scrolled. Check the real stylesheet
    against a range of item counts and against every combo in the tool panels."""
    from PyQt6.QtWidgets import QComboBox, QWidget, QVBoxLayout
    old = _app.styleSheet()
    try:
        for style in (MAIN.STYLE, MAIN.LIGHT_STYLE):
            _app.setStyleSheet(style)
            for count in (2, 3, 5, 11, 14):
                host = QWidget(); lay = QVBoxLayout(host)
                cb = QComboBox(); cb.addItems([f"Option {i+1}" for i in range(count)])
                lay.addWidget(cb); host.resize(320, 80); host.show()
                _app.processEvents()
                visible = _popup_fully_visible(cb)
                host.hide()
                assert visible == count, \
                    f"{count}-item dropdown shows only {visible} items — it scrolls"
        # and the combos the tools actually use
        _app.setStyleSheet(MAIN.STYLE)
        _open(FX["normal"])
        for panel_cls in (CropResizePanel, PageNumbersPanel, CompressPanel):
            p = panel_cls(); p.resize(900, 600); p.show(); _app.processEvents()
            if panel_cls is CropResizePanel:
                p.nup.button.click()
            for cb in p.findChildren(QComboBox):
                if cb.count() < 2: continue
                visible = _popup_fully_visible(cb)
                assert visible == cb.count(), \
                    (f"{panel_cls.__name__}: a {cb.count()}-option dropdown shows "
                     f"only {visible} — it scrolls")
            p.hide()
    finally:
        _app.setStyleSheet(old)


def test_light_theme_reaches_every_colour_source():
    """Startup used to set the stylesheet and the viewer palette but leave
    app_state.THEME on its initial defaults, so anything drawn with theme_color()
    — the Greyscale preview area above all — kept the old palette in light mode."""
    import tools.app_state as _as
    old = _app.styleSheet()
    try:
        MAIN.apply_theme_globally("light")
        assert _as.THEME["BG"] == "#edf1f7", f"THEME not switched: {_as.THEME['BG']}"
        from tools.theme import _TV
        assert _TV["viewer_bg"] == "#e8edf3"
        # the greyscale preview follows a *runtime* switch as well
        _open(FX["normal"])
        g = GrayscalePanel(); g.resize(900, 600); g.show()
        g._build_preview(3)
        _app.processEvents()
        light_css = g._preview_box.styleSheet()
        assert "#e8edf3" in light_css, light_css
        MAIN.apply_theme_globally("dark")
        _app.processEvents()
        dark_css = g._preview_box.styleSheet()
        assert dark_css != light_css and "#111827" in dark_css, dark_css
        g.hide()
    finally:
        MAIN.apply_theme_globally("dark")
        _app.setStyleSheet(old)


def test_preview_canvas_follows_the_theme():
    """The preview panes paint their own backdrop into a pixmap and put that
    over the label. The backdrop was the dark card colour spelled out as a
    literal, so in light mode the label underneath went light and the pixmap
    covering it stayed dark — and nothing repainted it on a switch, because
    _apply_theme only ever restyled the label."""
    from tools.theme import _TV
    from PyQt6.QtGui import QColor
    old = _app.styleSheet()
    try:
        _open(FX["normal"])
        p = CropResizePanel(); p.nup.button.setChecked(True)
        p.resize(1000, 700); p.show()
        def corner():
            pm = p._preview.pixmap()
            if pm is None or pm.isNull():
                return None
            img = pm.toImage()
            return QColor(img.pixel(img.width() - 1, img.height() - 1)).name()

        assert _wait_for(lambda: corner() is not None), "preview never drew"
        seen = {}
        for theme in ("light", "dark"):
            MAIN.apply_theme_globally(theme)
            assert _wait_for(lambda: corner() == _TV["border"]), \
                (theme, corner(), _TV["card_bg"])
            seen[theme] = corner()
        assert seen["light"] != seen["dark"], seen
        p.hide()
    finally:
        MAIN.apply_theme_globally("dark")
        _app.setStyleSheet(old)


def test_clicking_a_number_field_selects_its_value():
    """Click a number field and the value is selected, ready to be typed over —
    then click again and the caret goes where you clicked, so it can be edited.

    Every other application does this. This one put a caret between two digits,
    so changing 20 to 5 meant selecting by hand or three backspaces.

    Text fields are deliberately left alone: a file path or a page range is
    usually edited, not replaced."""
    from PyQt6.QtWidgets import QWidget, QVBoxLayout, QSpinBox, QDoubleSpinBox, QLineEdit
    from PyQt6.QtCore import Qt, QPoint
    from PyQt6.QtTest import QTest
    from tools.shell.inputs import install

    filt = install(_app)
    w = QWidget(); lay = QVBoxLayout(w)
    spin = QDoubleSpinBox(); spin.setRange(0, 999); spin.setValue(20.0)
    other = QSpinBox(); other.setRange(0, 999); other.setValue(7)
    path = QLineEdit("/home/somebody/a file.pdf")
    for x in (spin, other, path):
        lay.addWidget(x)
    # Other tests in this process have left windows around; without activating
    # this one the click never delivers focus to it. And focus has to start
    # somewhere else, or showing the window hands it to the first spin box and
    # the test measures that rather than the click.
    w.show(); w.raise_(); w.activateWindow()
    path.setFocus(); _spin(4, 0.0)
    assert not spin.lineEdit().hasFocus()

    def click(widget):
        le = widget.lineEdit() if hasattr(widget, "lineEdit") else widget
        QTest.mouseClick(le, Qt.MouseButton.LeftButton,
                         pos=QPoint(6, le.height() // 2))
        _spin(6, 0.0)

    try:
        click(spin)
        assert spin.lineEdit().selectedText(), "first click selected nothing"

        QTest.keyClicks(spin.lineEdit(), "5"); _spin(4, 0.0)
        assert spin.lineEdit().text() == "5", \
            f"typing did not replace the value ({spin.lineEdit().text()!r})"

        click(spin)
        assert spin.lineEdit().selectedText() == "", \
            "the second click re-selected everything — the field cannot be edited"

        click(other)
        assert other.lineEdit().selectedText(), "moving to another field selected nothing"

        click(path)
        assert path.selectedText() == "", "a text field should not select-all"
    finally:
        _app.removeEventFilter(filt)
        import tools.shell.inputs as _inputs
        _inputs._filter = None
        w.deleteLater(); _app.processEvents()


def test_a_forwarded_file_survives_a_garbage_collection():
    """The accepted socket has to stay referenced from Python until it is done.

    nextPendingConnection() returns a QLocalSocket that C++ owns — parented to
    the server — so the socket survives. Its Python wrapper did not: nothing
    referenced it once _serve returned, and collecting it took the connections
    to readyRead and disconnected with it. The bytes still arrived and nobody
    was listening, so the launch silently did nothing.

    Timing decided whether a collection landed in that window, which made it an
    intermittent failure rather than an obvious one. Here the collection is
    forced into exactly that window, so the bug is deterministic."""
    import gc
    from PyQt6.QtNetwork import QLocalSocket

    class _Win:
        def __init__(self): self.got = []
        def open_paths(self, paths, token=""): self.got.append((list(paths), token))

    key = os.path.join(_TMP, "gc.sock")
    real_key, INSTANCE._IPC_KEY = INSTANCE._IPC_KEY, key
    win = _Win()
    server = INSTANCE._listen_for_open_requests(win)
    try:
        assert server is not None and server.isListening(), "listener did not start"
        sock = QLocalSocket()
        sock.connectToServer(key)
        assert sock.waitForConnected(2000), "client could not connect"

        # Let the server accept it. _serve runs here, with nothing to read yet —
        # the state the failure needed.
        assert _wait_for(lambda: bool(server.findChildren(QLocalSocket))), \
            "server never accepted the connection"
        gc.collect()

        sock.write((FX["single"] + "\n").encode("utf-8"))
        sock.flush()
        if sock.bytesToWrite():
            sock.waitForBytesWritten(2000)
        sock.disconnectFromServer()
        assert _wait_for(lambda: bool(win.got)), "the forwarded path never arrived"
        paths, _token = win.got[0]
        assert paths == [FX["single"]], f"wrong payload: {win.got!r}"
    finally:
        try:
            server.close()
        except Exception:
            pass
        INSTANCE._IPC_KEY = real_key
    return "accepted socket survived a collection"


def test_forwarded_request_waits_for_all_newline_terminated_chunks():
    from PyQt6.QtNetwork import QLocalSocket

    class Window:
        def __init__(self): self.got = []
        def open_paths(self, paths, token=""): self.got.append((paths, token))

    key = os.path.join(_TMP, "chunks.sock")
    original, INSTANCE._IPC_KEY = INSTANCE._IPC_KEY, key
    win = Window()
    server = INSTANCE._listen_for_open_requests(win)
    try:
        sock = QLocalSocket()
        sock.connectToServer(key)
        assert sock.waitForConnected(2000)
        sock.write((INSTANCE._IPC_TOKEN_PREFIX + "token\n").encode())
        sock.flush()
        assert _wait_for(lambda: bool(server.findChildren(QLocalSocket)))
        _app.processEvents()
        assert not win.got
        sock.write((FX["single"] + "\n" + FX["normal"] + "\n").encode())
        sock.flush()
        sock.disconnectFromServer()
        assert _wait_for(lambda: bool(win.got))
        assert win.got == [([FX["single"], FX["normal"]], "token")]
    finally:
        server.close()
        INSTANCE._IPC_KEY = original


def test_invalid_numeric_settings_fall_back_to_safe_defaults():
    from tools.shell.settings import AppSettings

    class Settings:
        value_to_return = None

        def value(self, key, default):
            return self.value_to_return

    settings = AppSettings()
    settings._qs = Settings()
    for bad in (None, "broken", "9" * 100, -1, True, 1.5):
        settings._qs.value_to_return = bad
        assert settings.ram_percent() == 25
        assert settings.pdfx_image_dpi() == 600
    settings._qs.value_to_return = "72"
    assert settings.ram_percent() == 72
    assert settings.pdfx_image_dpi() == 72
    settings._qs.value_to_return = "100"
    assert settings.ram_percent() == 25
    assert settings.pdfx_image_dpi() == 100


def test_every_performance_setting_changes_something():
    """A control that does nothing is worse than no control.

    The dialog offered "Rendering-Geschwindigkeit: Ausgewogen / Schnell /
    Maximum (alle Kerne)", which mapped to a render_threads/thumb_threads pair
    that apply_performance_settings ignored on purpose — and could not have
    used, because PDFIUM_LOCK serialises every pdfium call in the process.
    It promised all your cores and did nothing at all.

    What is left has to be real, so this drives each one and checks the thing
    it claims to control actually moves."""
    from tools.render.queue import apply_performance_settings, prerender_enabled
    from tools.render.caches import _ThumbnailCache, _FullPageCache
    from tools.shell.settings import AppSettings, PerformanceDialog

    before = (_ThumbnailCache.MAX_BYTES, _FullPageCache.MAX_BYTES,
              prerender_enabled())
    try:
        apply_performance_settings(prerender=False, thumb_bytes=9 * 1024 * 1024,
                                   full_page_bytes=17 * 1024 * 1024)
        assert prerender_enabled() is False, "the pre-render switch did nothing"
        assert _ThumbnailCache.MAX_BYTES == 9 * 1024 * 1024, \
            "the thumbnail budget did nothing"
        assert _FullPageCache.MAX_BYTES == 17 * 1024 * 1024, \
            "the full-page budget did nothing"

        apply_performance_settings(prerender=True, thumb_bytes=before[0],
                                   full_page_bytes=before[1])
        assert prerender_enabled() is True
    finally:
        apply_performance_settings(prerender=before[2], thumb_bytes=before[0],
                                   full_page_bytes=before[1])

    # And nothing is left in the dialog that AppSettings cannot answer for.
    dlg = PerformanceDialog()
    try:
        s = AppSettings.get()
        for gone in ("speed_preset", "render_threads", "thumb_threads"):
            assert not hasattr(s, gone), f"{gone} survived the removal"
        assert not hasattr(dlg, "_speed_combo"), "the inert control is still there"
        assert hasattr(dlg, "_prerender_cb") and hasattr(dlg, "_ram_spin")
    finally:
        dlg.deleteLater(); _app.processEvents()
    return "pre-render and cache size both bite; the thread count is gone"


def test_the_wheel_does_not_change_a_setting_it_is_only_passing_over():
    """Scrolling a dialog must not alter the settings the pointer crosses, and
    must still scroll the dialog.

    Scrolling down the print dialog changed the paper size, the duplex edge or
    the colour mode on the way past. The first attempt at stopping that broke
    scrolling altogether, twice over: it matched QAbstractSlider, which
    QScrollBar inherits — so it ate the wheel on the scroll bars themselves —
    and it consumed the event rather than passing it on, so even a panel with
    no scroll bar under the pointer stopped moving. Both halves are asserted
    here."""
    from PyQt6.QtWidgets import (QWidget, QVBoxLayout, QComboBox, QSpinBox,
                                 QSlider, QScrollArea)
    from PyQt6.QtCore import Qt, QPoint, QPointF
    from PyQt6.QtGui import QWheelEvent
    from tools.shell.inputs import install

    install(_app)
    inner = QWidget(); lay = QVBoxLayout(inner)
    combo = QComboBox(); combo.addItems(["A4", "A3", "Letter"]); combo.setCurrentIndex(0)
    spin  = QSpinBox(); spin.setRange(0, 99); spin.setValue(5)
    slide = QSlider(Qt.Orientation.Horizontal); slide.setRange(0, 50); slide.setValue(10)
    for x in (combo, spin, slide):
        lay.addWidget(x)
    for i in range(40):                       # enough content to need scrolling
        lay.addWidget(QSpinBox())
    area = QScrollArea(); area.setWidgetResizable(True); area.setWidget(inner)
    area.resize(300, 200); area.show(); area.raise_(); area.activateWindow()
    _spin(6, 0.0)

    def wheel(widget):
        centre = widget.rect().center()
        ev = QWheelEvent(QPointF(centre), QPointF(widget.mapToGlobal(centre)),
                         QPoint(0, -120), QPoint(0, -120), Qt.MouseButton.NoButton,
                         Qt.KeyboardModifier.NoModifier,
                         Qt.ScrollPhase.NoScrollPhase, False)
        _app.sendEvent(widget, ev)
        _spin(2, 0.0)

    bar = area.verticalScrollBar()
    assert bar.maximum() > 0, "the fixture does not actually scroll"

    # Over each control: the setting is untouched and the panel still scrolls.
    for widget, read in ((combo, combo.currentIndex),
                         (spin,  spin.value),
                         (slide, slide.value)):
        before_value = read()
        before_scroll = bar.value()
        wheel(widget)
        assert read() == before_value, \
            f"{type(widget).__name__} changed under a wheel that was passing over it"
        assert bar.value() > before_scroll, \
            f"the panel stopped scrolling with the pointer over a {type(widget).__name__}"

    # And the scroll bar itself is not a control to be protected from the wheel.
    before_scroll = bar.value()
    wheel(bar)
    assert bar.value() != before_scroll, "the scroll bar itself stopped scrolling"

    area.deleteLater(); _app.processEvents()
    return "settings untouched, panel still scrolls, scroll bar still works"


def test_a_restricted_pdf_opens_and_a_locked_one_asks_for_the_password():
    """"Password-protected" is two different files and this refused both.

    Most of them are *restricted*: an owner password stops copying or printing
    and the user password is empty. pikepdf and pdfium open one with no
    password at all, which is how every other viewer shows it. This app tested
    PdfReader.is_encrypted, true of both kinds, and turned them away at the
    door — so files that open everywhere else did not open here.

    The rest are *locked*: a real user password, and nothing can read a page
    without it. Those are worth asking about, and now it asks."""
    from tools.pdf_access import encryption_state, is_locked, unlock_to_temp
    import tools.pdf_access as ACCESS
    from tools.viewer.panel import PageViewerPanel
    from pypdf import PdfReader

    assert encryption_state(FX["normal"]) == "open"
    assert encryption_state(FX["restricted"]) == "restricted", \
        "an owner-password file was not recognised as merely restricted"
    assert encryption_state(FX["encrypted"]) == "locked"
    assert not is_locked(FX["restricted"]), \
        "a file every other viewer opens was treated as needing a password"

    vp = PageViewerPanel(); vp.resize(800, 600); vp.show()
    asked = []
    real_ask = ACCESS.ask_password
    try:
        ACCESS.ask_password = lambda path, parent=None: asked.append(path)
        # Restricted: opens, and nothing is asked.
        vp.open_file(FX["restricted"])
        assert _wait_for(lambda: vp.tabs.count() == 1), \
            "a restricted PDF still refused to open"
        assert vp.tabs.count() == 1, "a restricted PDF still refused to open"
        assert not asked, "a restricted PDF asked for a password it does not need"

        # Locked, answered correctly: opens the decrypted copy.
        ACCESS.ask_password = lambda path, parent=None: (asked.append(path), "u")[1]
        vp.open_file(FX["encrypted"])
        assert _wait_for(lambda: vp.tabs.count() == 2), \
            "the right password did not open the file"
        assert asked, "a locked PDF opened without asking for anything"
        assert vp.tabs.count() == 2, "the right password did not open the file"
        opened = vp.tabs.currentWidget().pdf_path
        assert not PdfReader(opened, strict=False).is_encrypted, \
            "the tab is on a file that still needs a password"
    finally:
        ACCESS.ask_password = real_ask
        vp.deleteLater(); _app.processEvents()

    # And the wrong password is refused rather than half-opening something.
    try:
        unlock_to_temp(FX["encrypted"], "not the password")
        raise AssertionError("a wrong password was accepted")
    except AssertionError:
        raise
    except Exception:
        pass
    return "restricted opens silently, locked asks once, wrong password refused"


def test_enter_saves_a_settings_dialog_rather_than_discarding_it():
    """Enter runs the tool in every panel; in a settings dialog it threw the
    settings away.

    Every QPushButton in a QDialog is autoDefault, so Qt made the first in tab
    order the default — and _dlg_buttons adds Cancel before Save, so Cancel
    was it in three of the four. The prepress dialog was worse: its default
    was "Profil installieren…" further up the page, so Enter opened a file
    picker. Found while giving the print dialog its Enter back; the same
    defect, in a helper all four share.
    """
    from PyQt6.QtWidgets import QPushButton
    from tools.shell import settings as S

    for name in ("AppearanceDialog", "PerformanceDialog",
                 "PrepressDialog", "GeneralDialog"):
        dlg = getattr(S, name)()
        try:
            dlg.show(); _app.processEvents()
            defaults = [b.text().strip() for b in dlg.findChildren(QPushButton)
                        if b.isDefault()]
            assert defaults == ["Speichern"], \
                f"{name}: Enter would press {defaults}, not Save"
            # Cancel keeps its own Enter, so tabbing to it and pressing Enter
            # still means cancel rather than save.
            cancel = [b for b in dlg.findChildren(QPushButton)
                      if b.text().strip() == "Abbrechen"]
            assert cancel and cancel[0].autoDefault(), \
                f"{name}: a focused Cancel would save instead of cancelling"
        finally:
            dlg.close(); dlg.deleteLater(); _app.processEvents()
    return "all four settings dialogs save on Enter"


def test_a_decrypted_copy_is_private_and_does_not_outlive_its_tab():
    """Unlocking a password-protected file writes the document without its
    protection into the temp directory.

    That copy was created with whatever the umask allowed — 0644 here — in a
    directory every account on the machine can read, and nothing ever deleted
    it: 37 of them had accumulated on this machine. A customer hands over a
    protected file, and a password-free copy of it stays on the counter's
    shared computer for good. It is written owner-only now, and goes when the
    tab closes or the application quits.
    """
    import glob, stat
    import pikepdf
    import tools.pdf_access as PA

    src = os.path.join(_TMP, "protected_job.pdf")
    doc = pikepdf.new(); doc.add_blank_page(page_size=(595, 842))
    doc.save(src, encryption=pikepdf.Encryption(user="hunter2", owner="hunter2"))
    assert PA.is_locked(src), "fixture is not actually locked"

    dest = PA.unlock_to_temp(src, "hunter2")
    try:
        mode = stat.S_IMODE(os.stat(dest).st_mode)
        assert not mode & (stat.S_IRGRP | stat.S_IROTH), (
            f"the decrypted copy is readable by other accounts: {oct(mode)}")
        assert dest in PA._UNLOCKED_COPIES, "the copy is not tracked for cleanup"
        # It really is decrypted — this is what makes leaving it behind matter.
        with pikepdf.open(dest) as opened:
            assert len(opened.pages) == 1
    finally:
        PA.discard_unlocked_copy(dest)
    assert not os.path.exists(dest), "the decrypted copy outlived its tab"

    # Quitting takes any that are still open.
    again = PA.unlock_to_temp(src, "hunter2")
    PA.discard_all_unlocked_copies()
    assert not os.path.exists(again), "quitting left a decrypted copy behind"
    assert not PA._UNLOCKED_COPIES

    # And a run that crashed leaves some for the next start to clear.
    os.makedirs(PA.unlocked_dir(), exist_ok=True)
    import subprocess
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    orphan = os.path.join(PA.unlocked_dir(), f"unlocked_p{child.pid}_crash.pdf")
    with open(orphan, "wb") as f:
        f.write(b"%PDF-1.4\n")
    PA.sweep_orphan_unlocked_copies()
    assert not os.path.exists(orphan), \
        "a decrypted copy from a crashed run survived the startup sweep"
    return "owner-only, and gone by the time the tab is"


def test_a_form_tool_keeps_the_page_on_screen():
    """Picking a tool used to replace the document with the form.

    Most tools are a few settings. The page they apply to is the ordinary
    single-page viewer, and the settings are a column beside it. Crop/Scale
    and its N-Up section draw the output sheet in the main area. Graustufen
    uses that area for its grid.

    The page manager remembers which tool was open. That index is the nav
    index: a column tool is never the stage, so reading the stage would say
    "viewer" and the column would not come back.
    """
    from tools.panels.page_numbers import PageNumbersPanel
    from tools.panels.crop_resize import CropResizePanel
    from tools.panels.grayscale import GrayscalePanel

    win = MAIN.MainWindow()
    try:
        win.resize(1280, 760)
        win.show()
        _app.processEvents()
        win.viewer.open_file(FX["normal"])
        assert _wait_for(lambda: win.viewer.tabs.count() == 1), \
            "document tab did not open"

        def at(cls):
            for i, panel in enumerate(win._by_nav):
                if isinstance(panel, cls):
                    return i
            raise AssertionError(cls.__name__)

        pages = at(PageNumbersPanel)
        win._switch(pages)
        _app.processEvents()
        assert AppState.get().preview_overlay is not None, \
            "the page-number column did not preview its output"
        tab = win.viewer.tabs.currentWidget()
        assert win.viewer.isVisible() and win.viewer.tabs.pages.isVisible()
        assert win._stage.currentWidget() is win._document_area
        assert tab._stack.currentWidget() is tab.single, "the tool hid the page"
        assert win._tool_column.isVisible()
        column = win._by_nav[pages]
        # The tool takes the list's place, and its arrow brings the list back.
        assert not win._sidebar.isVisible()
        assert column.back_btn.isVisible()
        column.back_btn.click()
        _app.processEvents()
        assert win._sidebar.isVisible() and not win._tool_column.isVisible()
        win._switch(pages)
        _app.processEvents()
        # Match the split-view tools at 400 px. This column used to open at 460.
        assert column.width() == 400, column.width()
        assert win.viewer.width() > column.width(), (
            win.viewer.width(), column.width())
        assert not getattr(column, "_tool_splitter", None)
        # The labels are 220 wide. A column that only honours its 340 minimum
        # clips the fields and the run button, and grows a horizontal scrollbar
        # to reach them.
        assert column._tool_scroll.horizontalScrollBar().maximum() == 0, \
            "the options are wider than the column"
        btn = column.run_btn
        assert btn.isVisible() and column.rect().contains(
            btn.mapTo(column, btn.rect().bottomRight())), \
            "the run button is outside the column"

        for cls in (CropResizePanel, ImposePanel, GrayscalePanel):
            win._switch(at(cls))
            _app.processEvents()
            assert AppState.get().preview_overlay is None, \
                "the page-number stamp leaked into another tool preview"
            panel = win._by_nav[at(cls)]
            assert win._stage.currentWidget() is panel, cls.__name__
            assert not win._tool_column.isVisible(), cls.__name__
            assert not win._sidebar.isVisible(), cls.__name__
            assert panel.back_btn.isVisible() == (cls is not CropResizePanel), cls.__name__
            assert win.viewer._top_bar.isVisible() and win.viewer.tabs.tabBar().isVisible()
            assert not win.viewer.tabs.pages.isVisible()
            assert panel._tool_splitter is not None
            assert panel._tool_splitter.sizes()[0] == column.width(), (
                cls.__name__, panel._tool_splitter.sizes()[0], column.width())

        assert all(btn.text() != "N-Up Layout" for _, btn in win._btns)
        win._switch(at(CropResizePanel))
        combined = win._by_nav[at(CropResizePanel)]
        pane = combined._pane
        off = combined.nup.tag.text()
        combined.nup.button.click()
        assert combined.nup.body.isVisible() and combined._pane is pane
        assert win.viewer.active_tool_preview is pane
        assert combined._showing_nup_sheet() and combined.nup.tag.text() != off
        combined.cols.setValue(3)
        combined.trim.button.click()
        assert combined.nup.body.isVisible() and combined.trim.body.isVisible()
        combined.nup.button.click()
        assert not combined.nup.body.isVisible()
        assert not combined._showing_nup_sheet() and combined.nup.tag.text() == off
        combined.nup.button.click()
        assert combined._showing_nup_sheet() and combined.cols.value() == 3

        # Back to the column, into the page manager, and out again.
        win._switch(pages)
        _app.processEvents()
        win.viewer._toggle_manage()
        _app.processEvents()
        assert not win._tool_column.isVisible()
        assert win._stage.currentWidget() is win._document_area
        assert tab._stack.currentWidget() is not tab.single
        win.viewer._toggle_manage()
        assert _wait_for(lambda: win._tool_column.isVisible()
                         and tab._stack.currentWidget() is tab.single), \
            "the tool column did not return"
        assert win._nav_index == pages, win._nav_index
        assert win._tool_column.isVisible()
        assert tab._stack.currentWidget() is tab.single
        assert win.viewer.width() > 400
    finally:
        win.deleteLater()
        _app.processEvents()


def test_full_width_workspace_toolbar_switches_views():
    from unittest.mock import patch
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QPushButton
    from tools.panels._shared import MM_TO_PT

    win = MAIN.MainWindow()
    try:
        win.show()
        viewer = win.viewer
        viewer.open_file(FX["normal"])
        tab = viewer.tabs.currentWidget()
        strip = viewer.tabs.tabBar().parentWidget()
        assert viewer._top_bar.findChild(QPushButton, "workspacePencil") is None
        assert viewer._print_btn.isEnabled()
        pen = tab.single._navigation.pen
        assert pen.isEnabled() and pen.isVisible()
        assert pen.mapTo(win, pen.rect().center()).x() > win.width() - 50

        def check_full_width():
            _app.processEvents()
            for bar in (viewer._top_bar, strip):
                assert bar.isVisible()
                assert bar.mapTo(win, bar.rect().topLeft()).x() == 0
                assert bar.width() == win.width()

        check_full_width()
        viewer._manage_btn.click()
        check_full_width()
        assert tab.in_manage_mode() and viewer._manage_btn.isChecked()
        assert not pen.isVisible()
        viewer._layout_btn.click()
        check_full_width()
        tool = win._by_nav[win._layout_index]
        assert isinstance(tool, CropResizePanel)
        assert win._stage.currentWidget() is tool and not win._sidebar.isVisible()
        assert viewer._layout_btn.isChecked() and not viewer._manage_btn.isChecked()
        with patch.object(tab, "_print") as print_document:
            viewer._print_btn.click()
            print_document.assert_called_once_with()
        assert _wait_for(lambda: tool._pane._ruler_top._px_per_mm > 0)
        pane = tool._pane
        assert abs(pane._ruler_top._px_per_mm * pane.sheet_size_pt[0]
                   / MM_TO_PT - pane.label.pixmap().width()) < 0.1
        QTest.keyClick(pane, Qt.Key.Key_R, Qt.KeyboardModifier.ControlModifier)
        assert not pane._ruler_top.isVisible()
        QTest.keyClick(pane, Qt.Key.Key_R, Qt.KeyboardModifier.ControlModifier)
        assert pane._ruler_top.isVisible()
        viewer._manage_btn.click()
        assert tab.in_manage_mode() and viewer._manage_btn.isChecked()
        viewer._manage_btn.click()
        assert viewer._layout_btn.isChecked() and win._stage.currentWidget() is tool
        viewer._preview_btn.click()
        check_full_width()
        assert viewer._preview_btn.isChecked() and win._sidebar.isVisible()
        assert tab.single.isVisible()
    finally:
        win.close()
        win.deleteLater()
        _app.processEvents()


def test_document_tab_plus_opens_files_and_follows_the_last_tab():
    from unittest.mock import patch
    from PyQt6.QtGui import QColor
    from PyQt6.QtWidgets import QFileDialog, QTabBar
    from tools.theme import shell_colours

    win = MAIN.MainWindow()
    try:
        win.show()
        tabs = win.viewer.tabs
        bar = tabs.tabBar()
        plus = tabs._open_button
        strip = bar.parentWidget()

        def check_plus_position():
            _app.processEvents()
            last = tabs.count() - 1
            assert bar.x() + bar.tabRect(last).right() < plus.x()
            close = bar.tabButton(last, QTabBar.ButtonPosition.RightSide)
            assert close.isVisible() and bar.x() + close.geometry().right() < plus.x()
            assert plus.x() - bar.geometry().right() <= 6

        _app.processEvents()
        assert plus.isVisible() and plus.property("emptyStrip")
        assert plus.x() == strip.contentsRect().left()
        for theme in ("light", "dark"):
            MAIN.apply_theme_globally(theme)
            _app.processEvents()
            accent = QColor(shell_colours(theme)["ACC_PRESSED"])
            assert plus.grab().toImage().pixelColor(5, 7) == accent

        with patch.object(QFileDialog, "getOpenFileName", side_effect=[
                (FX["normal"], ""), (FX["single"], ""), ("", "")]) as dialog:
            plus.click()
            assert tabs.count() == 1 and not plus.property("emptyStrip")
            check_plus_position()
            assert plus.grab().toImage().pixelColor(5, 7) != accent
            first_x = plus.x()

            plus.click()
            assert tabs.count() == 2
            check_plus_position()
            assert plus.x() > first_x
            first = tabs.widget(0)
            bar.moveTab(0, 1)
            assert tabs.widget(1) is first
            check_plus_position()
            plus.click()
            assert dialog.call_count == 3 and tabs.count() == 2

        bar.tabCloseRequested.emit(1)
        check_plus_position()
        assert plus.x() == first_x
        bar.tabCloseRequested.emit(0)
        _app.processEvents()
        assert plus.isVisible() and plus.property("emptyStrip")
        assert plus.x() == strip.contentsRect().left()
    finally:
        win.close()
        win.deleteLater()
        _app.processEvents()


def test_existing_status_bar_centers_filename_without_moving_page_details():
    import shutil
    from PyQt6.QtCore import Qt

    AppState.get().open_pdf("")
    win = MAIN.MainWindow()
    try:
        win.show()
        win.viewer.open_file(FX["normal"])
        win.viewer.open_file(FX["single"])
        _app.processEvents()
        tabs = win.viewer.tabs
        current = tabs.currentWidget()
        status = current.single._info_bar
        assert status.file_label.text() == os.path.basename(FX["single"])
        assert status.file_label.isVisible() and status.file_label.width() > 0
        assert status.file_label.alignment() == Qt.AlignmentFlag.AlignCenter
        assert current.single._size_lbl.x() < current.single._color_lbl.x()
        assert current.single._color_lbl.x() < status.file_label.x()

        tabs.setCurrentIndex(0)
        current = tabs.currentWidget()
        assert current.single._info_bar.file_label.text() == os.path.basename(FX["normal"])
        assert current._manage_status.file_label.text() == os.path.basename(FX["normal"])
        tabs.tabBar().moveTab(0, 1)
        assert tabs.currentWidget().single._info_bar.file_label.text() == os.path.basename(
            tabs.currentWidget().pdf_path)

        renamed = os.path.join(_TMP, "a_very_long_customer_filename_with_the_full_extension.pdf")
        shutil.copyfile(FX["normal"], renamed)
        current = tabs.currentWidget()
        win.viewer._retarget_tab(current, renamed)
        status = current.single._info_bar
        assert status.file_label.text() == os.path.basename(renamed)
        assert status.file_label.toolTip() == os.path.basename(renamed)

        win.viewer._close_tab(tabs.currentIndex())
        current = tabs.currentWidget()
        assert current.single._info_bar.file_label.text() == os.path.basename(FX["single"])
        win.viewer._close_tab(tabs.currentIndex())
        assert status.file_label.text() == ""
    finally:
        win.close()
        win.deleteLater()
        _app.processEvents()


def test_document_tabs_stay_in_place_and_switch_documents_inside_a_tool():
    from tools.panels.crop_resize import CropResizePanel

    win = MAIN.MainWindow()
    try:
        win.show()
        win.viewer.open_file(FX["normal"])
        win.viewer.open_file(FX["single"])
        tabs = win.viewer.tabs
        bar = tabs.tabBar()
        first, second = tabs.widget(0), tabs.widget(1)
        _app.processEvents()
        strip_origin = bar.mapTo(win, bar.rect().topLeft())
        tool = next(i for i, panel in enumerate(win._by_nav)
                    if isinstance(panel, CropResizePanel))
        win._switch(tool)
        _app.processEvents()
        assert bar.isVisible() and bar.mapTo(win, bar.rect().topLeft()) == strip_origin
        bar.setCurrentIndex(0)
        assert tabs.currentWidget() is tabs.pages.currentWidget() is first
        assert AppState.get().page_model is first.model
        assert win._nav_index == tool
        bar.moveTab(1, 0)
        assert tabs.widget(0) is second
        assert tabs.currentIndex() == 1
        assert tabs.currentWidget() is tabs.pages.currentWidget() is first
        bar.tabCloseRequested.emit(1)
        assert tabs.currentWidget() is second
        assert AppState.get().page_model is second.model
        assert win._nav_index == tool
        bar.tabCloseRequested.emit(0)
        assert tabs.currentWidget() is None
        assert not AppState.get().has_pdf()
    finally:
        win.close()
        win.deleteLater()
        _app.processEvents()


def test_output_sheet_shortcuts_fit_and_show_physical_size():
    """Zoom keys must act on the visible N-Up/Crop sheet, not the hidden viewer."""
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from tools.render.region import page_size_pt
    from tools.viewer.navigation import physical_dpi

    win = MAIN.MainWindow()
    try:
        win.resize(1280, 760)
        win.show()
        _app.processEvents()
        win.viewer.open_file(FX["normal"])
        assert _wait_for(lambda: win.viewer.tabs.count() == 1)
        viewer = win.viewer.tabs.currentWidget().single
        original_zoom = viewer._zoom
        dpi = physical_dpi(win)
        assert dpi is not None

        for cls, grid in ((CropResizePanel, True), (CropResizePanel, False), (ImposePanel, False)):
            index = next(i for i, panel in enumerate(win._by_nav)
                         if isinstance(panel, cls))
            win._switch(index)
            panel = win._by_nav[index]
            pane = panel._pane
            if cls is CropResizePanel:
                panel.nup.button.setChecked(grid)
            assert _wait_for(lambda: pane.label.pixmap() is not None)
            if grid:
                source_size = page_size_pt(FX["normal"], 0)
                sheet_w = panel._nup_settings().sheet_size(*source_size)[0]
            elif cls is ImposePanel:
                assert _wait_for(lambda: bool(panel._sizes))
                sheet_w = max(panel._sizes, key=lambda wh: wh[0] * wh[1])[0] * 2
            else:
                sheet_w = page_size_pt(FX["normal"], 0)[0]

            QTest.keyClick(pane.label, Qt.Key.Key_1,
                           Qt.KeyboardModifier.ControlModifier)
            assert pane._physical_size_mode and pane.navigation.zoom.text() == "100%"
            expected = int(sheet_w * dpi / 72.0)
            assert abs(pane.label.pixmap().width() - expected) <= 2, cls.__name__
            assert viewer._zoom == original_zoom, "the hidden viewer zoomed"

            old_width = pane.label.width()
            old_zoom = pane.zoom
            win.resize(win.width() - 80, win.height() - 40)
            assert _wait_for(lambda: pane.label.width() != old_width
                             and pane.zoom != old_zoom)
            assert abs(pane.label.pixmap().width() - expected) <= 2, (
                cls.__name__, "physical size changed with the window")

            QTest.keyClick(pane.label, Qt.Key.Key_0,
                           Qt.KeyboardModifier.ControlModifier)
            assert not pane._physical_size_mode and pane.zoom == 1.0
            assert pane.label.pixmap().width() <= pane.label.width(), cls.__name__
            assert viewer._zoom == original_zoom
    finally:
        win.close()
        win.deleteLater()
        _app.processEvents()
