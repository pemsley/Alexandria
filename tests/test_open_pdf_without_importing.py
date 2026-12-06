"""Opening a manuscript under review must leave no trace: the menu
entry hands the PDF straight to the viewer with no sidecar and does
not import, index, thumbnail, log or record it."""

import inspect
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

browse = pytest.importorskip("alexandria.browse")
MainWindow = browse.BrowserWindow


def test_opens_viewer_with_no_sidecar(monkeypatch):
    calls = []
    monkeypatch.setattr(browse.viewer, "open_viewer",
                        lambda *a: calls.append(a))
    stub = object()
    MainWindow._open_pdf_without_importing(stub, "/tmp/m.pdf")
    assert calls == [(stub, "/tmp/m.pdf", None)]


def test_handler_touches_nothing_that_imports_or_logs():
    for fn in (MainWindow._open_pdf_without_importing,
               MainWindow._on_open_pdf_no_import,
               MainWindow._on_open_pdf_no_import_chosen):
        src = inspect.getsource(fn)
        for word in ("importer", "sidecar.", "index.", "thumbnail",
                     "print(", "RecentManager"):
            assert word not in src


def test_menu_item_and_action_are_registered():
    src = open(browse.__file__).read()
    assert '"Open PDF Without Importing…", "win.open-pdf-no-import"' in src
    assert '("open-pdf-no-import"' in src


def test_chosen_file_is_opened_and_cancel_is_silent():
    from gi.repository import GLib

    opened = []

    class Win:
        def _open_pdf_without_importing(self, path):
            opened.append(path)

    class File:
        def get_path(self):
            return "/tmp/m.pdf"

    class Dlg:
        def __init__(self, result):
            self.result = result

        def open_finish(self, _res):
            if isinstance(self.result, Exception):
                raise self.result
            return self.result

    MainWindow._on_open_pdf_no_import_chosen(Win(), Dlg(File()), None)
    assert opened == ["/tmp/m.pdf"]
    MainWindow._on_open_pdf_no_import_chosen(
        Win(), Dlg(GLib.Error("dismissed")), None)
    assert opened == ["/tmp/m.pdf"]
