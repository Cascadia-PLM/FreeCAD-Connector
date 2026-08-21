"""Multi-select design scope (port of DesignFilterControl), embedded in Search and Link."""
from __future__ import annotations

from typing import Iterable, List, Optional

from ..plm.context_catalog import DesignEntry
from .qt import QtCore, QtWidgets

Qt = QtCore.Qt


class DesignFilterWidget(QtWidgets.QWidget):
    selection_changed = QtCore.Signal()

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self._designs: List[DesignEntry] = []
        self._updating = False

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        head = QtWidgets.QHBoxLayout()
        title = QtWidgets.QLabel("Designs to search")
        f = title.font()
        f.setBold(True)
        title.setFont(f)
        head.addWidget(title)
        self._summary = QtWidgets.QLabel("")
        self._summary.setStyleSheet("color: gray;")
        head.addWidget(self._summary)
        head.addStretch(1)
        all_btn = QtWidgets.QPushButton("All")
        all_btn.setFixedWidth(48)
        all_btn.clicked.connect(lambda: self._set_all(True))
        none_btn = QtWidgets.QPushButton("None")
        none_btn.setFixedWidth(52)
        none_btn.clicked.connect(lambda: self._set_all(False))
        head.addWidget(all_btn)
        head.addWidget(none_btn)
        layout.addLayout(head)

        self._list = QtWidgets.QListWidget()
        self._list.setMaximumHeight(120)
        self._list.itemChanged.connect(self._on_item_changed)
        layout.addWidget(self._list)

    def load(self, designs: List[DesignEntry], preselect_design_ids: Optional[Iterable[str]] = None) -> None:
        self._designs = list(designs)
        preselect = set(preselect_design_ids or [])
        self._updating = True
        try:
            self._list.clear()
            for d in self._designs:
                d.is_selected = (not preselect) or d.id in preselect
                item = QtWidgets.QListWidgetItem(d.label)
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(Qt.CheckState.Checked if d.is_selected else Qt.CheckState.Unchecked)
                item.setData(Qt.ItemDataRole.UserRole, d.id)
                self._list.addItem(item)
        finally:
            self._updating = False
        self._update_summary()

    @property
    def selected_design_ids(self) -> List[str]:
        return [d.id for d in self._designs if d.is_selected]

    @property
    def all_selected(self) -> bool:
        return bool(self._designs) and all(d.is_selected for d in self._designs)

    def design_code_for(self, design_id: Optional[str]) -> Optional[str]:
        if not design_id:
            return None
        return next((d.code for d in self._designs if d.id == design_id), None)

    def _set_all(self, selected: bool) -> None:
        self._updating = True
        try:
            for i in range(self._list.count()):
                self._list.item(i).setCheckState(Qt.CheckState.Checked if selected else Qt.CheckState.Unchecked)
            for d in self._designs:
                d.is_selected = selected
        finally:
            self._updating = False
        self._update_summary()
        self.selection_changed.emit()

    def _on_item_changed(self, item: QtWidgets.QListWidgetItem) -> None:
        if self._updating:
            return
        design_id = item.data(Qt.ItemDataRole.UserRole)
        for d in self._designs:
            if d.id == design_id:
                d.is_selected = item.checkState() == Qt.CheckState.Checked
        self._update_summary()
        self.selection_changed.emit()

    def _update_summary(self) -> None:
        n = sum(1 for d in self._designs if d.is_selected)
        total = len(self._designs)
        self._summary.setText("(none selected)" if n == 0 else f"all {n}" if n == total else f"{n} of {total}")
