"""
gui/server_dialog.py

Диалог добавления/редактирования сервера (MySQL/MSSQL).

Поля: имя, хост, порт, движок, логин, пароль. Пароль опционален
(может остаться пустым — тогда при подключении берётся глобальный
из config.ini). Кнопка «Test Connection» проверяет подключение
в фоновом потоке с введёнными реквизитами.
"""

from __future__ import annotations

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from PySide6.QtCore import QObject, Signal

from common.server_registry import (
    DEFAULT_SSH_PORT,
    ENGINE_MSSQL,
    ENGINE_MYSQL,
    ENGINE_PGSQL,
    ENGINE_SQLITE,
    SSHConfig,
    ServerSpec,
    default_port,
)
from gui import styles as theme_styles
from gui.widgets.help_icon import HelpIcon
from gui.widgets.copyable_alert import CopyableMessageBox
from gui.dialog_reset import enable_field_reset
from gui.worker_thread import WorkerHost


class _TestWorker(QObject):
    finished = Signal(bool, str, str)

    def run(self):
        from common.mssql_client import mssql
        from common.mysql_client import mysql
        from common.pgsql_client import pgsql
        from common.sqlite_client import sqlite

        if self._engine == ENGINE_MSSQL:
            client = mssql
        elif self._engine == ENGINE_PGSQL:
            client = pgsql
        elif self._engine == ENGINE_SQLITE:
            client = sqlite
        else:
            client = mysql

        extra = {}
        if self._engine == ENGINE_MYSQL and self._ssh is not None:
            extra["ssh"] = self._ssh

        ok, message = client.test_connection(
            self._host,
            self._port,
            self._user,
            self._password,
            **extra,
        )
        version = ""
        if ok:
            version = client.server_info(
                self._host,
                self._port,
                self._user,
                self._password,
                **extra,
            )
        self.finished.emit(ok, message, version)

    def set_request(self, host, port, engine, user, password, ssh=None):
        self._host = host
        self._port = port
        self._engine = engine
        self._user = user
        self._password = password
        self._ssh = ssh


