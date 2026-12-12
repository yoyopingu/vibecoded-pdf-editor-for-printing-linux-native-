"""Measured print preparation progress, independent of the dialog."""
from dataclasses import dataclass

from tools.i18n import tr


@dataclass(frozen=True)
class PageProgress:
    phase: str
    page: int
    position: int
    total: int
    completed: int
    steps: int
    stage: str
    sheet: bool = False


def page_update(report, phase, pages, index, stage, completed=0, steps=1, *, sheet=False):
    if report is not None and index < len(pages):
        report(PageProgress(phase, pages[index] + 1, index + 1, len(pages),
                            completed, steps, tr(stage), sheet))
