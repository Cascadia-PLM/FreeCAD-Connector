"""Find items across one or many designs, then fetch (port of SearchDialog).

The design scope is chosen here rather than in a separate global "context"
step, so a search can span every design an engineer is working in.
"""
from __future__ import annotations

from typing import List, Optional

from ..plm.client import CascadiaApiClient
from ..plm.config_manager import ConfigManager, DesignContext
from ..plm.context_catalog import ContextCatalog
from ..plm.file_manager import FileManager
from ..plm.logger import Logger
from ..plm.models import CascadiaItem
from ..plm.pdm_workflows import PdmWorkflows, pick_openable_file
from .async_task import run_in_background
from .design_filter import DesignFilterWidget
from .qt import QtWidgets, main_window, open_url
from .widgets import fill_table, make_table, selected_payload


class SearchDialog(QtWidgets.QDialog):
    def __init__(self, api: CascadiaApiClient, catalog: ContextCatalog, workflows: PdmWorkflows,
                 files: FileManager, config: ConfigManager, logger: Logger, prefer_design_id: Optional[str],
                 parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent or main_window())
        self._api = api
        self._catalog = catalog
        self._workflows = workflows
        self._files = files
        self._config = config
        self._logger = logger

        # Set when the user downloaded a file to open.
        self.open_local_path: Optional[str] = None
        self.opened_item: Optional[CascadiaItem] = None
        # The downloaded file is interchange geometry FreeCAD must import.
        self.open_needs_import: bool = False

        self.setWindowTitle("Search Cascadia")
        self.resize(840, 560)
        layout = QtWidgets.QVBoxLayout(self)

        self._filter = DesignFilterWidget()
        layout.addWidget(self._filter)

        row = QtWidgets.QHBoxLayout()
        self._query = QtWidgets.QLineEdit()
        self._query.setPlaceholderText("Item number or name (empty = browse)")
        self._query.returnPressed.connect(self._search)
        row.addWidget(self._query, 1)
        self._type = QtWidgets.QComboBox()
        self._type.addItems(["All types", "Part", "Document", "ChangeOrder"])
        row.addWidget(self._type)
        search_btn = QtWidgets.QPushButton("Search")
        search_btn.clicked.connect(self._search)
        row.addWidget(search_btn)
        layout.addLayout(row)

        self._table = make_table(["Design", "Item", "Rev", "Name", "Type", "State"], stretch_column=3)
        self._table.itemSelectionChanged.connect(self._on_selection)
        self._table.itemDoubleClicked.connect(lambda _i: self._open())
        layout.addWidget(self._table, 1)

        bottom = QtWidgets.QHBoxLayout()
        self._status = QtWidgets.QLabel("")
        self._status.setStyleSheet("color: gray;")
        bottom.addWidget(self._status, 1)
        self._open_btn = QtWidgets.QPushButton("Download && Open")
        self._open_btn.setEnabled(False)
        self._open_btn.clicked.connect(self._open)
        self._web_btn = QtWidgets.QPushButton("Show in Web")
        self._web_btn.setEnabled(False)
        self._web_btn.clicked.connect(self._show_in_web)
        close_btn = QtWidgets.QPushButton("Close")
        close_btn.clicked.connect(self.reject)
        bottom.addWidget(self._open_btn)
        bottom.addWidget(self._web_btn)
        bottom.addWidget(close_btn)
        layout.addLayout(bottom)

        self._prefer_design_id = prefer_design_id
        self._load_designs()
        self._query.setFocus()

    # ---- loading ----

    def _load_designs(self) -> None:
        def done(designs, error):
            if error is not None:
                self._logger.error("Design list load failed", error)
                self._status.setText(str(error))
                return
            preselect = None
            if self._prefer_design_id:
                preselect = [self._prefer_design_id]
            elif self._config.config.last_searched_design_ids:
                preselect = self._config.config.last_searched_design_ids
            self._filter.load(designs, preselect)

        run_in_background(self, lambda: self._catalog.get_designs(), done)

    # ---- search ----

    def _search(self) -> None:
        query = self._query.text().strip()
        design_ids = self._filter.selected_design_ids
        if not design_ids:
            self._status.setText("Select at least one design to search.")
            return
        type_text = self._type.currentText()
        item_type = None if type_text == "All types" else type_text
        scope = None if self._filter.all_selected else design_ids  # all selected -> let the server resolve

        if 0 < len(query) < 2:
            self._status.setText("Type at least 2 characters to search.")
            return

        if not query:
            browse_type = item_type or "Part"
            self._status.setText(f"Loading {browse_type} items…")
            work = lambda: (self._api.browse_items(browse_type, scope, limit=100),  # noqa: E731
                            f" — showing {browse_type} items; type to search")
        else:
            self._status.setText("Searching…")
            work = lambda: (self._api.search_items(query, item_type, limit=100, design_ids=scope), "")  # noqa: E731

        def done(result, error):
            if error is not None:
                self._logger.error("Search failed", error)
                self._status.setText(str(error))
                return
            items, suffix = result
            self._show_items(items)
            if not items:
                self._status.setText("No items in the selected designs." if not query
                                     else "No matches — searches item number and name.")
            else:
                self._status.setText(f"{len(items)} result(s){suffix}")
            self._config.remember_searched_designs(design_ids)

        run_in_background(self, work, done)

    def _show_items(self, items: List[CascadiaItem]) -> None:
        rows = [[i.design_code or self._filter.design_code_for(i.design_id) or "", i.item_number,
                 i.display_revision(), i.name, i.item_type, i.state or ""] for i in items]
        fill_table(self._table, rows, list(items))
        self._on_selection()

    def _on_selection(self) -> None:
        has = selected_payload(self._table) is not None
        self._open_btn.setEnabled(has)
        self._web_btn.setEnabled(has)

    # ---- actions ----

    def _open(self) -> None:
        item = selected_payload(self._table)
        if item is None:
            return
        self._open_btn.setEnabled(False)
        self._status.setText("Resolving files…")

        def work():
            design_id = item.design_id or ""
            ctx = (self._workflows.ensure_design_context(design_id) if design_id
                   else DesignContext(design_code="Unassigned"))
            files = self._workflows.list_item_files(item.id, None, ctx.main_branch_id)
            openable = pick_openable_file(files)
            if openable is None:
                return None
            native = openable.file
            local_path = self._files.get_local_path_for(ctx.design_code or "Unassigned", openable.file_name)
            self._api.download_file(native.id, local_path)
            entry = self._files.get_or_create_entry(local_path)
            entry.item_id = item.id
            entry.master_id = item.master_id
            entry.item_number = item.item_number
            entry.design_id = item.design_id
            self._files.mark_synced(entry, native.id, native.file_version, native.file_hash)
            # Imported geometry gets saved out as a native document, so it must
            # stay writable; a plain native download is read-only until checked out.
            FileManager.set_read_only(local_path, not openable.needs_import)
            return local_path, openable.needs_import

        def done(result, error):
            if error is not None:
                self._logger.error("Download & open failed", error)
                self._status.setText(str(error))
                self._open_btn.setEnabled(True)
                return
            if result is None:
                self._status.setText(f"{item.item_number} has no CAD file FreeCAD can open.")
                self._open_btn.setEnabled(True)
                return
            self.open_local_path, self.open_needs_import = result
            self.opened_item = item
            self.accept()

        run_in_background(self, work, done)

    def _show_in_web(self) -> None:
        item = selected_payload(self._table)
        if item is None:
            return
        base = {"ChangeOrder": "change-orders", "Document": "documents"}.get(item.item_type, "parts")
        open_url(f"{self._api.base_url}/{base}/{item.id}")
