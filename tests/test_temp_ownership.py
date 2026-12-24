"""Sensitive temporary files must not be swept from a live instance."""
import os
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

import pikepdf
import tools._base as base
import tools.pdf_access as access
from tools.temp_ownership import abandoned_by_dead_process, check_private_dir
from tests.support import _app


def test_suite_uses_private_temp_store_for_app_and_subprocesses():
    from tests import support

    root = os.path.realpath(support._suite_temp.name)
    assert os.path.realpath(tempfile.gettempdir()) == root
    assert os.path.commonpath((root, os.path.realpath(os.environ['FOLIO_LOG_DIR']))) == root
    assert os.path.commonpath((root, os.path.realpath(base.snapshot_dir()))) == root
    assert os.path.commonpath((root, os.path.realpath(access.unlocked_dir()))) == root
    child_temp = subprocess.check_output(
        [sys.executable, '-c', 'import tempfile; print(tempfile.gettempdir())'],
        text=True).strip()
    assert os.path.realpath(child_temp) == root


def test_sweep_preserves_live_and_unknown_owners_and_removes_dead_owners():
    with tempfile.TemporaryDirectory() as root:
        views = os.path.join(root, "views")
        unlocked = os.path.join(root, "unlocked")
        os.mkdir(views, 0o700)
        os.mkdir(unlocked, 0o700)
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        paths = []
        try:
            for folder, kind in ((views, "view"), (unlocked, "unlocked")):
                live = os.path.join(folder, f"{kind}_p{child.pid}_live.pdf")
                legacy = os.path.join(folder, f"{kind}_unknown.pdf")
                for path in (live, legacy):
                    with open(path, "wb") as stream:
                        stream.write(b"customer document")
                paths.append((live, legacy))
            with patch.object(base, "snapshot_dir", return_value=views), \
                 patch.object(access, "unlocked_dir", return_value=unlocked):
                base.sweep_orphan_snapshots()
                access.sweep_orphan_unlocked_copies()
                assert all(os.path.exists(p) for pair in paths for p in pair)
                child.terminate()
                child.wait(timeout=5)
                base.sweep_orphan_snapshots()
                access.sweep_orphan_unlocked_copies()
                assert all(not os.path.exists(live) and os.path.exists(legacy)
                           for live, legacy in paths)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()


def test_uncertain_process_liveness_is_not_treated_as_abandoned():
    with patch("tools.temp_ownership.os.kill", side_effect=PermissionError()):
        assert not abandoned_by_dead_process("view_p1234_abc.pdf", "view")
    assert not abandoned_by_dead_process("view_p999999999999999999999_x.pdf", "view")
    assert not abandoned_by_dead_process("view_old.pdf", "view")


def test_failed_sensitive_temp_deletion_is_retried_at_shutdown():
    import tools.source_lifetime as lifetime

    with tempfile.TemporaryDirectory() as root:
        unlocked = _unlocked_fixture(root)
        snapshot = os.path.join(root, "view.pdf")
        with open(snapshot, "wb") as stream:
            stream.write(b"customer document")
        signature = ("cleanup retry",)
        lifetime._remember_snapshot(signature, snapshot)
        try:
            with patch("os.remove", side_effect=PermissionError("temporarily busy")):
                access.discard_unlocked_copy(unlocked)
                lifetime._forget_snapshot(signature)
                assert unlocked in access._UNLOCKED_COPIES
                assert snapshot in lifetime._PENDING_SNAPSHOTS
            access.discard_all_unlocked_copies()
            base.discard_all_snapshots()
            assert not os.path.exists(unlocked)
            assert not os.path.exists(snapshot)
            assert unlocked not in access._UNLOCKED_COPIES
            assert snapshot not in lifetime._PENDING_SNAPSHOTS
        finally:
            access.discard_all_unlocked_copies()
            base.discard_all_snapshots()


def test_failed_unlock_does_not_leave_a_temporary_file():
    with tempfile.TemporaryDirectory() as root:
        source = os.path.join(root, "source.pdf")
        destination = os.path.join(root, "copies")
        document = pikepdf.new()
        document.add_blank_page()
        document.save(source, encryption=pikepdf.Encryption(user="secret", owner="secret"))
        document.close()
        with patch.object(access, "unlocked_dir", return_value=destination):
            try:
                access.unlock_to_temp(source, "wrong")
            except pikepdf.PasswordError:
                pass
            else:
                raise AssertionError("wrong password was accepted")
            assert os.listdir(destination) == []


