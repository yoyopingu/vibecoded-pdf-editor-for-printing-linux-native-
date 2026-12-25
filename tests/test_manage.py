"""
Manage.
"""
import os
from pypdf import PdfReader
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
from tools.app_state import AppState
import pypdfium2 as pdfium
import tools.app as MAIN
from tests.support import FX, _TMP, _app, _open, _page_labels, _settle, _spin, _wait_for


def _pdfium_dims(path, index=0):
    from tools.render.document_cache import PDFIUM_LOCK

    # Earlier manager tests can still have thumbnail renders in flight.
    with PDFIUM_LOCK, pdfium.PdfDocument(path) as doc:
        page = doc[index]
        try:
            return page.get_width(), page.get_height()
        finally:
            page.close()


def test_rotation_reaches_the_tools():
    """A page turned in "Seiten verwalten" has to be turned for the tools too.
    The tool preview may follow the in-memory model directly or use a flattened
    view, but either way its geometry has to include the page-manager turn."""
    from tools._base import ensure_view_snapshot
    from tools.panels.crop_resize import CropResizePanel
    tab, panel = _manage(3, "rot_tools.pdf")
    st = AppState.get()
    w0, h0 = _pdfium_dims(st.current_pdf)
    assert h0 > w0, "fixture should start portrait"

    panel.grid.rotate_selected(0)          # no-op: identity view, no rewrite
    assert ensure_view_snapshot(st.current_pdf) == st.current_pdf

    tab.model.selected = {tab.model.order[0]}
    panel.grid.rotate_selected(90)
    flat = ensure_view_snapshot(st.current_pdf)
    assert flat != st.current_pdf, "rotation did not produce a flattened view"
    assert PdfReader(flat, strict=False).pages[0].get("/Rotate") == 90
    w1, h1 = _pdfium_dims(flat)
    assert (round(w1), round(h1)) == (round(h0), round(w0)), \
        f"rotated page measures {w1:.0f}x{h1:.0f}, expected {h0:.0f}x{w0:.0f}"

    # Geometry may already be cached, and Crop reads a cold page in a job.
    # Check the actual boxes and the source each preview used, including after
    # a rotation when the file on disk still has the original orientation.
    crop = CropResizePanel()
    crop._crop_format.set_format("A5  (148x210mm)")
    crop._crop_format.landscape.setChecked(True)
    pm, info = crop._render_preview(400, 500, 1.0)
    assert pm is not None
    assert "MediaBox 297 × 210 mm" in info, info
    assert "CropBox 297 × 210 mm" in info, info
    assert "BleedBox 210 × 148 mm" in info, info


    assert crop._preview_source(st.current_pdf, 0) == (st.current_pdf, 0, 90), \
        "crop preview missed the page-manager rotation"
    from tools.render.caches import cached_screen_page
    image, _ = cached_screen_page(st.current_pdf, 0, 90, 1)
    assert image is not None and image.width() > image.height(), \
        "crop preview drew the source page before its rotation"

    crop.nup.button.setChecked(True)
    displayed = []
    crop._grid_image = lambda source, size, *_: displayed.append((source, size))
    crop._render_preview(400, 500, 1.0)
    assert ((st.current_pdf, 0, 90), (w1, h1)) in displayed, \
        "N-Up preview measured the unrotated file"



def test_snapshot_failure_never_falls_back_to_the_unedited_file():
    import tempfile
    from unittest.mock import patch
    import tools._base as base
    from pypdf import PdfWriter

    tab, _panel = _manage(3, "snapshot_failure.pdf")
    st = AppState.get()
    tab.model.order.reverse()

    def failed_write(_writer, stream):
        stream.write(b"partial PDF")
        raise OSError("disk full")

    original_close = PdfWriter.close
    closed = []
    def close(writer):
        closed.append(writer)
        original_close(writer)

    with tempfile.TemporaryDirectory() as folder:
        with patch.object(base, "snapshot_dir", return_value=folder), \
             patch.object(PdfWriter, "write", failed_write), \
             patch.object(PdfWriter, "close", close):
            try:
                base.ensure_view_snapshot(st.current_pdf)
            except RuntimeError as exc:
                assert "disk full" in str(exc)
            else:
                raise AssertionError("the unedited source was returned after a failed snapshot")
        assert os.listdir(folder) == [], "the partial snapshot was left behind"
        assert len(closed) == 1, "the failed snapshot retained its writer"
    with patch.object(base, "_model_signature", side_effect=ValueError("invalid model")):
        try:
            base.ensure_view_snapshot(st.current_pdf)
        except RuntimeError as exc:
            assert "invalid model" in str(exc)
        else:
            raise AssertionError("an invalid model was silently ignored")
    tab.model.order.clear()
    try:
        base.ensure_view_snapshot(st.current_pdf)
    except ValueError:
        pass
    else:
        raise AssertionError("an empty view was replaced by the original pages")


def test_failed_partial_snapshot_removal_is_retried():
    import tempfile
    from unittest.mock import patch
    import tools._base as base
    import tools.source_lifetime as lifetime
    from pypdf import PdfWriter

    tab, _panel = _manage(3, "snapshot_partial_cleanup.pdf")
    tab.model.order.reverse()

    def failed_write(_writer, stream):
        stream.write(b"partial customer document")
        raise OSError("disk full")

    with tempfile.TemporaryDirectory() as folder:
        try:
            with patch.object(base, "snapshot_dir", return_value=folder), \
                    patch.object(PdfWriter, "write", failed_write), \
                    patch("os.remove", side_effect=PermissionError("busy")):
                try:
                    base.ensure_view_snapshot(AppState.get().current_pdf)
                except RuntimeError:
                    pass
                else:
                    raise AssertionError("failed write was accepted")
            partial = os.path.join(folder, os.listdir(folder)[0])
            assert partial in lifetime._PENDING_SNAPSHOTS
            base.discard_all_snapshots()
            assert not os.path.exists(partial)
            assert partial not in lifetime._PENDING_SNAPSHOTS
        finally:
            base.discard_all_snapshots()


def test_stale_view_page_cannot_be_saved_snapshotted_or_moved():
    from tools._base import ensure_view_snapshot

    tab, panel = _manage(2, "stale_view_source.pdf")
    source = tab.pdf_path
    with open(source, "rb") as stream:
        original = stream.read()
    uid = tab.model.order[-1]
    tab.model.src[uid] = 99
    tab.model.selected = set(tab.model.order)
    try:
        for operation in (lambda: tab.save_to(source),
                          lambda: ensure_view_snapshot(source),
                          panel._write_selection_to_temp):
            try:
                operation()
            except (ValueError, RuntimeError):
                pass
            else:
                raise AssertionError("a stale page was silently omitted")
        with open(source, "rb") as stream:
            assert stream.read() == original
        assert uid in tab.model.order and uid in tab.model.selected
    finally:
        tab.close()
        tab.deleteLater()
        _app.processEvents()


def test_snapshot_tracks_source_revisions_and_rejects_changes_during_write():
    import tempfile
    from unittest.mock import patch
    from pypdf import PdfWriter
    import tools._base as base

    tab, _panel = _manage(2, "snapshot_revision.pdf")
    model = tab.model
    model.order.reverse()
    src = tab.pdf_path

    def write_labels(path, labels):
        candidate = path + ".new"
        c = canvas.Canvas(candidate, pagesize=A4)
        for label in labels:
            c.drawString(100, 400, label)
            c.showPage()
        c.save()
        os.replace(candidate, path)

    first = base.ensure_view_snapshot(src)
    assert _page_labels(first) == ["P2", "P1"]
    write_labels(src, ["P3", "P4"])
    second = base.ensure_view_snapshot(src)
    assert second != first and _page_labels(second) == ["P4", "P3"]

    foreign = os.path.join(_TMP, "snapshot_revision_foreign.pdf")
    write_labels(foreign, ["P5"])
    model.foreign_src[model.order[0]] = (foreign, 0)
    third = base.ensure_view_snapshot(src)
    assert _page_labels(third) == ["P5", "P3"]
    write_labels(foreign, ["P6"])
    fourth = base.ensure_view_snapshot(src)
    assert fourth != third and _page_labels(fourth) == ["P6", "P3"]

    original_write = PdfWriter.write
    def change_source(writer, stream):
        result = original_write(writer, stream)
        write_labels(foreign, ["P7"])
        return result

    model.rotations[model.order[0]] = 90
    with tempfile.TemporaryDirectory() as folder:
        with patch.object(base, "snapshot_dir", return_value=folder), \
             patch.object(PdfWriter, "write", change_source):
            try:
                base.ensure_view_snapshot(src)
            except RuntimeError as exc:
                assert "geändert" in str(exc)
            else:
                raise AssertionError("a source changed during snapshot assembly")
        assert os.listdir(folder) == []
    os.remove(foreign)
    try:
        base.ensure_view_snapshot(src)
    except RuntimeError:
        pass
    else:
        raise AssertionError("a missing source was hidden by a cached snapshot")


