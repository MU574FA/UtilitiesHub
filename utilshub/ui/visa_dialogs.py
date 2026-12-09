"""Windows of the Visa Tracker: person form, contact log, page picker, multi-visa PDF review/import, spreadsheet import,
candidate info popup, message templates.

Every dialog is non-blocking: it gets a callback and calls it when the user confirms (so it is easy to test).
`tool` is the VisaTracker (it provides app, store, policy(), today(), fmt() ...).
"""
from __future__ import annotations

from ._visa_common import DateField, _bind_close, _grab, make_choice, show_candidate_info_popup
from ._visa_import import (
    AUTO_CHOICES,
    ImportDialog,
    KindDialog,
    TemplateDialog,
    VisaImportItem,
    VisaPdfImportDialog,
)
from ._visa_person import FollowupDialog, PersonDialog
from ._visa_picker import PagePicker, PagePreview, PickResult
from .thumbs import ThumbGrid
from .widgets import ask_text, confirm, error, info, modal

__all__ = [
    "AUTO_CHOICES",
    "DateField",
    "FollowupDialog",
    "ImportDialog",
    "KindDialog",
    "PagePicker",
    "PagePreview",
    "PersonDialog",
    "PickResult",
    "TemplateDialog",
    "ThumbGrid",
    "VisaImportItem",
    "VisaPdfImportDialog",
    "_bind_close",
    "_grab",
    "ask_text",
    "confirm",
    "error",
    "info",
    "make_choice",
    "modal",
    "show_candidate_info_popup",
]