def test_failed_partial_unlock_removal_is_retried():
    with tempfile.TemporaryDirectory() as root:
        source = os.path.join(root, "source.pdf")
        destination = os.path.join(root, "copies")
        document = pikepdf.new()
        document.add_blank_page()
        document.save(source, encryption=pikepdf.Encryption(user="secret", owner="secret"))
        document.close()
        try:
            with patch.object(access, "unlocked_dir", return_value=destination), \
                    patch("os.remove", side_effect=PermissionError("busy")):
                try:
                    access.unlock_to_temp(source, "wrong")
                except pikepdf.PasswordError:
                    pass
                else:
                    raise AssertionError("wrong password was accepted")
            partial = os.path.join(destination, os.listdir(destination)[0])
            assert partial in access._UNLOCKED_COPIES
            access.discard_all_unlocked_copies()
            assert not os.path.exists(partial)
            assert partial not in access._UNLOCKED_COPIES
        finally:
            access.discard_all_unlocked_copies()


def test_unlocked_directory_is_private_and_rejects_unsafe_existing_paths():
    if os.name != "posix":
        return
    with tempfile.TemporaryDirectory() as root:
        directory = os.path.join(root, "copies")
        check_private_dir(directory, create=True)
        assert os.stat(directory).st_mode & 0o777 == 0o700
        os.chmod(directory, 0o755)
        try:
            check_private_dir(directory, create=True)
        except OSError:
            pass
        else:
            raise AssertionError("accepted an accessible directory")
        os.rmdir(directory)
        os.symlink(root, directory)
        try:
            check_private_dir(directory, create=True)
        except OSError:
            pass
        else:
            raise AssertionError("accepted a symlink")


def test_unlock_reports_io_failure_instead_of_claiming_wrong_password():
    with patch.object(access, "is_locked", return_value=True), \
         patch.object(access, "ask_password", return_value="secret") as prompt, \
         patch.object(access, "unlock_to_temp", side_effect=OSError("disk full")), \
         patch("PyQt6.QtWidgets.QMessageBox.question") as retry, \
         patch("PyQt6.QtWidgets.QMessageBox.critical") as error:
        assert access.ensure_openable("customer.pdf") is None
        assert prompt.call_count == 1
        assert not retry.called
        assert error.called and "disk full" in error.call_args.args[2]


def test_failed_tab_open_retires_only_the_newly_unlocked_copy():
    from tools.viewer.panel import PageViewerPanel

    with tempfile.TemporaryDirectory() as root:
        path = _unlocked_fixture(root)
        viewer = PageViewerPanel()
        try:
            with patch.object(access, "ensure_openable", return_value=path), \
                 patch("tools.viewer.panel.PdfTab", side_effect=ValueError("bad PDF")), \
                 patch("tools.viewer.panel.QMessageBox.critical"):
                assert viewer._add_pdf_tab(path) is None
                assert os.path.exists(path), "an existing source was retired"
                assert viewer._add_pdf_tab(os.path.join(root, "encrypted.pdf")) is None
                assert not os.path.exists(path), "failed open leaked the new decrypted copy"
        finally:
            viewer.close()
            viewer.deleteLater()
            _app.processEvents()
            access.discard_all_unlocked_copies()


def _unlocked_fixture(root):
    source = os.path.join(root, "source.pdf")
    document = pikepdf.new()
    document.add_blank_page()
    document.save(source, encryption=pikepdf.Encryption(user="secret", owner="secret"))
    document.close()
    with patch.object(access, "unlocked_dir", return_value=root):
        return access.unlock_to_temp(source, "secret")


def test_unlock_writes_the_private_file_descriptor_and_removes_partial_output():
    with tempfile.TemporaryDirectory() as root:
        path = _unlocked_fixture(root)
        try:
            if os.name == "posix":
                assert os.stat(path).st_mode & 0o777 == 0o600
            with pikepdf.open(path) as pdf:
                assert len(pdf.pages) == 1
        finally:
            access.discard_unlocked_copy(path)

        source = os.path.join(root, "source.pdf")
        observed = []

        def partial_save(_pdf, stream, *_args, **_kwargs):
            observed.append(hasattr(stream, "fileno"))
            stream.write(b"partial decrypted data")
            raise OSError("disk full")

        with patch.object(access, "unlocked_dir", return_value=root), \
             patch.object(pikepdf.Pdf, "save", partial_save):
            try:
                access.unlock_to_temp(source, "secret")
            except OSError:
                pass
            else:
                raise AssertionError("partial decrypted output was accepted")
        assert observed == [True]
        assert sorted(os.listdir(root)) == ["source.pdf"]


