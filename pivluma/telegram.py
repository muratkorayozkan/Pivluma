"""Opt-in Telegram delivery via a user's own bot."""
import base64
import ctypes
import json
import re
import secrets
import sys
from ctypes import wintypes
from time import monotonic

from PySide6.QtCore import QObject, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkRequest
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit, QPushButton,
)

KEY = "phone/telegram"
EVENTS = {
    "price": "Price threshold alerts", "news": "New headlines",
    "band": "Close outside forecast band", "daily": "Scheduled analyses",
}
TOKEN = re.compile(r"[0-9]{5,20}:[A-Za-z0-9_-]{20,100}")


class Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]


def dpapi(data, protect):
    if sys.platform != "win32":
        raise OSError("Windows credential protection is unavailable.")
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32")
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    action = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    action.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                       ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    action.restype = wintypes.BOOL
    buffer = ctypes.create_string_buffer(data)
    input_blob = Blob(len(data), ctypes.addressof(buffer))
    output_blob = Blob()
    try:
        if not action(ctypes.byref(input_blob), None, None, None, None, 1, ctypes.byref(output_blob)):
            raise ctypes.WinError(ctypes.get_last_error())
        return ctypes.string_at(output_blob.data, output_blob.size)
    finally:
        if output_blob.data:
            if not protect:
                ctypes.memset(output_blob.data, 0, output_blob.size)
            kernel.LocalFree(output_blob.data)
        ctypes.memset(buffer, 0, len(data))


def pairing_link(payload, code):
    result = payload.get("result")
    username = result.get("username", "") if isinstance(result, dict) else ""
    if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
        return None
    return QUrl(f"https://t.me/{username}?start={code}")


def paired_chat(payload, code):
    nonce = code.removeprefix("/start ")
    for update in reversed(payload.get("result", [])):
        message = update.get("message", {})
        chat = message.get("chat", {})
        parts = message.get("text", "").split()
        exact = parts == [nonce] or parts == ["/start", nonce]
        if (chat.get("type") == "private" and exact
                and type(chat.get("id")) is int and chat["id"] > 0):
            return chat["id"]
    return None


def result_status(code, payload):
    if code == 200 and payload.get("ok") is True:
        return ""
    if code in (401, 404):
        return "Telegram rejected the bot token."
    if code in (400, 403):
        return "Telegram could not reach the chat. Start the bot and pair again."
    if code == 409:
        return "Telegram updates are in use. Use a dedicated bot for Pivluma."
    if code == 429:
        return "Telegram rate limit reached. Try again later."
    return "Telegram could not be reached."