def test_snapshot_lives_until_all_background_readers_finish():
    import threading
    from tools._base import BasePanel
    from tools.source_lifetime import _lease_snapshots, _release_snapshots
    import tools._base as base

    class Panel(BasePanel):
        def build_ui(self, layout):
            pass

    tab, _manager = _manage(3, "snapshot_leases.pdf")
    tab.model.order.reverse()
    src = tab.pdf_path
    snapshot = base.ensure_view_snapshot(src)
    second_lease = _lease_snapshots((snapshot,))
    started, release = threading.Event(), threading.Event()
    values = []
    panel = Panel()

    def work(_report):
        started.set()
        release.wait(5)
        return _page_labels(snapshot)

    try:
        panel.run_async(work, on_done=values.append, source_paths=(snapshot,))
        job = panel._async_job
        assert started.wait(2)
        tab.model.order.reverse()
        tab.model.rotations[tab.model.order[0]] = 90
        replacement = base.ensure_view_snapshot(src)
        assert replacement != snapshot and os.path.exists(snapshot)
        base.discard_snapshots_for(src)
        assert not os.path.exists(replacement) and os.path.exists(snapshot)
        base.sweep_orphan_snapshots()
        assert os.path.exists(snapshot), "orphan sweep removed a leased snapshot"
        _release_snapshots(second_lease)
        second_lease = ()
        assert os.path.exists(snapshot), "one reader removed another reader's input"
        release.set()
        for _ in range(500):
            _spin(2)
            if job.is_finished:
                break
        _spin(20)
        assert values == [["P3", "P2", "P1"]]
        assert not os.path.exists(snapshot), "retired snapshot outlived its final reader"
    finally:
        release.set()
        _release_snapshots(second_lease)
        panel.deleteLater(); _app.processEvents()
        base.discard_snapshots_for(src)


def test_cancelled_queued_job_releases_snapshot_without_gui_events():
    from tools.jobs import Job
    import tools._base as base

    tab, _panel = _manage(2, "snapshot_queued_cancel.pdf")
    tab.model.order.reverse()
    snapshot = base.ensure_view_snapshot(tab.pdf_path)
    from tools.source_lifetime import _lease_snapshots, _release_snapshots
    leases = _lease_snapshots((snapshot,))
    job = Job(lambda _job: (_ for _ in ()).throw(AssertionError("cancelled job ran")),
              on_cleanup=lambda: _release_snapshots(leases))
    base.discard_snapshots_for(tab.pdf_path)
    assert os.path.isfile(snapshot)
    job.cancel()
    job.run()
    assert job.is_finished and not os.path.exists(snapshot)


def test_snapshot_lease_is_released_if_job_submission_fails():
    from unittest.mock import patch
    from tools._base import BasePanel
    import tools._base as base

    class Panel(BasePanel):
        def build_ui(self, layout):
            pass

    tab, _manager = _manage(2, "snapshot_submission_failure.pdf")
    tab.model.order.reverse()
    snapshot = base.ensure_view_snapshot(tab.pdf_path)
    panel = Panel()
    try:
        with patch("tools.jobs.submit", side_effect=RuntimeError("pool failed")):
            try:
                panel.run_async(lambda _report: None, on_done=lambda _value: None,
                                source_paths=(snapshot,))
            except RuntimeError:
                pass
            else:
                raise AssertionError("job submission should have failed")
        base.discard_snapshots_for(tab.pdf_path)
        assert not os.path.exists(snapshot), "failed submission leaked a snapshot lease"
    finally:
        base.discard_snapshots_for(tab.pdf_path)
        panel.deleteLater(); _app.processEvents()


def test_compression_job_keeps_its_view_during_tab_cleanup():
    import threading
    from unittest.mock import patch
    from tools.panels.compress import CompressPanel
    import tools._base as base

    tab, _manager = _manage(3, "snapshot_compress_job.pdf")
    tab.model.order.reverse()
    started, release = threading.Event(), threading.Event()
    pages = []
    panel = CompressPanel()
    panel.save_pdf = lambda *_: os.path.join(_TMP, "snapshot_compress_out.pdf")
    panel.open_result = lambda *_: None

    def compress(src, out, _setting, _use_gs, _report):
        started.set()
        release.wait(5)
        pages.extend(_page_labels(src))
        return out, 1, 1

    try:
        with patch("tools.panels.compress._compress", side_effect=compress):
            panel._run_action()
            job = panel._async_job
            assert started.wait(2)
            base.discard_snapshots_for(tab.pdf_path)
            release.set()
            for _ in range(500):
                _spin(2)
                if job.is_finished:
                    break
            _spin(20)
            assert job.is_finished and pages == ["P3", "P2", "P1"]
    finally:
        release.set()
        panel.deleteLater(); _app.processEvents()
        base.discard_snapshots_for(tab.pdf_path)


def test_rotation_reaches_the_preview():
    """The single-page view turns the bitmap but used to keep the page's original
    width and height, so a rotated page was fitted into a portrait box, measured
    as portrait in the "Masse" readout, and drawn smaller than it should be."""
    from tools.viewer.panel import PageViewerPanel
    vp = PageViewerPanel(); vp.resize(1000, 700); vp.show()
    vp.open_file(FX["normal"])
    _spin(60, 0.01)
    tab = vp.tabs.currentWidget()
    sv  = tab.single
    _settle(vp, lambda: sv._page_w_pt > 0, tries=200)
    portrait = (sv._page_w_pt, sv._page_h_pt)
    assert portrait[1] > portrait[0], "fixture should start portrait"
    area_before = sv._last_pm.width() * sv._last_pm.height()

    tab._build_manage_once()
    tab.model.selected = {tab.model.order[0]}
    tab._manage_panel.grid.rotate_selected(90)
    sv._current = 0
    sv._render()
    # Wait for the render, not for the dimensions: those are now corrected as
    # soon as the rotation is seen, before anything has been re-rendered.
    assert _settle(vp, lambda: sv._render_task is None
                   and not getattr(sv, "_showing_provisional", False)
                   and sv._page_w_pt > portrait[0], tries=250), \
        "the preview never picked up the rotation"
    assert (round(sv._page_w_pt), round(sv._page_h_pt)) == \
           (round(portrait[1]), round(portrait[0])), \
        f"preview reports {sv._page_w_pt:.0f}x{sv._page_h_pt:.0f}, expected the swap"
    pm = sv._last_pm
    assert pm.width() > pm.height(), "the rendered page is not landscape"
    # fitted to the same window, so it should not have shrunk
    assert pm.width() * pm.height() > area_before * 0.9, \
        "the rotated page was fitted into the old portrait box"
    vp.deleteLater()