def test_unlocked_source_survives_tab_cleanup_until_background_job_finishes():
    class Panel(base.BasePanel):
        def build_ui(self, _layout):
            pass

    started, release = threading.Event(), threading.Event()
    results = []
    with tempfile.TemporaryDirectory() as root:
        path = _unlocked_fixture(root)
        panel = Panel()

        def work(_report):
            started.set()
            if release.wait(5):
                with pikepdf.open(path) as pdf:
                    results.append(len(pdf.pages))

        try:
            panel.run_async(work, on_done=lambda _value: None, source_paths=(path,))
            job = panel._async_job
            assert started.wait(2)
            access.discard_unlocked_copy(path)
            assert os.path.exists(path)
            release.set()
            deadline = time.monotonic() + 5
            while not job.is_finished and time.monotonic() < deadline:
                _app.processEvents()
                time.sleep(.005)
            assert job.is_finished and results == [1]
            assert not os.path.exists(path)
        finally:
            release.set()
            access.discard_unlocked_copy(path)
            panel.deleteLater()
            _app.processEvents()


def test_copied_unlocked_page_survives_tab_cleanup_until_shutdown():
    from types import SimpleNamespace
    from tools.viewer.manage import ManagePanel
    from tools.viewer.model import PageModel

    with tempfile.TemporaryDirectory() as root:
        path = _unlocked_fixture(root)
        model = PageModel(1)
        model.selected = {model.order[0]}
        fake = SimpleNamespace(model=model, pdf_path=path,
                               status=SimpleNamespace(setText=lambda _text: None))
        try:
            ManagePanel._copy(fake)
            assert ManagePanel._shared_clipboard == [(path, 0, 0)]
            access.discard_unlocked_copy(path)
            assert os.path.exists(path)
            with pikepdf.open(path) as pdf:
                assert len(pdf.pages) == 1
            access.discard_all_unlocked_copies()
            assert not os.path.exists(path)
        finally:
            ManagePanel._shared_clipboard = []
            access.discard_all_unlocked_copies()


def test_unlocked_source_survives_closing_another_tab_with_the_same_path():
    from tools.viewer.panel import PageViewerPanel

    with tempfile.TemporaryDirectory() as root:
        path = _unlocked_fixture(root)
        viewer = PageViewerPanel()
        try:
            viewer.open_file(path)
            viewer.open_file(path)
            assert viewer.tabs.count() == 2
            viewer._close_tab(0)
            assert os.path.isfile(path)
            with pikepdf.open(path) as pdf:
                assert len(pdf.pages) == 1
            viewer._close_tab(0)
            assert not os.path.exists(path)
        finally:
            viewer.close()
            viewer.deleteLater()
            _app.processEvents()
            access.discard_all_unlocked_copies()


