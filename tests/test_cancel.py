"""
Stopping a running tool.
"""
import os
import subprocess
import time

from tools.jobs import Cancelled, Progress, null_progress
from tests.support import FX, _TMP, _app, _open, _spin


class _FakeJob:
    """A Job as far as Progress is concerned."""

    def __init__(self):
        self.cancelled = False
        self.messages = []

    def report(self, message):
        self.messages.append(message)


def test_progress_is_still_just_a_reporter():
    """Every worker body takes `report` and calls it. Turning that into an
    object that also carries cancellation must not have changed how it is
    called, or forty call sites would need touching to gain the feature."""
    job = _FakeJob()
    report = Progress(job)
    report("Seite 1 …")
    report("Seite 2 …")
    assert job.messages == ["Seite 1 …", "Seite 2 …"]
    assert report.cancelled is False
    report.check()                       # must not raise
    job.cancelled = True
    assert report.cancelled is True
    try:
        report.check()
    except Cancelled:
        pass
    else:
        raise AssertionError("check() did not raise once cancelled")
    return "callable as before, and now answers whether to stop"


def test_stopping_kills_the_child_process():
    """The reason Progress.run exists.

    The heavy tools spend their minutes inside Ghostscript, so a Stop that
    cannot reach into the child is a Stop that does nothing until the child is
    finished anyway — which is the thing being escaped.
    """
    job = _FakeJob()
    report = Progress(job)

    import threading
    started = time.time()
    threading.Timer(0.4, lambda: setattr(job, "cancelled", True)).start()
    try:
        report.run(["sleep", "30"])
    except Cancelled:
        pass
    else:
        raise AssertionError("a cancelled subprocess returned normally")
    elapsed = time.time() - started
    assert elapsed < 5, f"took {elapsed:.1f}s to stop a cancelled child"

    # And it is gone, not merely abandoned to keep a core busy.
    # Our own children only: another test module may be sleeping beside us.
    leftover = subprocess.run(["pgrep", "-P", str(os.getpid()), "-f", "^sleep 30$"],
                              capture_output=True, text=True).stdout.strip()
    assert not leftover, f"sleep survived the cancel: {leftover}"
    return f"child stopped and reaped in {elapsed:.1f}s"


def test_progress_run_still_behaves_like_subprocess_run():
    """It replaced subprocess.run in five tools, so it has to return the same
    thing: a completed process with a return code and captured output."""
    report = null_progress()
    ok = report.run(["printf", "hello"], text=True)
    assert ok.returncode == 0 and ok.stdout == "hello", (ok.returncode, ok.stdout)
    bad = report.run(["sh", "-c", "echo oops >&2; exit 3"], text=True)
    assert bad.returncode == 3 and "oops" in bad.stderr, (bad.returncode, bad.stderr)

    try:
        report.run(["sleep", "30"], timeout=0.5)
    except subprocess.TimeoutExpired:
        pass
    else:
        raise AssertionError("the timeout was not honoured")
    return "return code, stdout, stderr and timeout all behave"


def test_subprocess_timeout_shorter_than_poll_interval_is_honoured():
    report = null_progress()
    report.POLL_INTERVAL = 1.0
    try:
        report.run(["sleep", "0.5"], timeout=0.05)
    except subprocess.TimeoutExpired:
        pass
    else:
        raise AssertionError("a process finishing after the deadline was accepted")


