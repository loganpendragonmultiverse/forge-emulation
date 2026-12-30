from __future__ import annotations

import pygame
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ..controller import ControllerProfileStore, binding_pressed
from ..database import LibraryDatabase
from ..maintenance import measure, rehearse, save_calibration, suggest, undo_calibration
from ..paths import AppPaths
from ..relink import undo_relink
from ..systems import SYSTEMS


class ControllerCheck(QDialog):
    def __init__(
        self, parent: QWidget, store: ControllerProfileStore, stick: pygame.joystick.JoystickType
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Calibrate a controller for one system")
        self.stick = stick
        self.store = store
        self.guid = stick.get_guid()
        self.samples: list[list[float]] = []
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("1. Release both sticks and triggers for two seconds."))
        self.display = QPlainTextEdit()
        self.display.setReadOnly(True)
        layout.addWidget(self.display)
        layout.addWidget(QLabel("2. Test mapped controls, including Select + Start for the menu."))
        self.live = QLabel()
        self.live.setWordWrap(True)
        layout.addWidget(self.live)
        self.system = QComboBox()
        for system in SYSTEMS:
            self.system.addItem(system.name, system.id)
        layout.addWidget(QLabel("3. Keep these bindings and axis threshold for this system."))
        layout.addWidget(self.system)
        self.threshold = QSpinBox()
        self.threshold.setRange(10, 95)
        self.threshold.setSuffix("%")
        self.threshold.setValue(65)
        layout.addWidget(self.threshold)
        self.save_button = QPushButton("Save system profile")
        self.save_button.setEnabled(False)
        self.save_button.clicked.connect(self.save)
        layout.addWidget(self.save_button)
        undo = QPushButton("Restore previous system profile")
        undo.clicked.connect(self.undo)
        layout.addWidget(undo)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(50)

    def poll(self) -> None:
        try:
            pygame.event.pump()
            axes = [self.stick.get_axis(i) for i in range(self.stick.get_numaxes())]
            if len(self.samples) < 40:
                self.samples.append(axes)
                self.display.setPlainText(f"Resting sample {len(self.samples)} of 40")
                if len(self.samples) == 40:
                    peaks = measure(self.samples) if axes else []
                    self.threshold.setValue(suggest(peaks) if peaks else 65)
                    self.display.setPlainText(
                        "Peak resting offset (triggers may rest at 100%)\n"
                        + "\n".join(f"Axis {n}: {v}%" for n, v in enumerate(peaks))
                    )
                    self.save_button.setEnabled(True)
            bindings = self.store.bindings_for(self.guid)
            active = [
                a
                for a, b in bindings.items()
                if binding_pressed(self.stick, {**b, "threshold": self.threshold.value()})
            ]
            self.live.setText("Active · " + (", ".join(active) or "None"))
        except (pygame.error, ValueError):
            self.timer.stop()
            self.save_button.setEnabled(False)
            self.live.setText("Controller changed. Reconnect and try again.")

    def save(self) -> None:
        try:
            save_calibration(
                self.store, self.guid, str(self.system.currentData()), self.threshold.value()
            )
            self.accept()
        except OSError as exc:
            QMessageBox.warning(self, "Profile not saved", str(exc))

    def undo(self) -> None:
        try:
            undo_calibration(self.store, self.guid, str(self.system.currentData()))
            self.accept()
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Profile not restored", str(exc))


class Repair(QDialog):
    def __init__(self, parent: QWidget, paths: AppPaths, database: LibraryDatabase) -> None:
        super().__init__(parent)
        self.setWindowTitle("Library repair and upgrade rehearsal")
        self.resize(760, 540)
        self.paths = paths
        self.database = database
        layout = QVBoxLayout(self)
        layout.addWidget(
            QLabel("Close running games first. Use Find moved game files to review replacements.")
        )
        self.version = QLineEdit()
        self.version.setPlaceholderText(
            "Proposed core version to compare against state headers (optional)"
        )
        layout.addWidget(self.version)
        self.report = QPlainTextEdit()
        self.report.setReadOnly(True)
        layout.addWidget(self.report)
        scan = QPushButton("Check paths, saves and core versions")
        scan.clicked.connect(lambda: self.inspect(False))
        layout.addWidget(scan)
        trial = QPushButton("Back up saves and verify a disposable file restore")
        trial.clicked.connect(lambda: self.inspect(True))
        layout.addWidget(trial)
        undo = QPushButton("Reverse the most recent location update")
        undo.clicked.connect(self.undo)
        layout.addWidget(undo)

    def inspect(self, copy: bool) -> None:
        try:
            rows = rehearse(self.paths, self.database, self.version.text().strip(), copy=copy)
            self.report.setPlainText("\n".join(rows))
        except (ValueError, OSError) as exc:
            self.report.setPlainText(f"Review incomplete: {exc}")

    def undo(self) -> None:
        if (
            QMessageBox.question(
                self, "Review reversal", "Undo the most recent relink? Game files stay in place."
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        try:
            count = undo_relink(self.database)
            self.report.setPlainText(f"Reversed {count} locations.")
        except (ValueError, OSError) as exc:
            self.report.setPlainText(str(exc))