def test_unlocked_source_survives_export_split_and_orientation_workers():
    from tools.export import export_formats
    from tools.viewer.panel import PageViewerPanel

    for mode in ("export", "split", "orientation"):
        started, release = threading.Event(), threading.Event()
        reads = []
        with tempfile.TemporaryDirectory() as root:
            path = _unlocked_fixture(root)
            viewer = PageViewerPanel()

            def work(*_args, **_kwargs):
                started.set()
                if release.wait(5):
                    with pikepdf.open(path) as pdf:
                        reads.append(len(pdf.pages))
                return []

            try:
                viewer.open_file(path)
                tab = viewer.tabs.currentWidget()
                if mode == "export":
                    fmt = next(item for item in export_formats() if item.key == "pdf")
                    with patch("tools.viewer.panel.export_document", side_effect=work):
                        viewer._export_current(tab, os.path.join(root, "out.pdf"), fmt)
                        assert started.wait(2)
                        job = tab._export_job
                        viewer._close_tab(0)
                        assert os.path.exists(path)
                        release.set()
                        assert job._done.wait(5)
                elif mode == "split":
                    viewer._toggle_manage()
                    panel = tab._manage_panel
                    with patch("tools.viewer.manage.export_pdf_parts", side_effect=work):
                        panel._split_to_files(root, 1, "part")
                        assert started.wait(2)
                        job = tab._export_job
                        viewer._close_tab(0)
                        assert os.path.exists(path)
                        release.set()
                        assert job._done.wait(5)
                else:
                    viewer._toggle_manage()
                    panel = tab._manage_panel
                    with patch("tools.viewer.manage._pages_with_orientation", side_effect=work):
                        panel._select_orientation(True)
                        assert started.wait(2)
                        job = panel._orientation_job
                        viewer._close_tab(0)
                        assert os.path.exists(path)
                        release.set()
                        assert job._done.wait(5)
                assert reads == [1]
                assert not os.path.exists(path)
            finally:
                release.set()
                viewer.close()
                viewer.deleteLater()
                _app.processEvents()
                access.discard_all_unlocked_copies()


def test_sheet_preview_metadata_keeps_unlocked_sources_until_finished():
    from tools.panels.crop_resize import CropResizePanel
    from tools.panels.impose import ImposePanel

    for mode in ("booklet", "crop_boxes"):
        started, release = threading.Event(), threading.Event()
        reads = []
        with tempfile.TemporaryDirectory() as root:
            path = _unlocked_fixture(root)
            panel = ImposePanel() if mode == "booklet" else CropResizePanel()

            def measure(*_args):
                started.set()
                if release.wait(5):
                    with pikepdf.open(path) as pdf:
                        reads.append(len(pdf.pages))
                return [] if mode == "booklet" else {}

            try:
                if mode == "booklet":
                    with patch("tools.panels.impose._booklet_page_sizes", side_effect=measure):
                        panel._request_sizes(((path, 0, 0),), ("test", path))
                        job = panel._metadata_job
                        assert started.wait(2)
                        access.discard_unlocked_copy(path)
                        assert os.path.exists(path)
                        release.set()
                        assert job._done.wait(5)
                else:
                    with patch("tools.panels.crop_resize.read_piece_boxes", side_effect=measure):
                        panel._request_preview_sizes((), {(path, 0, 0): "revision"})
                        job = panel._preview_meta_job
                        assert started.wait(2)
                        access.discard_unlocked_copy(path)
                        assert os.path.exists(path)
                        release.set()
                        assert job._done.wait(5)
                assert reads == [1]
                assert not os.path.exists(path)
            finally:
                release.set()
                panel.close()
                panel.deleteLater()
                _app.processEvents()
                access.discard_all_unlocked_copies()


def test_all_render_task_types_keep_unlocked_inputs_until_run_or_discard():
    from tools.leased_render import (LeasedPageTask, LeasedRegionTask,
                                     LeasedThumbTask, LeasedWindowTask)
    from tools.render.queue import (_PageRenderTask, _RegionRenderTask,
                                    _ThumbTask, _WindowRenderTask)

    task_types = (
        (LeasedPageTask, _PageRenderTask,
         lambda path: (0, path, 0, 0, 100, 100, 1.0)),
        (LeasedRegionTask, _RegionRenderTask,
         lambda path: (0, path, 0, 0, 1.0, (0, 0, 50, 50), None)),
        (LeasedThumbTask, _ThumbTask,
         lambda path: (0, 0, path, 0, 0, 100, None)),
        (LeasedWindowTask, _WindowRenderTask,
         lambda path: ("key", path, 0, 0, (100, 100), (0, 0, 50, 50), None)),
    )
    for task_type, base_type, arguments in task_types:
        for discard in (False, True):
            with tempfile.TemporaryDirectory() as root:
                path = _unlocked_fixture(root)
                reads = []

                def render(task):
                    with pikepdf.open(task._path) as pdf:
                        reads.append(len(pdf.pages))

                try:
                    with patch.object(base_type, "run", render):
                        task = task_type(*arguments(path))
                        access.discard_unlocked_copy(path)
                        assert os.path.exists(path)
                        if discard:
                            task._queue_discard()
                            task._queue_discard()
                        else:
                            task.run()
                        assert reads == ([] if discard else [1])
                        assert not os.path.exists(path)
                finally:
                    access.discard_all_unlocked_copies()


