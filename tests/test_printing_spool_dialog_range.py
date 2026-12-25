"""Printing: spool behavior."""
from tests.support import _app
from tests.printing_support import _print_dialog


def test_print_preview_and_job_agree_on_a_bad_range():
    """The preview used to clamp an out-of-range entry while the job rejected it,
    so "5-99" on a ten-page file previewed six printable pages and then refused
    to print. Showing a job that cannot run is its own kind of lie."""
    tab, dlg = _print_dialog()
    try:
        dlg.radio_range.setChecked(True)
        dlg.range_edit.setText("5-99")
        assert dlg._get_pages() is None, "the job accepted an out-of-range request"
        assert not dlg._preview_pages(), "the preview promised pages that will not print"
        assert dlg._preview._pages == []
        assert not dlg._preview.ready_for_print()
        assert not dlg.print_btn.isEnabled()
        dlg.range_edit.setText("4-6")
        assert dlg._preview._pages == [3, 4, 5]
        assert dlg._get_pages() == [3, 4, 5]
        assert [p + 1 for p in dlg._preview_pages()] == [4, 5, 6]
    finally:
        dlg.close(); tab.deleteLater(); _app.processEvents()


def test_an_empty_range_is_refused_not_expanded_to_the_whole_file():
    """"Bereich" with an empty field used to print every page — the range
    request was silently replaced by the "all" request, and the operator got
    the whole document for a field they meant to fill in. The job and the
    preview both ask for the range instead."""
    tab, dlg = _print_dialog()
    try:
        dlg.radio_range.setChecked(True)
        dlg.range_edit.setText("")
        assert dlg._get_pages() is None, "an empty range printed the whole file"
        assert dlg.status_lbl.text(), \
            "the refusal left no word on the status line"
        assert not dlg._preview_pages(), \
            "the preview promised pages the job will not print"
        dlg.range_edit.setText("2")
        assert dlg._get_pages() == [1]
    finally:
        dlg.close(); tab.deleteLater(); _app.processEvents()