def test_char_boxes_follow_a_rotated_page():
    """Text rectangles are measured before the bitmap is turned; if they do not
    turn with it, selecting text on a rotated page highlights the wrong place."""
    from tools.render.region import _rotate_char_boxes
    W, H = 400.0, 800.0
    box = [("a", 10.0, 20.0, 30.0, 50.0)]      # near the top-left
    assert _rotate_char_boxes(box, 0, W, H) == box
    (_, x0, y0, x1, y1) = _rotate_char_boxes(box, 90, W, H)[0]
    assert (x0, y0, x1, y1) == (H - 50.0, 10.0, H - 20.0, 30.0)
    assert 0 <= x0 < x1 <= H and 0 <= y0 < y1 <= W, "90° box left the image"
    (_, x0, y0, x1, y1) = _rotate_char_boxes(box, 180, W, H)[0]
    assert (x0, y0, x1, y1) == (W - 30.0, H - 50.0, W - 10.0, H - 20.0)
    (_, x0, y0, x1, y1) = _rotate_char_boxes(box, 270, W, H)[0]
    assert (x0, y0, x1, y1) == (20.0, W - 30.0, 50.0, W - 10.0)
    assert 0 <= x0 < x1 <= H and 0 <= y0 < y1 <= W, "270° box left the image"


def _manage(n_pages=6, name="mgr.pdf"):
    """A PdfTab with its page manager built, wired into AppState."""
    from tools.viewer.tab import PdfTab
    src = os.path.join(_TMP, name)
    c = canvas.Canvas(src, pagesize=A4)
    for i in range(n_pages):
        c.setFont("Helvetica", 80); c.drawCentredString(300, 400, f"P{i+1}"); c.showPage()
    c.save()
    tab = PdfTab(src)
    st = AppState.get(); st.open_pdf(tab.pdf_path); st.page_model = tab.model
    tab._build_manage_once()
    return tab, tab._manage_panel


def test_tab_load_closes_reader_and_reports_locked_pdf():
    from contextlib import closing
    from types import SimpleNamespace
    from unittest.mock import patch
    from pypdf import PdfReader, PdfWriter
    from tools.viewer.tab import PdfTab

    path = os.path.join(_TMP, "tab_locked.pdf")
    with closing(PdfWriter()) as writer:
        writer.add_blank_page(width=100, height=100)
        writer.encrypt("secret")
        with open(path, "wb") as output:
            writer.write(output)
    closed = []
    original_close = PdfReader.close

    def close(reader):
        closed.append(reader)
        original_close(reader)

    with patch.object(PdfReader, "close", close):
        try:
            PdfTab._load(SimpleNamespace(pdf_path=path))
        except RuntimeError as error:
            assert "passwort" in str(error).lower()
        else:
            raise AssertionError("locked PDF was opened")
    assert len(closed) == 1


def test_file_drop_list_move_down_without_current_item_is_a_noop():
    from tools._base import FileDropList

    widget = FileDropList()
    try:
        widget.add_files(["first.pdf", "second.pdf"])
        widget.setCurrentRow(-1)
        widget.move_down()
        assert widget.get_paths() == ["first.pdf", "second.pdf"]
    finally:
        widget.deleteLater()


def test_tool_outputs_use_private_temporary_directory():
    import tempfile
    from unittest.mock import patch
    from tools._base import BasePanel

    with tempfile.TemporaryDirectory(dir=_TMP) as root:
        output_dir = os.path.join(root, "private-output")
        with patch("tools.temp_ownership.private_temp_dir", return_value=output_dir):
            first = BasePanel.save_pdf(None)
            second = BasePanel.save_pdf(None)
            folder = BasePanel.save_dir(None)
            assert os.path.dirname(first) == output_dir
            assert first != second
            assert os.path.dirname(folder) == output_dir
            if os.name == "posix":
                assert os.stat(output_dir).st_mode & 0o077 == 0
                os.chmod(output_dir, 0o755)
                try:
                    BasePanel.save_pdf(None)
                except OSError:
                    pass
                else:
                    raise AssertionError("accepted an accessible output directory")


def _answer_dialog(word):
    """Answer the copy/move QMessageBox by button text, without showing it."""
    from PyQt6.QtWidgets import QMessageBox
    def picked(self):
        for b in self.buttons():
            if word in b.text():
                return b
        return None
    QMessageBox.exec = lambda self: self.setResult(0)
    QMessageBox.clickedButton = picked


def test_extract_and_save_selection_only_write_files():
    """Saving selected pages must not turn the result into a new viewer tab."""
    from PyQt6.QtWidgets import QFileDialog

    tab, panel = _manage(4, "mgr_extract_only.pdf")
    # The exported order and rotation must be the unsaved page-manager view.
    uid_2, uid_4 = tab.model.order[1], tab.model.order[3]
    tab.model.order = [tab.model.order[0], uid_4, uid_2, tab.model.order[2]]
    tab.model.selected = {uid_2, uid_4}
    tab.model.rotations[uid_4] = 90
    original_order = list(tab.model.order)
    outputs = [os.path.join(_TMP, "extracted_only.pdf"),
               os.path.join(_TMP, "saved_selection_only.pdf")]
    chosen = iter(outputs)
    real_dialog = QFileDialog.getSaveFileName
    QFileDialog.getSaveFileName = staticmethod(
        lambda *args, **kwargs: (next(chosen), "PDF (*.pdf)"))
    state = AppState.get()
    real_open = state.open_result
    opened = []
    state.open_result = lambda *args: opened.append(args)
    try:
        for action, output in zip((panel._extract, panel._split_selection), outputs):
            action()
            assert os.path.isfile(output), f"{action.__name__} did not save a PDF"
            assert _page_labels(output) == ["P4", "P2"]
            assert PdfReader(output).pages[0].get("/Rotate") == 90
            assert tab.model.order == original_order
            assert tab.model.selected == {uid_2, uid_4}
        assert not opened, "saving selected pages also opened a new tab"
    finally:
        QFileDialog.getSaveFileName = real_dialog
        state.open_result = real_open


def test_selection_export_protects_sources_needed_only_by_undo_or_redo():
    from unittest.mock import patch
    from PyQt6.QtWidgets import QFileDialog

    tab, panel = _manage(2, "mgr_history_export.pdf")
    try:
        panel._insert_blank()
        blank = tab.model.order[-1]
        source, _ = tab.model.foreign_src[blank]
        with patch.object(QFileDialog, "getSaveFileName", return_value=(source, "")), \
                patch.object(tab, "save_to") as save:
            panel._undo()
            tab.model.selected = {tab.model.order[0]}
            panel._extract()
            save.assert_not_called()
            panel._redo()
            tab.model.selected = {blank}
            panel._delete()
            tab.model.selected = {tab.model.order[0]}
            panel._extract()
            save.assert_not_called()
            panel._undo()
            assert tab.model.foreign_src[blank] == (source, 0)
    finally:
        tab.cancel_render_work()
        tab.deleteLater()


def test_extract_preserves_source_and_existing_destination_on_failure():
    from PyQt6.QtWidgets import QFileDialog
    from pypdf import PdfWriter

    tab, panel = _manage(3, "mgr_extract_failure.pdf")
    panel.model.selected = {panel.model.order[0]}
    source = tab.pdf_path
    destination = os.path.join(_TMP, "extract_existing.pdf")
    with open(destination, "wb") as stream:
        stream.write(b"previous destination")
    real_dialog, real_write = QFileDialog.getSaveFileName, PdfWriter.write
    try:
        QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (source, ""))
        panel._extract()
        assert _page_labels(source) == ["P1", "P2", "P3"]
        QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (destination, ""))
        def fail_write(self, stream):
            stream.write(b"partial PDF")
            raise OSError("write failed")
        PdfWriter.write = fail_write
        panel._extract()
        with open(destination, "rb") as stream:
            assert stream.read() == b"previous destination"
    finally:
        QFileDialog.getSaveFileName, PdfWriter.write = real_dialog, real_write