def test_communication_failure_stops_and_reaps_the_child():
    from unittest.mock import patch
    from tools.jobs import _watch

    proc = subprocess.Popen(["sleep", "30"], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    try:
        with patch.object(proc, "communicate", side_effect=ValueError("bad output")):
            try:
                _watch(proc, proc.args, None, lambda: False)
            except ValueError as exc:
                assert str(exc) == "bad output"
            else:
                raise AssertionError("communication failure was swallowed")
        assert proc.poll() is not None, "child survived the failed job"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        proc.stdout.close()
        proc.stderr.close()


def test_cancelled_job_reports_a_failed_file_recovery():
    from tools.jobs import Job, RecoveryError

    errors = []
    def work(job):
        job.cancel()
        raise RecoveryError("backup location")

    job = Job(work)
    job.signals.error.connect(errors.append)
    job.run()
    assert len(errors) == 1 and str(errors[0]) == "backup location"


def test_every_tool_that_runs_in_the_background_can_be_stopped():
    """Structural, so a panel added later is covered without anyone
    remembering: if it hands work to run_async, it must offer a way out."""
    import ast
    import os as _os

    offenders = []
    panel_dir = _os.path.join(_os.path.dirname(_os.path.dirname(
        _os.path.abspath(__file__))), "tools", "panels")
    for name in sorted(_os.listdir(panel_dir)):
        if not name.endswith(".py") or name.startswith("_"):
            continue
        source = open(_os.path.join(panel_dir, name)).read()
        if "run_async" not in source:
            continue
        tree = ast.parse(source)
        classes = [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
        if not any(any(getattr(b, "id", getattr(b, "attr", "")) == "BasePanel"
                       for b in c.bases) for c in classes):
            continue
        # The Stop button lives on BasePanel.build_action_row, so a panel that
        # overrides it without one has quietly opted out.
        overrides = [n for c in classes for n in c.body
                     if isinstance(n, ast.FunctionDef)
                     and n.name == "build_action_row"]
        for fn in overrides:
            body = ast.unparse(fn)
            if "stop_btn" not in body and "add_stop_button" not in body:
                offenders.append(f"{name}:{fn.name}")
    assert not offenders, "panels with no way to stop: " + ", ".join(offenders)
    return "no panel overrides the action row without a Stop button"


def test_stopping_an_export_writes_nothing_and_leaves_no_ghostscript():
    """End to end, on the tool that gave rise to this: press Stop mid-export
    and there must be no output file, no running Ghostscript, and the panel
    back in a state that can run again."""
    from tools.panels.export_file import ExportFilePanel

    src = os.path.join(_TMP, "cancel_src.pdf")
    if not os.path.exists(src):
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfgen import canvas
        from PIL import Image
        photo = os.path.join(_TMP, "cancel_photo.png")
        big = Image.new("RGB", (2400, 3400))
        pixels = big.load()
        for y in range(0, 3400, 2):
            for x in range(0, 2400, 2):
                pixels[x, y] = (x % 256, y % 256, (x + y) % 256)
        big.save(photo)
        w, h = A4
        c = canvas.Canvas(src, pagesize=A4)
        for _ in range(3):
            c.drawImage(photo, 0, 0, w, h); c.showPage()
        c.save()

    out = os.path.join(_TMP, "cancel_out.pdf")
    if os.path.exists(out):
        os.remove(out)

    _open(src)
    panel = ExportFilePanel()
    panel.format.setCurrentIndex(panel.format.findData("pdfx"))
    panel.save_pdf = lambda *a, **k: out
    panel.open_result = lambda *a, **k: None
    logged = []
    panel.log.log = lambda m, error=False: logged.append(str(m))
    try:
        assert not panel.stop_btn.isVisibleTo(panel), "Stop shows when idle"
        panel._safe_run()
        _spin(20)
        assert panel._async_running, "the export did not start"
        assert panel.stop_btn.isVisibleTo(panel), "no Stop button while running"

        assert panel.stop_running() is True
        for _ in range(600):
            _spin(5)
            if not panel._async_running:
                break
        assert not panel._async_running, "the export did not stop"
        assert not os.path.exists(out), "a stopped export wrote a file anyway"
        assert panel.run_btn.isEnabled(), "the panel cannot be used again"
        assert not panel.stop_btn.isVisibleTo(panel), "Stop still showing when idle"
        assert any("Abgebrochen" in m for m in logged), logged
        assert not any("Fehler" in m or "Error" in m for m in logged), \
            f"stopping was reported as a failure: {logged}"
    finally:
        panel.deleteLater(); _app.processEvents()
    return "no file, no error, and the panel is usable again"


def test_stopping_when_nothing_runs_is_harmless():
    """The button is hidden then, but a keyboard or a second click can still
    reach it, and neither should raise."""
    from tools.panels.compress import CompressPanel
    panel = CompressPanel()
    try:
        assert panel.stop_running() is False
        assert panel.stop_running() is False
    finally:
        panel.deleteLater(); _app.processEvents()
    return "returns False, does nothing"


def test_finished_signal_from_previous_job_does_not_restore_new_job():
    import threading
    from tools._base import BasePanel

    class Panel(BasePanel):
        def build_ui(self, layout):
            pass

    panel = Panel()
    release = threading.Event()
    started = threading.Event()
    completed = []

    def second(report):
        started.set()
        release.wait(5)
        report.check()
        return "second"

    def first_done(result):
        assert result == "first"
        panel.run_async(second, on_done=completed.append, busy_label="second")

    try:
        panel.run_async(lambda _report: "first", on_done=first_done, busy_label="first")
        for _ in range(500):
            _spin(2)
            if started.is_set():
                break
        assert started.is_set(), "the follow-up job did not start"
        # Drain the first job's finished signal while the second is blocked.
        _spin(50)
        assert panel._async_running and not panel.run_btn.isEnabled()
        assert panel.stop_btn.isVisibleTo(panel)
        assert panel.run_btn.text() == "second"
        assert panel.stop_running(), "the new job lost its Stop control"
        release.set()
        for _ in range(500):
            _spin(2)
            if not panel._async_running:
                break
        assert not panel._async_running and panel.run_btn.isEnabled()
        assert not completed, "a cancelled follow-up delivered its result"
    finally:
        release.set()
        panel.deleteLater(); _app.processEvents()


def test_failed_job_submission_restores_panel_controls():
    from unittest.mock import patch
    from tools._base import BasePanel

    class Panel(BasePanel):
        def build_ui(self, layout):
            pass

    panel = Panel()
    try:
        with patch("tools.jobs.submit", side_effect=RuntimeError("pool unavailable")):
            try:
                panel.run_async(lambda _report: None, on_done=lambda _result: None,
                                busy_label="working")
            except RuntimeError as exc:
                assert "pool unavailable" in str(exc)
            else:
                raise AssertionError("submission failure was hidden")
        assert not panel._async_running and panel.run_btn.isEnabled()
        assert not panel.stop_btn.isVisibleTo(panel)
    finally:
        panel.deleteLater(); _app.processEvents()


def test_failed_pool_start_does_not_leave_a_registered_job():
    from unittest.mock import patch
    from tools import jobs

    with patch.object(jobs.QThreadPool, "globalInstance") as pool:
        pool.return_value.start.side_effect = RuntimeError("pool unavailable")
        try:
            jobs.submit(lambda _job: None, name="failed-start-regression")
        except RuntimeError as exc:
            assert "pool unavailable" in str(exc)
        else:
            raise AssertionError("pool start failure was hidden")
    assert not any(job.name == "failed-start-regression" for job in jobs.active_jobs())


def test_stop_after_publication_does_not_claim_nothing_was_written():
    import threading
    from tools._base import BasePanel

    class Panel(BasePanel):
        def build_ui(self, layout):
            pass

    panel = Panel()
    published, release = threading.Event(), threading.Event()
    messages = []
    panel.log.log = lambda message, error=False: messages.append(str(message))
    output = os.path.join(_TMP, "cancel_already_published.pdf")

    def work(report):
        report.check()
        with open(output, "wb") as stream:
            stream.write(b"published")
        published.set()
        release.wait(5)

    try:
        panel.run_async(work, on_done=lambda _result: None)
        assert published.wait(2)
        assert panel.stop_running()
        release.set()
        for _ in range(500):
            _spin(2)
            if not panel._async_running:
                break
        assert not panel._async_running
        assert os.path.exists(output)
        assert any("Ausgabedatei" in message for message in messages), messages
        assert not any("nichts geschrieben" in message for message in messages), messages
    finally:
        release.set()
        panel.deleteLater(); _app.processEvents()
        if os.path.exists(output):
            os.remove(output)


def test_queued_job_callbacks_ignore_a_deleted_panel():
    import threading
    from PyQt6 import sip
    from tools._base import BasePanel

    class Panel(BasePanel):
        def build_ui(self, layout):
            pass

    panel = Panel()
    started, release = threading.Event(), threading.Event()
    callbacks = []

    def work(report):
        started.set()
        release.wait(5)
        report("late progress")
        return "late result"

    try:
        panel.run_async(work, on_done=lambda result: callbacks.append(result),
                        on_progress=lambda message: callbacks.append(message))
        job = panel._async_job
        assert started.wait(2)
        sip.delete(panel)
        release.set()
        for _ in range(500):
            _spin(2)
            if job.is_finished:
                break
        assert job.is_finished
        _spin(20)
        assert callbacks == [], "a deleted panel received a job callback"
    finally:
        release.set()
        if not sip.isdeleted(panel):
            sip.delete(panel)


def test_workers_never_destroy_the_objects_they_report_through():
    """The native crash in QObject::event: once a job was finished the next
    submit() pruned it, the worker held the last reference, and its signal
    object died on the pool thread while the GUI thread was still delivering
    `finished`. The render thread did the same for a closed view's task."""
    import threading
    import weakref
    from tests.support import _app, _wait_for
    from tools import jobs
    from tools.render.queue import _ThumbSignals, _render_queue

    freed = []

    def watch(obj, name):
        weakref.finalize(obj, lambda: freed.append((name, threading.current_thread())))

    leaving, leave = threading.Event(), threading.Event()
    finished = []

    def cleanup():
        # The next submit() runs while this one is still on its way out.
        job_ref()._done.set()
        leaving.set()
        leave.wait(5)

    job = jobs.submit(lambda job: None, name="lifetime", on_cleanup=cleanup,
                      on_finished=lambda: finished.append(True))
    job_ref = weakref.ref(job)
    watch(job.signals, "job")
    del job
    assert leaving.wait(5)
    jobs.submit(lambda job: None, name="pruner")
    leave.set()

    class Task:
        def __init__(self):
            self.signals = _ThumbSignals()
            watch(self.signals, "render")

        def cancel(self):
            pass

        def run(self):
            pass

    _render_queue.submit(Task(), 0)
    assert _wait_for(lambda: len(freed) == 2), freed
    assert finished == [True], "the pruned job lost its last signal"
    assert all(thread is threading.main_thread() for _name, thread in freed), freed
    _app.processEvents()
