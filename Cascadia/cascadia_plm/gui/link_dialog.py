"""Attach the active document to an existing item (port of LinkDialog).

Filename matching runs across the selected designs (by-filename is
server-side unscoped and substring-fuzzy, so hits are scoped and ranked
here); manual search honours the same design scope.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import List, Optional

from ..plm.client import CascadiaApiClient
from ..plm.config_manager import ConfigManager
from ..plm.context_catalog import ContextCatalog
from ..plm.logger import Logger
from ..plm.models import CascadiaItem
from .async_task import run_in_background
from .design_filter import DesignFilterWidget
from .qt import QtWidgets, main_window
from .widgets import fill_table, make_table, select_row, selected_payload


@dataclass
class _Row:
    item: CascadiaItem
    design: str = ""
    match_kind: str = ""
    rank: int = 1


class LinkDialog(QtWidgets.QDialog):
    def __init__(self, api: CascadiaApiClient, catalog: ContextCatalog, config: ConfigManager, logger: Logger,
                 file_name: str, prefer_design_id: Optional[str],
                 parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent or main_window())
        self._api = api
        self._catalog = catalog
        self._config = config
        self._logger = logger
        self._file_name = file_name
        self._prefer_design_id = prefer_design_id
        self.selected_item: Optional[CascadiaItem] = None

        self.setWindowTitle("Link to Cascadia Item")
        self.resize(780, 540)
        layout = QtWidgets.QVBoxLayout(self)
        header = QtWidgets.QLabel(f'Find the Cascadia item for "{file_name}".')
        header.setWordWrap(True)
        layout.addWidget(header)

        self._filter = DesignFilterWidget()
        self._filter.selection_changed.connect(self._auto_match)
        layout.addWidget(self._filter)

        row = QtWidgets.QHBoxLayout()
        self._search = QtWidgets.QLineEdit(os.path.splitext(file_name)[0])
        self._search.returnPressed.connect(self._do_search)
        row.addWidget(self._search, 1)
        search_btn = QtWidgets.QPushButton("Search")
        search_btn.clicked.connect(self._do_search)
        row.addWidget(search_btn)
        layout.addLayout(row)

        self._table = make_table(["Design", "Item", "Rev", "Name", "State", "Match"], stretch_column=3)
        self._table.itemDoubleClicked.connect(lambda _i: self._on_link())
        layout.addWidget(self._table, 1)

        self._pull_props = QtWidgets.QCheckBox(
            "Write PLM values (item number, revision, state) into the FreeCAD document")
        self._pull_props.setChecked(True)
        layout.addWidget(self._pull_props)

        bottom = QtWidgets.QHBoxLayout()
        self._status = QtWidgets.QLabel("")
        self._status.setStyleSheet("color: gray;")
        bottom.addWidget(self._status, 1)
        link_btn = QtWidgets.QPushButton("Link")
        link_btn.setDefault(True)
        link_btn.clicked.connect(self._on_link)
        cancel = QtWidgets.QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        bottom.addWidget(link_btn)
        bottom.addWidget(cancel)
        layout.addLayout(bottom)

        self._load_designs()

    @property
    def pull_properties(self) -> bool:
        return self._pull_props.isChecked()

    def _load_designs(self) -> None:
        def done(designs, error):
            if error is not None:
                self._logger.error("Design list load failed", error)
                self._status.setText(str(error))
            else:
                preselect = None
                if self._prefer_design_id:
                    preselect = [self._prefer_design_id]
                elif self._config.config.last_searched_design_ids:
                    preselect = self._config.config.last_searched_design_ids
                self._filter.load(designs, preselect)
            self._auto_match()

        run_in_background(self, lambda: self._catalog.get_designs(), done)

    def _auto_match(self) -> None:
        self._status.setText("Matching by filename…")
        scope = set(self._filter.selected_design_ids)
        file_name = self._file_name

        def work():
            return self._api.get_items_by_filename(file_name)

        def done(resp, error):
            if error is not None:
                self._logger.error("Filename match failed", error)
                self._status.setText(str(error))
                return
            rows: List[_Row] = []
            fn = file_name.lower()
            for item in resp.items:
                if scope and item.design_id and item.design_id not in scope:
                    continue
                exact = any(f.item_id == item.id and ((f.original_file_name or "").lower() == fn
                                                      or (f.file_name or "").lower() == fn)
                            for f in resp.matching_files)
                rows.append(_Row(item=item,
                                 design=item.design_code or self._filter.design_code_for(item.design_id) or "",
                                 match_kind="exact filename" if exact else "similar name",
                                 rank=0 if exact else 1))
            rows.sort(key=lambda r: (r.rank, r.item.item_number))
            self._show_rows(rows)
            # Only an exact filename match inside the chosen scope is safe to
            # preselect; everything else needs a human decision.
            trusted = [i for i, r in enumerate(rows) if r.rank == 0]
            if len(trusted) == 1:
                select_row(self._table, trusted[0])
            self._status.setText("No filename matches in the selected designs — search by number or name."
                                 if not rows else "Several files share this name — pick the right item."
                                 if len(trusted) > 1 else "")

        run_in_background(self, work, done)

    def _do_search(self) -> None:
        query = self._search.text().strip()
        if len(query) < 2:
            self._status.setText("Enter a number or name to search (the list above is matched by filename)."
                                 if not query else "Type at least 2 characters to search.")
            return
        self._status.setText("Searching…")
        scope = None if self._filter.all_selected else self._filter.selected_design_ids

        def done(items, error):
            if error is not None:
                self._logger.error("Search failed", error)
                self._status.setText(str(error))
                return
            rows = [_Row(item=i, design=i.design_code or self._filter.design_code_for(i.design_id) or "",
                         match_kind="search") for i in items]
            self._show_rows(rows)
            self._status.setText("No results." if not items else f"{len(items)} result(s)")

        run_in_background(self, lambda: self._api.search_items(query, types="Part,Document", limit=50,
                                                               design_ids=scope), done)

    def _show_rows(self, rows: List[_Row]) -> None:
        fill_table(self._table, [[r.design, r.item.item_number, r.item.display_revision(), r.item.name,
                                  r.item.state or "", r.match_kind] for r in rows], [r.item for r in rows])

    def _on_link(self) -> None:
        item = selected_payload(self._table)
        if item is None:
            self._status.setText("Select an item to link.")
            return
        self.selected_item = item
        self.accept()