def test_split_numbered_files_confirms_overwrite_and_uses_selected_view():
    import tempfile
    from PyQt6.QtWidgets import QMessageBox

    tab, panel = _manage(3, "mgr_numbered.pdf")
    uid = tab.model.order[2]
    tab.model.selected = {uid, tab.model.order[0]}
    tab.model.rotations[uid] = 90
    real_question = QMessageBox.question
    try:
        with tempfile.TemporaryDirectory(dir=_TMP) as folder:
            first = os.path.join(folder, 'mgr_numbered_seite001.pdf')
            second = os.path.join(folder, 'mgr_numbered_seite002.pdf')
            with open(first, 'wb') as stream:
                stream.write(b'existing')
            QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.StandardButton.No)
            panel._split_to_files(folder, 1, 'seite')
            assert open(first, 'rb').read() == b'existing'
            assert not os.path.exists(second)
            QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes)
            panel._split_to_files(folder, 1, 'seite')
            assert _wait_for(lambda: tab._export_job.is_finished)
            assert _wait_for(lambda: os.path.exists(second))
            assert _page_labels(first) == ['P1']
            assert _page_labels(second) == ['P3']
            assert PdfReader(second).pages[0].rotation == 90
    finally:
        QMessageBox.question = real_question
        tab.cancel_render_work()
        tab.deleteLater()
        _app.processEvents()


def test_manage_open_as_tab_copies_or_moves():
    """"Als neuen Tab oeffnen" asks whether the pages should stay. Moving them is
    what the removed "Nach Bereichen..." split was for, only driven by picking
    pages instead of typing ranges into a prompt."""
    from PyQt6.QtWidgets import QMessageBox
    from tools._base import ensure_view_snapshot
    tab, mp = _manage(6, "mgr_tab.pdf")
    opened = []
    tab.open_result_tab = lambda p, t="": opened.append(p) or object()
    real = (QMessageBox.exec, QMessageBox.clickedButton)
    try:
      _answer_dialog("Kopieren")
      mp.model.selected = {mp.model.order[1], mp.model.order[2]}
      mp._open_as_tab()
      assert _page_labels(opened[-1]) == ["P2", "P3"], _page_labels(opened[-1])
      assert len(mp.model.order) == 6, "copy must leave the document alone"

      _answer_dialog("Verschieben")
      mp.model.selected = {mp.model.order[0], mp.model.order[1]}
      mp._open_as_tab()
      assert _page_labels(opened[-1]) == ["P1", "P2"], _page_labels(opened[-1])
      assert len(mp.model.order) == 4, "move must remove them from the document"
      assert _page_labels(ensure_view_snapshot(AppState.get().current_pdf)) == \
        ["P3", "P4", "P5", "P6"]

      _answer_dialog("Abbrechen")          # matches nothing -> treated as cancel
      mp.model.selected = {mp.model.order[0]}
      n_before, n_opened = len(mp.model.order), len(opened)
      mp._open_as_tab()
      assert len(mp.model.order) == n_before and len(opened) == n_opened, \
        "cancelling must neither open a tab nor touch the pages"
    finally:
        QMessageBox.exec, QMessageBox.clickedButton = real


def test_manage_move_keeps_pages_when_result_tab_fails():
    from PyQt6.QtWidgets import QMessageBox
    tab, panel = _manage(3, "mgr_tab_failure.pdf")
    tab.model.selected = {tab.model.order[0]}
    before = list(tab.model.order)
    paths = []
    tab.open_result_tab = lambda path, title: paths.append(path)
    real = (QMessageBox.exec, QMessageBox.clickedButton)
    try:
        _answer_dialog("Verschieben")
        panel._open_as_tab()
        assert tab.model.order == before
        assert not panel._history
        assert paths and not os.path.exists(paths[0])
    finally:
        QMessageBox.exec, QMessageBox.clickedButton = real


def test_manage_inserts_several_files_at_once():
    """"Aus Datei(en) einfuegen..." replaced the separate merge button, so it has
    to accept more than one file and insert them after the selection."""
    from PyQt6.QtWidgets import QFileDialog
    from tools._base import ensure_view_snapshot
    extras = []
    for tag, n in (("X", 2), ("Y", 1)):
        p = os.path.join(_TMP, f"ins_{tag}.pdf")
        c = canvas.Canvas(p, pagesize=A4)
        for i in range(n):
            c.setFont("Helvetica", 80); c.drawCentredString(300, 400, f"{tag}{i+1}")
            c.showPage()
        c.save(); extras.append(p)

    tab, mp = _manage(3, "mgr_ins.pdf")
    real = QFileDialog.getOpenFileNames
    QFileDialog.getOpenFileNames = staticmethod(lambda *a, **k: (extras, ""))
    try:
        mp.model.selected = {mp.model.order[0]}      # after page 1
        mp._insert_from_file()
    finally:
        QFileDialog.getOpenFileNames = real
    assert len(mp.model.order) == 6, f"expected 6 pages, got {len(mp.model.order)}"
    assert _page_labels(ensure_view_snapshot(AppState.get().current_pdf)) == \
        ["P1", "X1", "X2", "Y1", "P2", "P3"]


def test_insert_preserves_page_identity_and_owns_copied_source():
    import shutil
    import tempfile
    from PyQt6.QtWidgets import QFileDialog
    from tools.viewer.single_page import _PageSourceCommand

    tab, panel = _manage(3, 'mgr_insert_identity.pdf')
    original = list(tab.model.order)
    # A previous single-page edit addresses the last UID, not its position.
    edited = (FX['normal'], 0)
    tab.single._quick_crop_undo.push(_PageSourceCommand(
        tab.single, tab.model, {original[2]: None}, {original[2]: edited}, '', ''))
    real_dialog = QFileDialog.getOpenFileNames
    try:
        with tempfile.TemporaryDirectory(dir=_TMP) as folder:
            inserted = os.path.join(folder, 'inserted.pdf')
            shutil.copyfile(FX['normal'], inserted)
            QFileDialog.getOpenFileNames = staticmethod(lambda *a, **k: ([inserted], ''))
            tab.model.selected = {original[0]}
            panel._insert_from_file()
            assert [uid for uid in tab.model.order if uid in original] == original
            added = [uid for uid in tab.model.order if uid not in original]
            assert added and tab.model.foreign_src[original[2]] == edited
            source_copy, _ = tab.model.foreign_src[added[0]]
            os.unlink(inserted)
            assert os.path.isfile(source_copy)
            tab.single._quick_crop_undo.undo()
            assert original[2] not in tab.model.foreign_src
            assert tab.model.foreign_src[added[0]][0] == source_copy
            panel._undo()
            assert tab.model.order == original
            panel._redo()
            assert tab.model.order[1:1 + len(added)] == added
            assert os.path.isfile(tab.model.foreign_src[added[0]][0])
    finally:
        QFileDialog.getOpenFileNames = real_dialog
        tab.cancel_render_work()
        tab.deleteLater()
        _app.processEvents()


def test_page_drag_rejects_foreign_text_and_preserves_redo_on_a_noop():
    from types import SimpleNamespace
    from unittest.mock import Mock

    tab, panel = _manage(4, "mgr_drop_history.pdf")
    grid = panel.grid
    try:
        original = list(tab.model.order)
        event = SimpleNamespace(source=lambda: None, ignore=Mock(),
                                mimeData=lambda: SimpleNamespace(text=lambda: "0"))
        grid._drop_indicator = 4
        grid.dropEvent(event)
        event.ignore.assert_called_once()
        assert tab.model.order == original
        tab.model.selected = set(original[:2])
        tab.model.rotations[original[0]] = 90
        grid.handle_drop(0, 4, multi=True, copy=True)
        copies = tab.model.order[4:]
        assert [tab.model.src[uid] for uid in copies] == [0, 1]
        assert tab.model.get_rotation(copies[0]) == 90
        panel._undo()
        tab.model.selected = set(original[:2])
        grid.handle_drop(0, 2, multi=True)
        assert panel.history_state() == (False, True)
        panel._redo()
        assert tab.model.order == original + copies
    finally:
        tab.cancel_render_work()
        tab.deleteLater()


def test_manager_undo_never_reuses_page_identity():
    tab, panel = _manage(2, 'mgr_uid_history.pdf')
    try:
        panel._insert_blank()
        first_uid = tab.model.order[-1]
        panel._undo()
        panel._insert_blank()
        assert tab.model.order[-1] > first_uid
    finally:
        tab.cancel_render_work()
        tab.deleteLater()
        _app.processEvents()


