"""Sensitive temporary files must not be swept from a live instance."""
import os
import subprocess
import sys
import tempfile
from unittest.mock import patch

import pikepdf
import tools._base as base
import tools.pdf_access as access
from tools.temp_ownership import abandoned_by_dead_process


def test_sweep_preserves_live_and_unknown_owners_and_removes_dead_owners():
    with tempfile.TemporaryDirectory() as root:
        views = os.path.join(root, "views")
        unlocked = os.path.join(root, "unlocked")
        os.mkdir(views)
        os.mkdir(unlocked)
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