class Telegram(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.network = QNetworkAccessManager(self)
        self.pending = set()
        self.config = {}
        self.load_failed = False
        self.retry_at = 0.

    def load(self):
        self.config = {}
        self.load_failed = False
        settings = self.window.settings
        if settings is None:
            return
        raw = settings.value(KEY, "", type=str)
        if not raw:
            return
        try:
            config = json.loads(dpapi(base64.b64decode(raw, validate=True), False))
            if TOKEN.fullmatch(config["token"]) and type(config["chat"]) is int and config["chat"] > 0:
                self.config = config
            else:
                self.load_failed = True
        except (OSError, ValueError, TypeError, KeyError):
            self.load_failed = True

    def save(self, config):
        settings = self.window.settings
        if settings is None:
            raise OSError()
        if config:
            settings.setValue(KEY, base64.b64encode(dpapi(json.dumps(config).encode(), True)).decode("ascii"))
        else:
            settings.remove(KEY)
        settings.sync()
        if settings.status() != settings.Status.NoError:
            raise OSError()
        self.cancel()
        self.config = config
        self.load_failed = False

    def cancel(self):
        for reply in tuple(self.pending):
            self.pending.remove(reply)
            reply.abort()

    def request(self, token, method, data, callback):
        if not TOKEN.fullmatch(token) or method not in {"getMe", "getUpdates", "sendMessage"}:
            callback("Enter a valid Telegram bot token.", {})
            return
        if monotonic() < self.retry_at:
            callback("Telegram rate limit reached. Try again later.", {})
            return
        if len(self.pending) >= 4:
            callback("Telegram is busy. Try again later.", {})
            return
        req = QNetworkRequest(QUrl(f"https://api.telegram.org/bot{token}/{method}"))
        req.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute,
                         QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        req.setAttribute(QNetworkRequest.Attribute.CacheSaveControlAttribute, False)
        req.setHeader(QNetworkRequest.KnownHeaders.ContentTypeHeader, "application/json")
        req.setTransferTimeout(12000)
        reply = self.network.post(req, json.dumps(data).encode())
        self.pending.add(reply)

        def finish():
            reply.deleteLater()
            if reply not in self.pending:
                return
            self.pending.remove(reply)
            code = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            payload = {}
            if reply.bytesAvailable() <= 1_000_000:
                try:
                    parsed = json.loads(bytes(reply.readAll()))
                    if isinstance(parsed, dict):
                        payload = parsed
                except ValueError:
                    pass
            if code == 429:
                params = payload.get("parameters")
                delay = params.get("retry_after", 30) if isinstance(params, dict) else 30
                self.retry_at = monotonic() + min(3600, max(1, delay if type(delay) is int else 30))
            callback(result_status(code, payload), payload)

        reply.finished.connect(finish)

    def send(self, kind, message):
        cfg = self.config
        if cfg.get("enabled") and kind in cfg.get("events", ()) and monotonic() >= self.retry_at:
            self.deliver(cfg, message, lambda error, _: self.window.statusBar().showMessage(
                self.window.text(error), 10000) if error else None)

    def deliver(self, config, message, callback):
        self.request(config["token"], "sendMessage", {"chat_id": config["chat"], "text": f"Pivluma · {message}"},
                     callback)


def phone_dialog(window, parent):
    telegram = window.telegram
    dialog = QDialog(parent)
    dialog.setWindowTitle(window.text("Phone notifications"))
    form = QFormLayout(dialog)
    token = QLineEdit()
    token.setEchoMode(QLineEdit.EchoMode.Password)
    token.setMaxLength(128)
    def update_token_hint():
        token.setPlaceholderText(window.text("Saved securely in Windows") if telegram.config else "")
    update_token_hint()
    form.addRow(window.text("Telegram bot token"), token)
    note = QLabel(window.text("Create a dedicated bot with BotFather. Open the bot in Telegram and send the code below."))
    note.setWordWrap(True)
    form.addRow(note)
    code = "/start pivluma_" + secrets.token_hex(8)
    command = QLineEdit(code)
    command.setReadOnly(True)
    form.addRow(window.text("Pairing code"), command)
    launch = QPushButton(window.text("Open correct bot in Telegram"))
    copy = QPushButton(window.text("Copy pairing command"))
    form.addRow(launch, copy)
    pair = QPushButton(window.text("Find my Telegram chat"))
    form.addRow(pair)
    enabled = QCheckBox(window.text("Enable Telegram notifications"))
    enabled.setChecked(bool(telegram.config.get("enabled")))
    form.addRow(enabled)
    checks = {}
    for kind, label in EVENTS.items():
        checks[kind] = QCheckBox(window.text(label))
        checks[kind].setChecked(kind in telegram.config.get("events", ["price", "band", "daily"]))
        form.addRow(checks[kind])
    def saved_status():
        if telegram.load_failed:
            return "Windows could not load the saved Telegram connection. Pair again."
        if not telegram.config:
            return "No Telegram chat paired."
        if not telegram.config.get("enabled"):
            return "Telegram connection saved. Notifications are disabled."
        return "Telegram connection saved. Notifications are enabled."

    status = QLabel(window.text(saved_status()))
    status.setWordWrap(True)
    form.addRow(status)
    test = QPushButton(window.text("Send test notification"))
    remove = QPushButton(window.text("Remove Telegram connection"))
    form.addRow(test)
    form.addRow(remove)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Close)
    form.addRow(buttons)
    paired = telegram.config.copy()
    closed = False

    def show_status(message):
        if not closed:
            status.setText(window.text(message))

    def persist(connection):
        try:
            telegram.save(dict(connection, enabled=enabled.isChecked(),
                               events=[kind for kind, box in checks.items() if box.isChecked()]) if connection else {})
        except OSError:
            show_status("Windows could not save the Telegram connection.")
            return False
        update_token_hint()
        show_status(saved_status())
        return True

    def open_bot():
        entered = token.text().strip() or paired.get("token", "")
        launch.setEnabled(False)

        def checked(error, payload):
            if closed:
                return
            launch.setEnabled(True)
            link = pairing_link(payload, code.removeprefix("/start ")) if not error else None
            if link is None:
                show_status(error or "Telegram did not return the bot username.")
            elif QDesktopServices.openUrl(link):
                show_status("Press Start in the bot chat, then select Find my Telegram chat.")
            else:
                show_status("Could not open Telegram. Use the copied command in the bot's private chat.")

        telegram.request(entered, "getMe", {}, checked)

    def pair_chat():
        entered = token.text().strip() or paired.get("token", "")
        pair.setEnabled(False)
        remove.setEnabled(False)

        def found(error, payload):
            if closed:
                return
            pair.setEnabled(True)
            remove.setEnabled(True)
            if error:
                show_status(error)
                return
            chat = paired_chat(payload, code)
            if chat is None:
                show_status("Pairing code not found. Open the correct bot or send the copied command in its private chat.")
                return
            candidate = {"token": entered, "chat": chat}
            if persist(candidate):
                paired.update(candidate)
                token.clear()
        telegram.request(entered, "getUpdates", {"allowed_updates": ["message"], "limit": 100, "timeout": 0}, found)

    def test_message():
        if not paired:
            show_status("No Telegram chat paired.")
            return
        test.setEnabled(False)
        def result(error, _):
            if not closed:
                test.setEnabled(True)
                show_status(error or "Telegram accepted the test notification.")
                if not error:
                    status.setText(status.text() + " " + window.text(saved_status()))
        telegram.deliver(paired, window.text("Test notification"), result)

    def save():
        if not paired and enabled.isChecked():
            show_status("No Telegram chat paired.")
            return
        if persist(paired):
            dialog.accept()

    def forget():
        paired.clear()
        token.clear()
        enabled.setChecked(False)
        show_status("Connection will be removed when you save.")

    def save_preference(_):
        if paired:
            persist(paired)

    enabled.clicked.connect(save_preference)
    for box in checks.values():
        box.clicked.connect(save_preference)
    launch.clicked.connect(open_bot)
    copy.clicked.connect(lambda: QApplication.clipboard().setText(code))
    pair.clicked.connect(pair_chat)
    test.clicked.connect(test_message)
    remove.clicked.connect(forget)
    buttons.accepted.connect(save)
    buttons.rejected.connect(dialog.reject)
    try:
        dialog.exec()
    finally:
        closed = True
        dialog.deleteLater()