def test_manager_history_tracks_single_page_source_undo_and_redo():
    from tools.viewer.single_page import _PageSourceCommand

    tab, panel = _manage(2, 'mgr_shared_history.pdf')
    uid = tab.model.order[0]
    source = (FX['normal'], 0)
    try:
        stack = tab.single._quick_crop_undo
        stack.push(_PageSourceCommand(tab.single, tab.model, {uid: None},
                                      {uid: source}, '', ''))
        panel._insert_blank()
        stack.undo()
        panel._undo()
        assert uid not in tab.model.foreign_src
        panel._redo()
        assert uid not in tab.model.foreign_src
        stack.redo()
        panel._undo()
        assert tab.model.foreign_src[uid] == source
        panel._redo()
        assert tab.model.foreign_src[uid] == source
    finally:
        tab.cancel_render_work()
        tab.deleteLater()
        _app.processEvents()


def test_single_page_undo_updates_snapshots_of_deleted_page():
    from tools.viewer.single_page import _PageSourceCommand

    tab, panel = _manage(2, 'mgr_deleted_history.pdf')
    uid = tab.model.order[0]
    source = (FX['normal'], 0)
    try:
        stack = tab.single._quick_crop_undo
        stack.push(_PageSourceCommand(tab.single, tab.model, {uid: None},
                                      {uid: source}, '', ''))
        tab.model.selected = {uid}
        panel._delete()
        assert uid not in tab.model.order
        stack.undo()
        panel._undo()
        assert uid in tab.model.order and uid not in tab.model.foreign_src
        panel._redo()
        stack.redo()
        panel._undo()
        assert tab.model.foreign_src[uid] == source
    finally:
        tab.cancel_render_work()
        tab.deleteLater()
        _app.processEvents()


def test_insert_invalid_file_leaves_view_and_history_unchanged():
    import tempfile
    from PyQt6.QtWidgets import QFileDialog

    tab, panel = _manage(2, 'mgr_insert_bad.pdf')
    before = list(tab.model.order)
    real_dialog = QFileDialog.getOpenFileNames
    try:
        with tempfile.TemporaryDirectory(dir=_TMP) as folder:
            bad = os.path.join(folder, 'invalid.pdf')
            with open(bad, 'wb') as stream:
                stream.write(b'not a PDF')
            QFileDialog.getOpenFileNames = staticmethod(lambda *a, **k: ([FX['normal'], bad], ''))
            panel._insert_from_file()
            assert tab.model.order == before
            assert not tab.model.foreign_src
            assert not panel._history
    finally:
        QFileDialog.getOpenFileNames = real_dialog
        tab.cancel_render_work()
        tab.deleteLater()
        _app.processEvents()


def test_manage_panel_has_no_duplicate_actions():
    """Saving moved to Datei ▸ and merge folded into insert-from-file. Those
    buttons must be gone from the sidebar, not merely hidden, and Strg+S must be
    owned by exactly one thing or Qt delivers it to neither."""
    from PyQt6.QtGui import QShortcut
    tab, mp = _manage(3, "mgr_dup.pdf")
    for gone in ("_merge", "_split_ranges", "_save", "_save_as", "_do_save"):
        assert not hasattr(mp, gone), f"{gone} is still on the panel"

    win = MAIN.MainWindow()
    try:
        names = []
        for m in win._title_bar.menu_bar.actions():
            if m.menu():
                names += [a.text() for a in m.menu().actions() if a.text()]
        assert "Speichern" in names and "Speichern unter…" in names, names
        keys = [s.key().toString() for s in win.viewer.findChildren(QShortcut)]
        assert "Ctrl+S" not in keys, "Ctrl+S is registered twice — it will not fire"
    finally:
        win.deleteLater(); _app.processEvents()


def test_page_actions_follow_selection_and_apply_undoable_edits():
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QPushButton
    from tools.pagebox import displayed_size
    from tools.viewer.panel import PageViewerPanel

    viewer = PageViewerPanel()
    viewer.resize(1000, 620)
    viewer.show()
    try:
        viewer.open_file(FX["mixed"])
        tab = viewer.tabs.currentWidget()
        viewer._toggle_manage()
        panel = tab._manage_panel
        grid, strip = panel.grid, panel._page_actions
        assert _wait_for(lambda: len(grid._live_cards) >= 2)
        assert not strip.isVisible()
        first, second = tab.model.order[:2]
        QTest.mouseClick(grid._cards[1], Qt.MouseButton.LeftButton)
        assert tab.model.selected == {second} and strip.isVisible()
        assert strip.x() > grid._cards[1].geometry().right()
        left, right, blank, delete = strip.findChildren(QPushButton)
        right.click()
        assert tab.model.get_rotation(second) == 90
        assert tab.model.get_rotation(first) == 0

        blank.click()
        uid = tab.model.order[2]
        path, pos = tab.model.page_source(uid, tab.pdf_path)
        assert tab.pdf_path == FX["mixed"] and path != tab.pdf_path
        assert displayed_size(PdfReader(path).pages[pos]) == (700, 500)
        panel._undo_button.click()
        assert uid not in tab.model.order
        panel._undo_button.click()
        assert tab.model.get_rotation(second) == 0
        panel._redo_button.click()
        assert tab.model.get_rotation(second) == 90

        panel.sel_edit.setText("1-2")
        QTest.keyClick(panel.sel_edit, Qt.Key.Key_Return)
        assert tab.model.selected == {first, second} and strip.isVisible()
        left.click()
        assert tab.model.get_rotation(first) == 270
        assert tab.model.get_rotation(second) == 0
        delete.click()
        assert len(tab.model.order) == 1 and not strip.isVisible()
        panel._undo_button.click()
        assert len(tab.model.order) == 3

        original = list(tab.model.order)
        grid.handle_drop(0, 3)
        assert tab.model.order == original[1:] + original[:1]
        panel._undo_button.click()
        assert tab.model.order == original
    finally:
        viewer.close()
        viewer.deleteLater()
        _app.processEvents()


def test_sidebar_rotation_applies_to_the_selection_in_one_undo_step():
    tab, panel = _manage(4, "manager_sidebar_rotation.pdf")
    tab.resize(1000, 620)
    tab.show()
    tab._enter_manage()
    try:
        left, half_turn, right = panel._rotate_buttons
        assert all(button.isVisible() for button in panel._rotate_buttons)
        assert not any(button.isEnabled() for button in panel._rotate_buttons)
        panel.grid.rotate_selected(90)
        assert not tab.model.rotations and not panel._undo_button.isEnabled()

        def rotations():
            return [tab.model.get_rotation(uid) for uid in tab.model.order]

        panel.sel_edit.setText("1, 3")
        panel.sel_edit.returnPressed.emit()
        assert all(button.isEnabled() for button in panel._rotate_buttons)
        right.click()
        assert rotations() == [90, 0, 90, 0]
        left.click()
        assert rotations() == [0, 0, 0, 0]
        half_turn.click()
        assert rotations() == [180, 0, 180, 0]
        panel._undo_button.click()
        assert rotations() == [0, 0, 0, 0]
        panel._redo_button.click()
        assert rotations() == [180, 0, 180, 0]

        panel.grid.select_all()
        right.click()
        assert rotations() == [270, 90, 270, 90]
        panel.grid.deselect_all()
        assert not any(button.isEnabled() for button in panel._rotate_buttons)
    finally:
        tab.cancel_render_work()
        tab.close()
        tab.deleteLater()
        _app.processEvents()