def test_sheet_preview_thumbnail_tasks_retain_unlocked_sources():
    from tools.panels.crop_resize import CropResizePanel
    from tools.panels.impose import ImposePanel
    from tools.render.queue import _ThumbTask

    for mode in ("booklet", "crop"):
        with tempfile.TemporaryDirectory() as root:
            path = _unlocked_fixture(root)
            panel = ImposePanel() if mode == "booklet" else CropResizePanel()
            tasks, reads = [], []

            def render(task):
                with pikepdf.open(task._path) as pdf:
                    reads.append(len(pdf.pages))

            try:
                module = "tools.panels.impose" if mode == "booklet" else "tools.panels.crop_resize"
                with patch(module + ".cached_screen_page", return_value=(None, False)), \
                     patch(module + "._render_queue.submit", side_effect=lambda task, _priority: tasks.append(task)), \
                     patch.object(_ThumbTask, "run", render):
                    if mode == "booklet":
                        panel._page_image((path, 0, 0), (100, 100), 200)
                    else:
                        panel._request_preview_image((path, 0, 0), 200)
                    assert len(tasks) == 1
                    access.discard_unlocked_copy(path)
                    assert os.path.exists(path)
                    tasks[0].run()
                    assert reads == [1]
                    assert not os.path.exists(path)
            finally:
                for task in tasks:
                    task._queue_discard()
                panel.close()
                panel.deleteLater()
                _app.processEvents()
                access.discard_all_unlocked_copies()


def test_print_preview_geometry_retains_unlocked_source():
    from pypdf import PdfReader
    from tools.printing.preview import _PrintPreview
    from tools.viewer.model import PageModel

    started, release = threading.Event(), threading.Event()
    with tempfile.TemporaryDirectory() as root:
        path = _unlocked_fixture(root)

        def delayed_reader(*args, **kwargs):
            started.set()
            assert release.wait(5)
            return PdfReader(*args, **kwargs)

        preview = None
        try:
            with patch("pypdf.PdfReader", side_effect=delayed_reader):
                preview = _PrintPreview(path, PageModel(1))
                job = preview._render_job
                assert started.wait(2)
                access.discard_unlocked_copy(path)
                assert os.path.exists(path)
                release.set()
                assert job._done.wait(5)
                assert not os.path.exists(path)
        finally:
            release.set()
            if preview is not None:
                preview.cancel_pending()
                preview.close()
                preview.deleteLater()
            _app.processEvents()
            access.discard_all_unlocked_copies()


def test_print_preview_render_retains_unlocked_source():
    from tools.printing.preview import _PrintPreview
    from tools.viewer.model import PageModel

    started, release = threading.Event(), threading.Event()
    reads = []
    with tempfile.TemporaryDirectory() as root:
        path = _unlocked_fixture(root)
        preview = None

        def delayed(source, *_args, **_kwargs):
            started.set()
            if release.wait(5):
                with pikepdf.open(source) as pdf:
                    reads.append(len(pdf.pages))
            raise RuntimeError("finish test render")

        try:
            with patch("tools.printing.preview.prepare_print_page", side_effect=delayed):
                preview = _PrintPreview(path, PageModel(1))
                deadline = time.monotonic() + 5
                while not started.is_set() and time.monotonic() < deadline:
                    _app.processEvents()
                    time.sleep(.005)
                assert started.is_set()
                job = preview._render_job
                access.discard_unlocked_copy(path)
                assert os.path.exists(path)
                release.set()
                assert job._done.wait(5)
                assert reads == [1]
                assert not os.path.exists(path)
        finally:
            release.set()
            if preview is not None:
                preview.cancel_pending()
                preview.close()
                preview.deleteLater()
            _app.processEvents()
            access.discard_all_unlocked_copies()


def test_unlocked_job_lease_released_when_submission_fails():
    with tempfile.TemporaryDirectory() as root:
        path = _unlocked_fixture(root)

        def fail(*_args, **_kwargs):
            raise RuntimeError("pool unavailable")

        try:
            access.submit_with_unlocked_sources(fail, lambda _job: None, (path,))
        except RuntimeError:
            pass
        else:
            raise AssertionError("submission failure was hidden")
        access.discard_unlocked_copy(path)
        assert not os.path.exists(path)
