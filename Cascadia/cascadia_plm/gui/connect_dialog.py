"""First-run sign-in (port of ConnectDialog).

Email/password -> mint API key -> credential store, or paste an existing
csc_ key. On success the client is authenticated and the credential stored.
"""
from __future__ import annotations

import platform
from typing import Optional

from ..plm.client import CascadiaApiClient
from ..plm.config_manager import ConfigManager
from ..plm.credential_store import CredentialStore
from ..plm.logger import Logger
from ..plm.models import CascadiaApiError, UserInfo
from .async_task import run_in_background
from .qt import QtWidgets, main_window
from .widgets import StatusLabel


class ConnectDialog(QtWidgets.QDialog):
    def __init__(self, api: CascadiaApiClient, config: ConfigManager, credentials: CredentialStore,
                 logger: Logger, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent or main_window())
        self._api = api
        self._config = config
        self._credentials = credentials
        self._logger = logger
        self.connected_user: Optional[UserInfo] = None

        self.setWindowTitle("Connect to Cascadia PLM")
        self.setMinimumWidth(440)
        layout = QtWidgets.QVBoxLayout(self)

        layout.addWidget(QtWidgets.QLabel("Server URL"))
        self._server = QtWidgets.QLineEdit(config.config.cascadia_url)
        layout.addWidget(self._server)

        self._tabs = QtWidgets.QTabWidget()
        sign_in = QtWidgets.QWidget()
        si = QtWidgets.QVBoxLayout(sign_in)
        si.addWidget(QtWidgets.QLabel("Email"))
        self._email = QtWidgets.QLineEdit()
        si.addWidget(self._email)
        si.addWidget(QtWidgets.QLabel("Password"))
        self._password = QtWidgets.QLineEdit()
        self._password.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
        si.addWidget(self._password)
        hint = QtWidgets.QLabel("Signing in creates a personal API key for this machine and stores it in the "
                                "system credential store (Windows Credential Manager). Your password is not saved.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: gray;")
        si.addWidget(hint)
        self._tabs.addTab(sign_in, "Sign in")

        key_tab = QtWidgets.QWidget()
        kt = QtWidgets.QVBoxLayout(key_tab)
        kt.addWidget(QtWidgets.QLabel("Paste an existing API key (csc_…)"))
        self._api_key = QtWidgets.QLineEdit()
        self._api_key.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
        kt.addWidget(self._api_key)
        hint2 = QtWidgets.QLabel("Create one in the Cascadia web app or ask an administrator.")
        hint2.setWordWrap(True)
        hint2.setStyleSheet("color: gray;")
        kt.addWidget(hint2)
        kt.addStretch(1)
        self._tabs.addTab(key_tab, "API key")
        layout.addWidget(self._tabs)

        self._status = StatusLabel()
        layout.addWidget(self._status)

        row = QtWidgets.QHBoxLayout()
        row.addStretch(1)
        self._connect_btn = QtWidgets.QPushButton("Connect")
        self._connect_btn.setDefault(True)
        self._connect_btn.clicked.connect(self._on_connect)
        cancel = QtWidgets.QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        row.addWidget(self._connect_btn)
        row.addWidget(cancel)
        layout.addLayout(row)

        self._email.setFocus()

    def _on_connect(self) -> None:
        server_url = self._server.text().strip().rstrip("/")
        if not server_url:
            self._status.show_error("Enter the Cascadia server URL.")
            return
        use_sign_in = self._tabs.currentIndex() == 0
        email = self._email.text().strip()
        password = self._password.text()
        pasted_key = self._api_key.text().strip()
        if use_sign_in and (not email or not password):
            self._status.show_error("Enter email and password.")
            return
        if not use_sign_in and not pasted_key:
            self._status.show_error("Paste an API key.")
            return

        self._connect_btn.setEnabled(False)
        self._status.show_info("Connecting…")
        api = self._api
        api.set_server(server_url)

        def work():
            if use_sign_in:
                key_name = f"FreeCAD Add-in — {platform.node()}"
                api_key, key_id, _user = api.login_and_mint_key(email, password, key_name)
            else:
                api_key, key_id = pasted_key, None
            api.set_api_key(api_key)
            perms = api.get_permissions()
            return api_key, key_id, perms.user

        def done(result, error):
            self._connect_btn.setEnabled(True)
            if error is not None:
                api.clear_api_key()
                if isinstance(error, CascadiaApiError):
                    self._logger.warning(f"Connect failed: {error.code} {error.message}")
                    msg = {
                        "AUTH_INVALID_CREDENTIALS": "Invalid email or password.",
                        "AUTH_ACCOUNT_LOCKED": "Account locked — too many failed attempts. Try again in 15 minutes.",
                        "UNREACHABLE": f"Cannot reach the server. Is Cascadia running at {server_url}?",
                        "AUTH_REQUIRED": "The server rejected this API key.",
                    }.get(error.code, error.message)
                else:
                    self._logger.error("Connect failed", error)
                    msg = str(error)
                self._status.show_error(msg)
                return
            api_key, key_id, user = result
            self.connected_user = user
            try:
                self._credentials.save(server_url, api_key, key_id)
            except Exception as ex:  # noqa: BLE001
                self._logger.warning(f"Could not store credential: {ex}")
                self._status.show_error(f"Connected, but the API key could not be stored: {ex}")
            self._config.config.cascadia_url = server_url
            self._config.save()
            self._logger.info(f"Connected to {server_url} as {user.email if user else '(unknown)'}")
            self.accept()

        run_in_background(self, work, done)