def test_manager_selection_menu_uses_display_order_and_visible_orientation():
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QToolButton
    from pypdf import PdfWriter
    from tools.i18n import tr

    tab, panel = _manage(5, "manager_selection.pdf")
    # Page 1 is turned in the manager. Page 2 has a foreign CropBox that
    # changes its orientation. Page 3 has an intrinsic PDF rotation.
    first, second, third, fourth, fifth = tab.model.order
    path = os.path.join(_TMP, "manager_selection_foreign.pdf")
    writer = PdfWriter()
    cropped = writer.add_blank_page(800, 600)
    cropped.cropbox.upper_right = (300, 600)
    writer.add_blank_page(300, 600).rotate(90)
    writer.add_blank_page(400, 400)
    with open(path, "wb") as file:
        writer.write(file)
    tab.model.foreign_src = {second: (path, 0), third: (path, 1), fourth: (path, 2)}
    tab.model.rotations[first] = 90
    tab.model.order = [fourth, third, fifth, first, second]

    tab.resize(1000, 620)
    tab.show()
    tab._enter_manage()
    try:
        menu = next(button.menu() for button in panel.findChildren(QToolButton)
                    if button.text() == tr("Auswählen"))
        actions = {action.text(): action for action in menu.actions()}
        actions[tr("Hochformatseiten")].trigger()
        assert _wait_for(lambda: panel._orientation_job is None)
        assert tab.model.selected == {second, fifth}
        actions[tr("Querformatseiten")].trigger()
        assert _wait_for(lambda: panel._orientation_job is None)
        assert tab.model.selected == {first, third}

        assert not panel._interval_row.isVisible()
        actions[tr("Jede n-te Seite …")].trigger()
        assert panel._interval_row.isVisible()
        panel._interval.selectAll()
        QTest.keyClicks(panel._interval, "3")
        QTest.keyClick(panel._interval, Qt.Key.Key_Return)
        assert tab.model.selected == {fifth}
        assert panel.sel_edit.text() == "3" and not panel._interval_row.isVisible()
        actions[tr("Gerade Seiten")].trigger()
        assert tab.model.selected == {third, first}
        actions[tr("Ungerade Seiten")].trigger()
        assert tab.model.selected == {fourth, fifth, second}
        actions[tr("Auswahl umkehren")].trigger()
        assert tab.model.selected == {third, first}
    finally:
        tab.cancel_render_work()
        tab.close()
        tab.deleteLater()
        _app.processEvents()


def test_manager_save_rebases_pages_and_clears_obsolete_history():
    from shutil import copyfile
    from tools.viewer.panel import PageViewerPanel

    path = os.path.join(_TMP, "manager_save.pdf")
    copyfile(FX["mixed"], path)
    viewer = PageViewerPanel()
    try:
        viewer.open_file(path)
        tab = viewer.tabs.currentWidget()
        viewer._toggle_manage()
        panel = tab._manage_panel
        uid = tab.model.order[0]
        panel.grid._on_click(0)
        panel.grid.rotate_selected(90)
        panel._insert_blank()
        viewer._save_current()
        assert tab.pdf_path == path and not tab.model.foreign_src
        assert not tab.model.rotations and not panel._undo_button.isEnabled()
        assert tab.model.page_source(uid, path) == (path, 0)
        viewer._save_current()
        pages = PdfReader(path).pages
        assert len(pages) == 4 and pages[0].rotation == 90
        assert pages[1].extract_text() == ""
    finally:
        viewer.deleteLater()
        _app.processEvents()


def test_a_duplicated_page_keeps_its_own_turn():
    """A page copied in the page manager is written out with its own turn.

    Two entries in the model can share one source page, and the reader hands
    out the *same* page object for both. pypdf's rotate() adds to the /Rotate
    it finds, so turning the reader's page for the second copy turned it once
    more than the first: the document's second page came out a further 90
    degrees round than its first, and a tool reading the flattened view —
    Crop/Scale setting both pages to A3 — baked that wrong turn into the
    output. The turn has to go on the writer's copy, which is a clone."""
    from tools._base import ensure_view_snapshot

    tab, panel = _manage(1, "dup_turn.pdf")
    st = AppState.get()
    model = tab.model

    # Copy the one page and paste it: two entries, one source page.
    model.selected = {model.order[0]}
    panel._copy()
    panel._paste()
    assert len(model.order) == 2, "the page was not duplicated"
    assert model.src[model.order[0]] == model.src[model.order[1]], \
        "the duplicate does not share the source page"

    # Turn both of them clockwise.
    model.selected = set(model.order)
    panel.grid.rotate_selected(90)
    model.selected = set()
    assert [model.get_rotation(u) for u in model.order] == [90, 90]

    flat = ensure_view_snapshot(st.current_pdf)
    rots = [p.get("/Rotate", 0) for p in PdfReader(flat, strict=False).pages]
    assert rots == [90, 90], \
        f"the flattened view does not keep each copy's own turn: {rots}"

    out = os.path.join(_TMP, "dup_turn_saved.pdf")
    tab.save_to(out)
    rots = [p.get("/Rotate", 0) for p in PdfReader(out, strict=False).pages]
    assert rots == [90, 90], \
        f"the saved document does not keep each copy's own turn: {rots}"

    # The page manager's own file output writes the same two pages.
    from PyQt6.QtWidgets import QFileDialog
    out = os.path.join(_TMP, "dup_turn_extracted.pdf")
    real_dialog = QFileDialog.getSaveFileName
    QFileDialog.getSaveFileName = staticmethod(
        lambda *args, **kwargs: (out, "PDF (*.pdf)"))
    try:
        model.selected = set(model.order)
        panel._extract()
    finally:
        QFileDialog.getSaveFileName = real_dialog
    rots = [p.get("/Rotate", 0) for p in PdfReader(out, strict=False).pages]
    assert rots == [90, 90], \
        f"the extracted file does not keep each copy's own turn: {rots}"

    # The file on disk is not the place the turn belongs, and turning it there
    # would leak into every later read of the same page.
    assert PdfReader(st.current_pdf, strict=False).pages[0].get("/Rotate", 0) == 0, \
        "the source file's page was turned in place"


def test_a_snapshot_is_never_flattened_twice():
    """ensure_view_snapshot returns its own output unchanged when handed back.

    The check used to be `base_path in _VIEW_SNAPSHOTS.values()`, a scan over
    every value on every call. It is a set now, which only stays correct if the
    two structures are updated together — so this also asserts they agree after
    a snapshot is superseded."""
    import tools._base as B
    from tools._base import ensure_view_snapshot
    from tools.viewer.model import PageModel

    st = _open(FX["normal"])
    st.page_model = PageModel(5)
    st.page_model.order.reverse()             # no longer a 1:1 view of the file
    flat = ensure_view_snapshot(st.current_pdf)
    assert flat != st.current_pdf, "reordered model should have been flattened"
    assert flat in B._SNAPSHOT_PATHS
    assert set(B._VIEW_SNAPSHOTS.values()) == B._SNAPSHOT_PATHS, "structures drifted"

    # Handing the snapshot back must not apply the model to it a second time.
    assert ensure_view_snapshot(flat) == flat

    # Superseding it drops the old path from both.
    st.page_model.rotations[st.page_model.order[0]] = 90
    newer = ensure_view_snapshot(st.current_pdf)
    assert newer != flat
    assert flat not in B._SNAPSHOT_PATHS, "stale path left in the set"
    assert set(B._VIEW_SNAPSHOTS.values()) == B._SNAPSHOT_PATHS, "structures drifted"


def test_a_page_card_is_one_widget_and_carries_no_stylesheet():
    """What made switching into the page manager slow.

    A card used to be three widgets — a frame, a label for the thumbnail and a
    label for the number — each carrying its own stylesheet. A thousand-page
    document then meant 3000 widgets and stylesheet parses on the GUI thread.
    Measured on that first switch before viewport virtualization:

        200 pages     360 ms -> 120 ms
        500 pages     680 ms -> 147 ms
       1000 pages    1237 ms -> 215 ms

    A visible card paints itself now. That is the property worth pinning: a timing
    would be a stopwatch reading on one machine, but "no children and no
    stylesheet" is the thing that cannot come back by accident — and it is what
    Okular's thumbnail list and Qt's own icon views do for the same reason.
    """
    from PyQt6.QtWidgets import QWidget
    from tools.viewer.page_grid import PageGrid
    from tools.viewer.model import PageModel

    grid = PageGrid(PageModel(6), FX["normal"])
    _app.processEvents()
    try:
        card = grid._cards[0]
        kids = card.findChildren(QWidget)
        assert not kids, f"a card holds {len(kids)} child widget(s): {kids}"
        assert card.styleSheet() == "", \
            f"a card carries a stylesheet again: {card.styleSheet()!r}"
        # And nothing above it puts one back on the cards by selector, which
        # was the first thing tried and did not help: Qt still resolves an
        # inherited sheet for every widget it can match.
        assert grid.styleSheet() == "", \
            f"the grid carries a stylesheet the cards must be matched against"
        # It still draws: a card with no children must paint its own content.
        from PyQt6.QtGui import QPixmap
        pm = QPixmap(card.size()); pm.fill()
        card.render(pm)
        assert not pm.toImage().isNull(), "the card painted nothing"
    finally:
        grid.deleteLater(); _app.processEvents()
    return "one widget, no stylesheet, paints itself"


