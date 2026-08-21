"""Settings (port of SettingsDialog): General / Check-in / Property mapping tabs + Sign out."""
from __future__ import annotations

from typing import Optional

from ..plm.client import CascadiaApiClient
from ..plm.config_manager import BOTH, DIRECTIONS, TO_FREECAD, TO_PLM, ConfigManager, PropertyMapping
from ..plm.credential_store import CredentialStore
from ..plm.logger import Logger
from .qt import QtCore, QtWidgets, ask_yes_no_cancel, main_window


class SettingsDialog(QtWidgets.QDialog):
    def __init__(self, config: ConfigManager, api: CascadiaApiClient, credentials: CredentialStore,
                 logger: Logger, signed_in_as: Optional[str], parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent or main_window())
        self._config = config
        self._api = api
        self._credentials = credentials
        self._logger = logger
        self.signed_out = False

        c = config.config
        self.setWindowTitle("Cascadia Settings")
        self.resize(580, 560)
        layout = QtWidgets.QVBoxLayout(self)
        tabs = QtWidgets.QTabWidget()
        layout.addWidget(tabs)

        # ---- General ----
        general = QtWidgets.QWidget()
        g = QtWidgets.QVBoxLayout(general)
        g.addWidget(QtWidgets.QLabel("Server URL"))
        self._server = QtWidgets.QLineEdit(c.cascadia_url)
        g.addWidget(self._server)
        self._signed_in = QtWidgets.QLabel(f"Signed in as {signed_in_as}" if signed_in_as else "Not connected")
        self._signed_in.setStyleSheet("color: gray;")
        g.addWidget(self._signed_in)
        self._sign_out = QtWidgets.QPushButton("Sign out…")
        self._sign_out.setEnabled(signed_in_as is not None)
        self._sign_out.clicked.connect(self._on_sign_out)
        so_row = QtWidgets.QHBoxLayout()
        so_row.addWidget(self._sign_out)
        so_row.addStretch(1)
        g.addLayout(so_row)
        g.addWidget(_separator())
        g.addWidget(QtWidgets.QLabel("Local workspace folder"))
        ws_row = QtWidgets.QHBoxLayout()
        self._workspace = QtWidgets.QLineEdit(c.workspace_root)
        browse = QtWidgets.QPushButton("Browse…")
        browse.clicked.connect(self._browse_workspace)
        ws_row.addWidget(self._workspace)
        ws_row.addWidget(browse)
        g.addLayout(ws_row)
        g.addWidget(_separator())
        self._auto_sync = QtWidgets.QCheckBox("Sync properties to Cascadia on every save")
        self._auto_sync.setChecked(c.auto_sync_on_save)
        g.addWidget(self._auto_sync)
        self._prompt_close = QtWidgets.QCheckBox("Prompt to check in when closing a checked-out document")
        self._prompt_close.setChecked(c.check_in_prompt_on_close)
        g.addWidget(self._prompt_close)
        g.addStretch(1)
        tabs.addTab(general, "General")

        # ---- Check-in ----
        checkin = QtWidgets.QWidget()
        ci = QtWidgets.QVBoxLayout(checkin)
        self._sync_props = QtWidgets.QCheckBox("Sync properties")
        self._sync_props.setChecked(c.sync_properties_on_check_in)
        self._update_bom = QtWidgets.QCheckBox("Update BOM (assemblies)")
        self._update_bom.setChecked(c.update_bom_on_check_in)
        self._export_step = QtWidgets.QCheckBox("Export STEP for the web 3D viewer")
        self._export_step.setChecked(c.export_step_on_check_in)
        self._thumbnail = QtWidgets.QCheckBox("Upload preview thumbnail")
        self._thumbnail.setChecked(c.upload_thumbnail_on_check_in)
        self._make_primary = QtWidgets.QCheckBox("Make the checked-in FreeCAD file the item's primary CAD model")
        self._make_primary.setChecked(c.make_freecad_file_primary)
        for w in (self._sync_props, self._update_bom, self._export_step, self._thumbnail, self._make_primary):
            ci.addWidget(w)
        mq_row = QtWidgets.QHBoxLayout()
        mq_row.addWidget(QtWidgets.QLabel("STEP mesh quality:"))
        self._mesh_quality = QtWidgets.QComboBox()
        self._mesh_quality.addItems(["preview", "standard", "high"])
        idx = self._mesh_quality.findText(c.step_mesh_quality)
        self._mesh_quality.setCurrentIndex(idx if idx >= 0 else 1)
        mq_row.addWidget(self._mesh_quality)
        mq_row.addStretch(1)
        ci.addLayout(mq_row)
        mu_row = QtWidgets.QHBoxLayout()
        mu_row.addWidget(QtWidgets.QLabel("Max upload size (MB):"))
        self._max_upload = QtWidgets.QSpinBox()
        self._max_upload.setRange(1, 100000)
        self._max_upload.setValue(int(c.max_upload_size_mb))
        mu_row.addWidget(self._max_upload)
        mu_row.addStretch(1)
        ci.addLayout(mu_row)
        ci.addStretch(1)
        tabs.addTab(checkin, "Check-in")

        # ---- Property mapping ----
        mapping = QtWidgets.QWidget()
        m = QtWidgets.QVBoxLayout(mapping)
        hint = QtWidgets.QLabel("Maps FreeCAD document properties (Label, Comment, Company, … or any Meta key; "
                                "Material and Mass come from the model) to Cascadia fields. Revision and State "
                                "always flow PLM → FreeCAD (server-assigned).")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: gray;")
        m.addWidget(hint)
        self._grid = QtWidgets.QTableWidget(0, 3)
        self._grid.setHorizontalHeaderLabels(["FreeCAD property", "Cascadia field", "Direction"])
        self._grid.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Stretch)
        self._grid.verticalHeader().setVisible(False)
        m.addWidget(self._grid)
        for pm in c.property_mappings:
            self._add_mapping_row(pm)
        btn_row = QtWidgets.QHBoxLayout()
        add_btn = QtWidgets.QPushButton("Add row")
        add_btn.clicked.connect(lambda: self._add_mapping_row(PropertyMapping("", "", TO_PLM)))
        del_btn = QtWidgets.QPushButton("Remove selected")
        del_btn.clicked.connect(self._remove_mapping_row)
        reset_btn = QtWidgets.QPushButton("Reset to defaults")
        reset_btn.clicked.connect(self._reset_mappings)
        btn_row.addWidget(add_btn)
        btn_row.addWidget(del_btn)
        btn_row.addWidget(reset_btn)
        btn_row.addStretch(1)
        m.addLayout(btn_row)
        tabs.addTab(mapping, "Property mapping")

        # ---- buttons ----
        row = QtWidgets.QHBoxLayout()
        row.addStretch(1)
        save = QtWidgets.QPushButton("Save")
        save.setDefault(True)
        save.clicked.connect(self._on_save)
        cancel = QtWidgets.QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        row.addWidget(save)
        row.addWidget(cancel)
        layout.addLayout(row)

    # ---- mapping grid ----

    def _add_mapping_row(self, pm: PropertyMapping) -> None:
        r = self._grid.rowCount()
        self._grid.insertRow(r)
        self._grid.setItem(r, 0, QtWidgets.QTableWidgetItem(pm.freecad_property))
        self._grid.setItem(r, 1, QtWidgets.QTableWidgetItem(pm.cascadia_field))
        combo = QtWidgets.QComboBox()
        combo.addItems(list(DIRECTIONS))
        combo.setCurrentText(pm.direction if pm.direction in DIRECTIONS else TO_PLM)
        self._grid.setCellWidget(r, 2, combo)

    def _remove_mapping_row(self) -> None:
        rows = sorted({i.row() for i in self._grid.selectedIndexes()}, reverse=True)
        for r in rows:
            self._grid.removeRow(r)

    def _reset_mappings(self) -> None:
        from ..plm.config_manager import default_property_mappings

        self._grid.setRowCount(0)
        for pm in default_property_mappings():
            self._add_mapping_row(pm)

    def _collect_mappings(self):
        out = []
        for r in range(self._grid.rowCount()):
            prop = (self._grid.item(r, 0).text() if self._grid.item(r, 0) else "").strip()
            fld = (self._grid.item(r, 1).text() if self._grid.item(r, 1) else "").strip()
            combo = self._grid.cellWidget(r, 2)
            direction = combo.currentText() if isinstance(combo, QtWidgets.QComboBox) else TO_PLM
            if prop and fld:
                out.append(PropertyMapping(prop, fld, direction if direction in DIRECTIONS else TO_PLM))
        return out

    # ---- actions ----

    def _browse_workspace(self) -> None:
        path = QtWidgets.QFileDialog.getExistingDirectory(self, "Local workspace folder", self._workspace.text())
        if path:
            self._workspace.setText(path)

    def _on_sign_out(self) -> None:
        answer = ask_yes_no_cancel(
            "Sign out of Cascadia?\n\nYes — sign out and revoke this machine's API key on the server.\n"
            "No — sign out but keep the key valid.", self, "Sign out")
        if answer == "cancel":
            return
        server_url = self._config.config.cascadia_url
        if answer == "yes":
            stored = None
            try:
                stored = self._credentials.load(server_url)
            except Exception as ex:  # noqa: BLE001
                self._logger.warning(f"Credential load failed: {ex}")
            if stored is not None and stored.key_id:
                try:
                    self._api.revoke_api_key(stored.key_id)
                except Exception as ex:  # noqa: BLE001
                    self._logger.warning(f"Key revocation failed: {ex}")
        try:
            self._credentials.delete(server_url)
        except Exception as ex:  # noqa: BLE001
            self._logger.warning(f"Credential delete failed: {ex}")
        self._api.clear_api_key()
        self.signed_out = True
        self._signed_in.setText("Not connected")
        self._sign_out.setEnabled(False)

    def _on_save(self) -> None:
        c = self._config.config
        c.cascadia_url = self._server.text().strip().rstrip("/") or c.cascadia_url
        c.workspace_root = self._workspace.text().strip() or c.workspace_root
        c.auto_sync_on_save = self._auto_sync.isChecked()
        c.check_in_prompt_on_close = self._prompt_close.isChecked()
        c.sync_properties_on_check_in = self._sync_props.isChecked()
        c.update_bom_on_check_in = self._update_bom.isChecked()
        c.export_step_on_check_in = self._export_step.isChecked()
        c.upload_thumbnail_on_check_in = self._thumbnail.isChecked()
        c.make_freecad_file_primary = self._make_primary.isChecked()
        c.step_mesh_quality = self._mesh_quality.currentText()
        c.max_upload_size_mb = int(self._max_upload.value())
        c.property_mappings = self._collect_mappings()
        self._config.save()
        self.accept()


def _separator() -> QtWidgets.QFrame:
    line = QtWidgets.QFrame()
    line.setFrameShape(QtWidgets.QFrame.Shape.HLine)
    line.setFrameShadow(QtWidgets.QFrame.Shadow.Sunken)
    return line


__all__ = ["SettingsDialog", "TO_PLM", "TO_FREECAD", "BOTH", "QtCore"]