class ServerDialog(QDialog):

    def __init__(self, spec: ServerSpec | None = None, parent=None) -> None:
        super().__init__(parent)

        self._spec = spec

        self.setWindowTitle(
            "Изменить сервер" if spec is not None else "Добавить сервер"
        )
        self.setMinimumWidth(380)
        self._test_host = None

        self._build_ui()

        if spec is not None:
            self._load_spec(spec)
        enable_field_reset(self)


        theme_styles.register_theme_listener(self._refresh_theme)

        theme_styles.apply_window_appearance(self)

    # ----------------------------------------------------------
    # UI
    # ----------------------------------------------------------

    def _refresh_theme(self) -> None:
        self.setStyleSheet(theme_styles.dialog_stylesheet())
        theme_styles.apply_window_appearance(self)

    def _field_label(self, text: str, help_text: str = "") -> QWidget:
        """Лейбл поля формы; при наличии help_text — с иконкой «?»."""
        row = QHBoxLayout()
        row.setSpacing(4)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(QLabel(text))
        if help_text:
            row.addWidget(HelpIcon(help_text))
        row.addStretch()
        container = QWidget()
        container.setLayout(row)
        return container

    def _build_ui(self) -> None:
        self.setStyleSheet(theme_styles.dialog_stylesheet())

        layout = QVBoxLayout(self)

        title = QLabel(
            "Изменить сервер" if self._spec is not None else "Добавить сервер"
        )
        title.setObjectName("DialogTitle")
        layout.addWidget(title)

        form = QFormLayout()

        self.ed_name = QLineEdit()
        form.addRow(
            self._field_label(
                "Имя:",
                "Необязательно. Если не заполнено, в списке "
                "отображается хост.",
            ),
            self.ed_name,
        )

        self.ed_host = QLineEdit()
        form.addRow(
            self._field_label("Хост:", "Пример: db.example.com"),
            self.ed_host,
        )

        self.cb_engine = QComboBox()
        self.cb_engine.addItem("MySQL", ENGINE_MYSQL)
        self.cb_engine.addItem("MSSQL", ENGINE_MSSQL)
        self.cb_engine.addItem("PostgreSQL", ENGINE_PGSQL)
        self.cb_engine.addItem("SQLite", ENGINE_SQLITE)
        form.addRow("Движок:", self.cb_engine)

        self.sp_port = QSpinBox()
        self.sp_port.setRange(1, 65535)
        form.addRow("Порт:", self.sp_port)

        self.ed_user = QLineEdit()
        form.addRow("Логин:", self.ed_user)

        self.ed_password = QLineEdit()
        self.ed_password.setEchoMode(QLineEdit.Password)

        self.chk_show_password = QCheckBox("Показать")
        password_row = QHBoxLayout()
        password_row.addWidget(self.ed_password, 1)
        password_row.addWidget(self.chk_show_password)
        form.addRow("Пароль:", password_row)

        layout.addLayout(form)

        # ----------------------------------------------------------
        # SSH-туннель (только MySQL)
        # ----------------------------------------------------------

        self.grp_ssh = QGroupBox("SSH-туннель")
        ssh_form = QFormLayout(self.grp_ssh)

        self.chk_ssh = QCheckBox("Подключаться через SSH")
        ssh_form.addRow(self.chk_ssh)

        ssh_hint = QLabel(
            "Хост и порт сервера БД указываются так, как их видит "
            "SSH-сервер (например, 127.0.0.1:3306)."
        )
        ssh_hint.setWordWrap(True)
        ssh_form.addRow(ssh_hint)

        self.ed_ssh_host = QLineEdit()
        self.ed_ssh_host.setPlaceholderText("ssh.example.com")
        ssh_form.addRow("SSH-хост:", self.ed_ssh_host)

        self.sp_ssh_port = QSpinBox()
        self.sp_ssh_port.setRange(1, 65535)
        self.sp_ssh_port.setValue(DEFAULT_SSH_PORT)
        ssh_form.addRow("SSH-порт:", self.sp_ssh_port)

        self.ed_ssh_user = QLineEdit()
        ssh_form.addRow("SSH-логин:", self.ed_ssh_user)

        self.ed_ssh_password = QLineEdit()
        self.ed_ssh_password.setEchoMode(QLineEdit.Password)
        self.chk_show_ssh_password = QCheckBox("Показать")
        ssh_password_row = QHBoxLayout()
        ssh_password_row.addWidget(self.ed_ssh_password, 1)
        ssh_password_row.addWidget(self.chk_show_ssh_password)
        ssh_form.addRow("SSH-пароль:", ssh_password_row)

        layout.addWidget(self.grp_ssh)

        buttons = QHBoxLayout()

        self.btn_test = QPushButton("Проверить соединение")
        buttons.addWidget(self.btn_test)
        buttons.addStretch()

        self.btn_cancel = QPushButton("Отмена")
        buttons.addWidget(self.btn_cancel)

        self.btn_save = QPushButton("Сохранить")
        self.btn_save.setObjectName("btn_primary")
        buttons.addWidget(self.btn_save)

        layout.addLayout(buttons)

        # ----------------------------------------------------------
        # Signals
        # ----------------------------------------------------------

        self.cb_engine.currentIndexChanged.connect(self._engine_changed)
        self.chk_show_password.toggled.connect(self._toggle_password)
        self.chk_ssh.toggled.connect(self._ssh_toggled)
        self.chk_show_ssh_password.toggled.connect(self._toggle_ssh_password)
        self.btn_test.clicked.connect(self._test)
        self.btn_save.clicked.connect(self._accept)
        self.btn_cancel.clicked.connect(self.reject)
        self.ed_host.returnPressed.connect(self._accept)
        self.ed_password.returnPressed.connect(self._accept)

        self._engine_changed()
        self._ssh_toggled(self.chk_ssh.isChecked())

    def _load_spec(self, spec: ServerSpec) -> None:
        self.ed_name.setText(spec.name)
        self.ed_host.setText(spec.host)
        index = self.cb_engine.findData(spec.engine)
        if index >= 0:
            self.cb_engine.setCurrentIndex(index)
        self.sp_port.setValue(spec.port)
        self.ed_user.setText(spec.user)
        self.ed_password.setText(spec.password)

        self.chk_ssh.setChecked(bool(spec.ssh_host))
        self.ed_ssh_host.setText(spec.ssh_host)
        self.sp_ssh_port.setValue(spec.ssh_port or DEFAULT_SSH_PORT)
        self.ed_ssh_user.setText(spec.ssh_user)
        self.ed_ssh_password.setText(spec.ssh_password)
        self._ssh_toggled(self.chk_ssh.isChecked())

    def _engine_changed(self) -> None:
        engine = self.cb_engine.currentData()
        self.sp_port.setValue(default_port(engine))
        is_sqlite = engine == ENGINE_SQLITE
        self.sp_port.setVisible(not is_sqlite)
        self.ed_user.setVisible(not is_sqlite)
        self.ed_password.setVisible(not is_sqlite)
        self.chk_show_password.setVisible(not is_sqlite)
        self.grp_ssh.setVisible(engine == ENGINE_MYSQL)
        if is_sqlite:
            self.ed_host.setPlaceholderText("/path/to/database.db")
        else:
            self.ed_host.setPlaceholderText("")

    def _ssh_toggled(self, checked: bool) -> None:
        for widget in (
            self.ed_ssh_host,
            self.sp_ssh_port,
            self.ed_ssh_user,
            self.ed_ssh_password,
            self.chk_show_ssh_password,
        ):
            widget.setEnabled(checked)

    def _toggle_password(self, checked: bool) -> None:
        self.ed_password.setEchoMode(
            QLineEdit.Normal if checked else QLineEdit.Password
        )

    def _toggle_ssh_password(self, checked: bool) -> None:
        self.ed_ssh_password.setEchoMode(
            QLineEdit.Normal if checked else QLineEdit.Password
        )

    # ----------------------------------------------------------
    # Test connection
    # ----------------------------------------------------------

    def _ssh_request(self) -> SSHConfig | None:
        """SSH-параметры из формы или None, если туннель выключен.

        Поднимает ValueError с понятным текстом при неполных данных.
        """
        if (
            self.cb_engine.currentData() != ENGINE_MYSQL
            or not self.chk_ssh.isChecked()
        ):
            return None

        host = self.ed_ssh_host.text().strip()
        user = self.ed_ssh_user.text().strip()
        password = self.ed_ssh_password.text()

        if not host:
            raise ValueError("Укажите SSH-хост.")
        if not user:
            raise ValueError("Укажите SSH-логин.")
        if not password:
            raise ValueError("Укажите SSH-пароль.")

        return SSHConfig(
            host=host,
            port=self.sp_ssh_port.value(),
            user=user,
            password=password,
        )

    def _test(self) -> None:
        host = self.ed_host.text().strip()

        if not host:
            self._show_error("Укажите хост сервера.")
            return

        try:
            ssh = self._ssh_request()
        except ValueError as ex:
            self._show_error(str(ex))
            return

        if self._test_host is not None and self._test_host.thread.isRunning():
            return

        self.btn_test.setEnabled(False)
        self.btn_test.setText("Проверка...")

        host = WorkerHost(_TestWorker, self)
        self._test_host = host

        host.worker.set_request(
            self.ed_host.text().strip(),
            self.sp_port.value(),
            self.cb_engine.currentData(),
            self.ed_user.text(),
            self.ed_password.text(),
            ssh,
        )
        host.worker.finished.connect(self._on_test_finished)
        host.thread.start()

    def _on_test_finished(self, ok: bool, message: str, version: str) -> None:
        self.btn_test.setEnabled(True)
        self.btn_test.setText("Проверить соединение")
        self._test_host = None

        if ok:
            text = "Соединение успешно установлено."
            if version:
                text += f"\n\nСервер: {version}"
            CopyableMessageBox.information(
                self,
                "Проверка соединения",
                text,
            )
        else:
            CopyableMessageBox.warning(
                self,
                "Проверка соединения",
                f"Не удалось установить соединение: {message}",
            )

    # ----------------------------------------------------------
    # Accept
    # ----------------------------------------------------------

    def spec(self) -> ServerSpec:
        ssh_host = ""
        ssh_port = 0
        ssh_user = ""
        ssh_password = ""
        if (
            self.cb_engine.currentData() == ENGINE_MYSQL
            and self.chk_ssh.isChecked()
        ):
            ssh_host = self.ed_ssh_host.text().strip()
            ssh_port = self.sp_ssh_port.value()
            ssh_user = self.ed_ssh_user.text().strip()
            ssh_password = self.ed_ssh_password.text()

        return ServerSpec(
            name=self.ed_name.text().strip(),
            host=self.ed_host.text().strip(),
            engine=self.cb_engine.currentData(),
            port=self.sp_port.value(),
            user=self.ed_user.text(),
            password=self.ed_password.text(),
            ssh_host=ssh_host,
            ssh_port=ssh_port,
            ssh_user=ssh_user,
            ssh_password=ssh_password,
        )

    def _accept(self) -> None:
        if not self.ed_host.text().strip():
            self._show_error("Укажите адрес сервера.")
            return

        if not self.ed_user.text().strip():
            self._show_error("Укажите пользователя для сервера.")
            return

        try:
            self._ssh_request()
        except ValueError as ex:
            self._show_error(str(ex))
            return

        self.accept()

    def _show_error(self, message: str) -> None:
        CopyableMessageBox.warning(
            self,
            "Сервер",
            message,
        )