def test_large_page_manager_only_builds_viewport_cards():
    """Opening and scrolling a long document must not create N widgets."""
    from PyQt6.QtWidgets import QScrollArea
    from tools.viewer.page_grid import PageGrid
    from tools.viewer.model import PageModel

    grid = PageGrid(PageModel(2000), FX["normal"])
    grid._maybe_schedule = lambda *_: None  # Geometry, not rendering, is under test.
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.resize(800, 600)
    scroll.setWidget(grid)
    scroll.show()
    try:
        _app.processEvents()
        grid._schedule_visible()
        assert len(grid._cards) == 2000
        assert sum(c is not None for c in grid._cards) < 50
        assert grid._cards[0] is not None

        scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())
        _app.processEvents()
        assert sum(c is not None for c in grid._cards) < 50
        assert grid._cards[0] is None
        assert grid._cards[-1] is not None
        grid.model.select(1999)
        grid._update_selection()
        assert grid._cards[-1]._selected
        grid.zoom_in()
        scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())
        _app.processEvents()
        assert sum(c is not None for c in grid._cards) < 50
        assert grid._cards[-1]._selected
    finally:
        scroll.close()
        scroll.deleteLater()
        _app.processEvents()


def test_narrow_page_manager_still_virtualizes():
    """One-column layouts must not measure or create every page on entry."""
    from PyQt6.QtWidgets import QScrollArea
    from tools.viewer.page_grid import PageGrid
    from tools.viewer.model import PageModel

    grid = PageGrid(PageModel(2000), FX["normal"])
    grid._maybe_schedule = lambda *_: None
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.resize(210, 600)
    scroll.setWidget(grid)
    scroll.show()
    try:
        _app.processEvents()
        grid._rebuild()
        grid._schedule_visible()
        assert grid._per_row() == 1
        assert sum(c is not None for c in grid._cards) < 50
        scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())
        _app.processEvents()
        assert grid._cards[0] is None
        assert grid._cards[-1] is not None
    finally:
        scroll.close()
        scroll.deleteLater()
        _app.processEvents()


def test_manager_switch_keeps_tabs_attached_and_shows_cached_page_during_render():
    """A busy renderer must not stand between the operator and the grid."""
    from unittest.mock import patch
    from PyQt6.QtGui import QImage
    from tools.render.caches import _FullPageCache, _ThumbnailCache
    from tools.render.queue import _render_queue
    from tools.viewer.panel import PageViewerPanel

    viewer = PageViewerPanel()
    viewer.resize(1200, 700)
    viewer.show()
    try:
        with patch.object(_render_queue, 'submit') as submit:
            viewer.open_file(FX['normal'])
            tab = viewer.tabs.currentWidget()
            _FullPageCache.evict_tab(tab.pdf_path)
            tab.single._render()
            single_task = tab.single._render_task
            assert single_task is not None
            _ThumbnailCache.evict_tab(tab.pdf_path)
            image = QImage(450, 640, QImage.Format.Format_RGB32)
            image.fill(0xffffffff)
            _FullPageCache.put(tab.pdf_path, 0, 0, 450, 640,
                               (image, 595., 842., 0.75, []))
            tab_parent = viewer.tabs.parent()
            submit.reset_mock()
            viewer._toggle_manage()
            _app.processEvents()
            grid = tab._manage_panel.grid
            assert tab.in_manage_mode() and grid.isVisible()
            assert viewer.tabs.parent() is tab_parent
            assert not single_task._active
            assert grid._cards[0].pixmap() is not None
            requested = [(call.args[0], call.args[1]) for call in submit.call_args_list]
            assert requested and all(priority == 0 and task._cidx != 0
                                     for task, priority in requested)
            viewer._toggle_manage()
            assert not tab.in_manage_mode()
            assert viewer.tabs.parent() is tab_parent
            assert all(not task._active for task, _ in requested)
    finally:
        viewer.close()
        viewer.deleteLater()
        _app.processEvents()
        _FullPageCache.evict_tab(FX['normal'])


def test_closing_a_tab_takes_its_flattened_copy_with_it():
    """A snapshot is a whole document written into the temp directory. Nothing
    used to remove one: it was replaced only by the next snapshot of the same
    file, so closing a tab left the copy behind and quitting left every copy
    behind — 333 of them on this machine when the leak was found, each a
    customer's file sitting in /tmp long after the job went out.
    """
    import glob, os, shutil
    import tools._base as B
    from tools._base import ensure_view_snapshot
    from tools.viewer.model import PageModel

    def on_disk():
        return len(glob.glob(os.path.join(B.snapshot_dir(), "view_*.pdf")))

    src = os.path.join(_TMP, "closing_tab.pdf")
    shutil.copyfile(FX["normal"], src)
    st = _open(src)
    st.page_model = PageModel(5)
    st.page_model.order.reverse()             # forces a real snapshot
    flat = ensure_view_snapshot(st.current_pdf)
    assert flat != src and os.path.isfile(flat)
    before = on_disk()

    B.discard_snapshots_for(src)
    assert not os.path.isfile(flat), "the flattened copy outlived its tab"
    assert on_disk() == before - 1
    assert flat not in B._SNAPSHOT_PATHS, "stale path left in the set"
    assert set(B._VIEW_SNAPSHOTS.values()) == B._SNAPSHOT_PATHS, \
        "structures drifted"
    return "the copy goes when the tab does"


def test_quitting_and_restarting_leave_no_flattened_copies_behind():
    import tempfile
    from unittest.mock import patch
    import tools._base as B

    # The orphan sweep must only see fixtures, never a real running or crashed
    # application's snapshots in the user's shared temporary directory.
    with tempfile.TemporaryDirectory(dir=_TMP) as directory, \
            patch.object(B, 'snapshot_dir', return_value=directory):
        return _check_snapshot_shutdown_and_orphans()


def _check_snapshot_shutdown_and_orphans():
    """Two halves of the same leak: what this run made goes on the way out,
    and what a run that crashed left behind goes at the next start. A snapshot
    is only ever a cache, so removing one costs a rewrite at worst."""
    import glob, os, shutil, subprocess, sys
    import tools._base as B
    from tools._base import ensure_view_snapshot
    from tools.viewer.model import PageModel

    def ours():
        return glob.glob(os.path.join(B.snapshot_dir(), "view_*.pdf"))

    # Clean slate: remove any orphans left by previous test runs
    B.sweep_orphan_snapshots()

    for i in range(3):
        src = os.path.join(_TMP, f"quitting_{i}.pdf")
        shutil.copyfile(FX["normal"], src)
        st = _open(src)
        st.page_model = PageModel(5)
        st.page_model.order.reverse()
        ensure_view_snapshot(st.current_pdf)
    assert len(B._VIEW_SNAPSHOTS) >= 3, "fixture wrote no snapshots"

    B.discard_all_snapshots()
    assert not B._VIEW_SNAPSHOTS and not B._SNAPSHOT_PATHS
    assert not ours(), f"quitting left copies behind: {ours()}"

    # A run that died leaves files nothing is tracking; the next start clears
    # them — and touches nothing that is not one of ours.
    os.makedirs(B.snapshot_dir(), mode=0o700, exist_ok=True)
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    orphan  = os.path.join(B.snapshot_dir(), f"view_p{child.pid}_deadbeef.pdf")
    foreign = os.path.join(B.snapshot_dir(), "not_ours.pdf")
    for p in (orphan, foreign):
        with open(p, "wb") as f:
            f.write(b"%PDF-1.4\n")
    B.sweep_orphan_snapshots()
    assert not os.path.exists(orphan), "an orphan survived the startup sweep"
    assert os.path.exists(foreign), "the sweep removed a file that is not ours"
    os.remove(foreign)
    return "nothing of ours survives a quit, or a crash"


