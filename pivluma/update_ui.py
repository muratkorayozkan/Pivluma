"""Background update controls for the packaged desktop application."""

from pathlib import Path
from threading import Event, Thread

from PySide6.QtCore import QObject, QProcess, QTimer, Signal
from PySide6.QtWidgets import QMessageBox

from pivluma import __version__
from pivluma.updates import VERSION, check_update, prepare_update, update_error_message


class UpdateController(QObject):
    completed = Signal(int, str, object)
    CHECK_LIMIT_MS = 20_000
    DOWNLOAD_LIMIT_MS = 630_000

    def __init__(self, window, button, directory: Path, settings):
        super().__init__(window)
        self.window = window
        self.button = button
        self.directory = directory
        self.settings = settings
        self.pending = None
        self.available = None
        self.attempt = 0
        self.phase = None
        self.cancelled = None
        self.timer = QTimer(self, singleShot=True)
        self.timer.timeout.connect(self.expired)
        self.button.clicked.connect(self.activate)
        self.completed.connect(self.accept_result)
        QTimer.singleShot(1000, self, self.start)

    @staticmethod
    def preferred_executable(settings, directory: Path):
        name = settings.value("preferred_release", "", type=str)
        version, separator, identifier = name.partition("-")
        if (
            not separator or not VERSION.fullmatch(version)
            or len(identifier) != 32 or any(char not in "0123456789abcdef" for char in identifier)
            or tuple(map(int, version.split("."))) <= tuple(map(int, __version__.split(".")))
        ):
            return None
        path = directory / name / "Pivluma.exe"
        if path.is_file() and path.resolve().is_relative_to(directory.resolve()):
            return path
        return None

    def set_status(self, message):
        self.window.update_message = message
        self.window.render_update_status()

    def start(self):
        if self.phase is not None or self.pending is not None or self.available is not None:
            return
        self.begin("check", self.CHECK_LIMIT_MS, "Checking for updates…", lambda _: check_update(__version__))

    def begin(self, phase, limit, status, operation):
        self.attempt += 1
        self.phase = phase
        self.cancelled = Event()
        self.button.setEnabled(False)
        self.set_status(status)
        self.timer.start(limit)
        try:
            Thread(target=self.work, args=(self.attempt, operation, self.cancelled), daemon=True).start()
        except RuntimeError as error:
            self.accept_result(self.attempt, update_error_message(error), None)

    def work(self, attempt, operation, cancelled):
        try:
            result = operation(cancelled.is_set)
        except Exception as error:
            message, result = update_error_message(error), None
        else:
            message = ""
        if not cancelled.is_set():
            try:
                self.completed.emit(attempt, message, result)
            except RuntimeError:
                # The application may have closed while the worker was active.
                pass

    def expired(self):
        if self.phase is None:
            return
        phase = self.phase
        self.cancelled.set()
        self.accept_result(self.attempt, "Update check timed out. Try again." if phase == "check" else
                           "Update download timed out. Try again.", None)

    def accept_result(self, attempt, error, result):
        if attempt != self.attempt or self.phase is None:
            return
        self.timer.stop()
        phase, self.phase = self.phase, None
        if error:
            self.finished(error, None)
        elif phase == "download":
            self.finished("Update ready.", (self.available.version, result))
            self.available = None
        elif result is None:
            self.finished("No newer verified update found.", None)
        else:
            self.available = result
            self.finished("Update available.", None)

    def finished(self, message, pending):
        self.pending = pending
        self.window.update_action = ("Open update" if pending else "Download update" if self.available else "Check for updates")
        self.button.setEnabled(True)
        self.set_status(message)

    def activate(self):
        if self.phase is not None:
            return
        if self.pending is None:
            if self.available:
                update = self.available
                self.begin("download", self.DOWNLOAD_LIMIT_MS, "Downloading and verifying update…",
                           lambda cancelled: prepare_update(update, self.directory, cancelled=cancelled))
            else:
                self.start()
            return
        version, path = self.pending
        answer = QMessageBox.question(
            self.window, self.window.text("Pivluma update"),
            self.window.text("Version {version} is ready. Open it now?", version=version),
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        started, _ = QProcess.startDetached(str(path), ["--replace-instance"], str(path.parent))
        if started:
            self.settings.setValue("preferred_release", path.parent.name)
            self.settings.sync()
            self.window.close()
        else:
            self.set_status("Could not start the new version.")