def test_a_tool_says_the_file_vanished_rather_than_that_none_is_open():
    """Pull out the stick a job came in on and every tool answered "Keine PDF
    geoeffnet — open one first", about a document that was open and on screen.
    That is the one instruction which cannot help, and it describes a
    different problem than the one the operator has."""
    import os, shutil
    from tools._base import BasePanel
    from tools.panels.crop_resize import CropResizePanel

    drive = os.path.join(_TMP, "removable"); os.makedirs(drive, exist_ok=True)
    src = os.path.join(drive, "on_a_stick.pdf")
    shutil.copyfile(FX["normal"], src)
    _open(src)
    panel = CropResizePanel()
    panel.require_pdf()                        # fine while the file is there

    shutil.rmtree(drive)                       # the stick comes out
    try:
        panel.require_pdf()
        raise AssertionError("a missing file was accepted as present")
    except ValueError as e:
        said = str(e)
    assert "auffindbar" in said or "no longer" in said, \
        f"still reports the wrong problem: {said!r}"
    assert src in said, f"the message does not name the file: {said!r}"
    assert "Öffne zuerst" not in said, \
        "still tells the operator to open the document they already had open"

    # The preview draws the same distinction rather than the old wording.
    _pm, info = panel._render_preview(400, 500, 1.0)
    assert "auffindbar" in info or "no longer" in info, \
        f"the preview still says the wrong thing: {info!r}"
    return "names the file that went missing, and says what happened to it"


def _form_tab(name="form_mgr.pdf", value="Firma Muster GmbH"):
    """A two-page document with a filled-in AcroForm field, opened as a tab."""
    from tools.viewer.tab import PdfTab
    src = os.path.join(_TMP, name)
    c = canvas.Canvas(src, pagesize=A4)
    c.setFont("Helvetica", 12)
    c.drawString(60, 780, "Auftrag")
    c.acroForm.textfield(name="kunde", value=value, x=60, y=700,
                         width=300, height=24, borderWidth=1, fontSize=12)
    c.showPage()
    c.setFont("Helvetica", 80); c.drawCentredString(300, 400, "P2"); c.showPage()
    c.save()
    tab = PdfTab(src)
    st = AppState.get(); st.open_pdf(tab.pdf_path); st.page_model = tab.model
    tab._build_manage_once()
    return tab, tab._manage_panel


def _field_value(path, name="kunde"):
    """The value of a form field in a file, or None when it is not there."""
    fields = PdfReader(path, strict=False).get_fields()
    if not fields or name not in fields:
        return None
    return fields[name].get("/V")


def test_view_rejects_duplicate_selected_fields_but_allows_unselected_ones():
    from contextlib import closing
    from tools.pagebox import write_view_pages
    from pypdf import PdfWriter

    paths = [os.path.join(_TMP, 'field_collision_%s.pdf' % i) for i in range(2)]
    for i, path in enumerate(paths):
        document = canvas.Canvas(path, pagesize=A4)
        document.acroForm.textfield(name='kunde', value=str(i), x=60, y=700)
        document.showPage()
        document.drawString(60, 700, 'no field')
        document.showPage()
        document.save()

    with closing(PdfWriter()) as writer:
        try:
            write_view_pages(writer, [(paths[0], 0), (paths[1], 0)])
        except ValueError as exc:
            assert 'kunde' in str(exc)
        else:
            raise AssertionError('duplicate fields were accepted')
        assert len(writer.pages) == 0

    output = os.path.join(_TMP, 'selected_field.pdf')
    with closing(PdfWriter()) as writer:
        # A repeated page from the same document is intentional. The other
        # document's equally named field is on a page that was not selected.
        write_view_pages(writer, [(paths[0], 0), (paths[1], 1), (paths[0], 0)])
        writer.write(output)
    assert _field_value(output) == '0'
    assert len(PdfReader(output).pages) == 3


def test_view_form_names_follow_widget_parents():
    from pypdf.generic import ArrayObject, DictionaryObject, NameObject, TextStringObject
    from tools.pagebox import _page_form_names

    parent = DictionaryObject({NameObject('/T'): TextStringObject('customer')})
    child = DictionaryObject({NameObject('/T'): TextStringObject('name'),
                              NameObject('/Parent'): parent})
    widget = DictionaryObject({NameObject('/Subtype'): NameObject('/Widget'),
                               NameObject('/Parent'): child})
    parent[NameObject('/Kids')] = ArrayObject([child])
    child[NameObject('/Kids')] = ArrayObject([widget])
    page = DictionaryObject({NameObject('/Annots'): ArrayObject([widget])})
    assert list(_page_form_names(page)) == ['customer', 'customer.name']
    parent[NameObject('/TM')] = TextStringObject('mapped')
    assert set(_page_form_names(page)) == {
        'customer', 'mapped', 'customer.name', 'mapped.name'}
    seen = {}
    assert list(_page_form_names(page, seen))
    assert list(_page_form_names(page, seen)) == []
    orphan = DictionaryObject({NameObject('/Subtype'): NameObject('/Widget'),
                               NameObject('/Parent'): parent})
    orphan_page = DictionaryObject({NameObject('/Annots'): ArrayObject([orphan])})
    try:
        list(_page_form_names(orphan_page, seen))
    except ValueError:
        pass
    else:
        raise AssertionError('unreachable widget was accepted from a cached tree')


def test_the_form_survives_the_page_manager():
    """A document with a form keeps its fields when the page manager has
    edited it.

    The pages of the view were written with pypdf's add_page, which copies the
    page but not the catalog's /AcroForm. Every field was therefore gone from
    the flattened view and from the saved file: the Formulare tool reported no
    fields at all, and Ctrl+S wrote a file that could no longer be filled in.
    The pages now go in through append, which keeps the form."""
    from tools._base import ensure_view_snapshot

    tab, panel = _form_tab()
    st = AppState.get()
    model = tab.model

    # Turn a page: the view is no longer the file, so it has to be written.
    model.selected = {model.order[0]}
    panel.grid.rotate_selected(90)

    flat = ensure_view_snapshot(st.current_pdf)
    assert flat != st.current_pdf, "the turn did not produce a flattened view"
    assert _field_value(flat) == "Firma Muster GmbH", \
        "the flattened view lost the form"

    out = os.path.join(_TMP, "form_mgr_saved.pdf")
    tab.save_to(out)
    assert _field_value(out) == "Firma Muster GmbH", \
        "the saved document lost the form"

    # The page manager's own file output writes the same pages.
    from PyQt6.QtWidgets import QFileDialog
    extracted = os.path.join(_TMP, "form_mgr_extracted.pdf")
    real_dialog = QFileDialog.getSaveFileName
    QFileDialog.getSaveFileName = staticmethod(
        lambda *args, **kwargs: (extracted, "PDF (*.pdf)"))
    try:
        model.selected = set(model.order)
        panel._extract()
    finally:
        QFileDialog.getSaveFileName = real_dialog
    assert _field_value(extracted) == "Firma Muster GmbH", \
        "the extracted file lost the form"
def test_page_selection_clamps_large_range_before_iterating():
    from tools.viewer.model import _parse_positions

    assert _parse_positions("1-1000000000000", 3) == {0, 1, 2}
    assert _parse_positions("2-1000000000000, 1", 3) == {0, 1, 2}
    assert _parse_positions("1000000000000-2000000000000", 3) == set()

