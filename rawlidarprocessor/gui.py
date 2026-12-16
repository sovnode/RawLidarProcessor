"""The RawLidarProcessor window: plain PyQt6 widgets, macOS and Windows.

Every setting is saved as soon as it changes and restored on the next launch.  Processing
runs pipeline.run on a worker QThread; Cancel sets a threading.Event the pipeline polls.
"""
import copy
import os
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

from PyQt6.QtCore import QThread, QTimer, QUrl, Qt, pyqtSignal
from PyQt6.QtGui import QAction, QDesktopServices, QKeySequence, QPalette
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout,
    QFrame, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow, QMessageBox,
    QProgressBar, QPushButton, QSpinBox, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from . import APP_NAME, __version__, pipeline, settings as settings_module

UNIT_LABELS = {'meters': 'Metres', 'feet': 'Feet', 'inches': 'Inches', 'mm': 'Millimetres'}
ORIGIN_LABELS = {'lower-left': 'Lower-left corner of the scan', 'walk-start': 'Where the walk started',
                 'raw': 'Raw scanner coordinates'}
COLOR_SOURCE_LABELS = {'eagle': 'Built-in cameras', 'insta360': 'Insta360 video (coming later)'}
#: colour sources the pipeline can use today; the others are listed but disabled
AVAILABLE_COLOR_SOURCES = ('eagle',)


def human_size(count):
    size = float(count)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if size < 1024 or unit == 'GB':
            return f'{size:.0f} {unit}' if unit == 'B' else f'{size:.1f} {unit}'
        size /= 1024
    return f'{size:.1f} GB'


def format_elapsed(seconds):
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    return f'{hours}:{rest // 60:02d}:{rest % 60:02d}' if hours else f'{rest // 60}:{rest % 60:02d}'


def reveal(path):
    """Show path in Finder / Explorer (selected when it is a file)."""
    path = Path(path)
    if sys.platform == 'darwin':
        subprocess.Popen(['open', '-R', str(path)] if path.is_file() else ['open', str(path)])
    elif os.name == 'nt':
        if path.is_file():
            subprocess.Popen(f'explorer /select,"{path}"')
        else:
            os.startfile(str(path))  # noqa: S606 (Windows only)
    else:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path if path.is_dir() else path.parent)))


def muted():
    """Style for secondary text that follows the light / dark system palette."""
    app = QApplication.instance()
    if app is None:
        return 'color: gray;'
    return f'color: {app.palette().color(QPalette.ColorRole.PlaceholderText).name()};'


def default_output_for(capture_dir):
    """An 'output' folder next to the capture, shared by all captures in that place."""
    return str(Path(capture_dir).parent / 'output')


class Worker(QThread):
    progressed = pyqtSignal(str, object, str)   # stage, fraction or None, message
    succeeded = pyqtSignal(dict)
    failed = pyqtSignal(str, str)               # message, details (traceback or '')
    cancelled = pyqtSignal()

    def __init__(self, capture_dir, output_dir, settings, parent=None):
        super().__init__(parent)
        self.capture_dir, self.output_dir = capture_dir, output_dir
        self.settings = copy.deepcopy(settings)
        self.cancel_event = threading.Event()

    def run(self):
        try:
            report = pipeline.run(self.capture_dir, self.output_dir, self.settings,
                                  progress=lambda stage, fraction, message: self.progressed.emit(stage, fraction, message),
                                  cancel=self.cancel_event)
        except pipeline.Cancelled:
            self.cancelled.emit()
        except pipeline.PipelineError as error:
            self.failed.emit(str(error), '')
        except Exception as error:  # anything unexpected: show the traceback
            if self.cancel_event.is_set():
                self.cancelled.emit()
            else:
                self.failed.emit(f'{type(error).__name__}: {error}', traceback.format_exc())
        else:
            self.succeeded.emit(report)


class SettingsDialog(QDialog):
    """The less-used settings; every change is applied and saved at once."""

    def __init__(self, window):
        super().__init__(window)
        self.setWindowTitle('Settings')
        self.window_ = window
        form = QFormLayout()

        self.normals = QCheckBox('Compute normals (better shading in ReCap)')
        self.loop_closure = QCheckBox('Loop closure')
        loop_note = QLabel('Slow. Looks for places scanned twice and corrects the map, but the correction is '
                           'only applied when the raw map shows drift.')
        loop_note.setWordWrap(True)
        loop_note.setStyleSheet(muted())
        self.keep_work_files = QCheckBox('Keep work files (makes re-exporting the same capture fast)')
        self.threads = QSpinBox()
        self.threads.setRange(0, max(1, os.cpu_count() or 1))
        self.threads.setSpecialValueText('All cores')
        self.time_window = QDoubleSpinBox()
        self.time_window.setRange(0.0, 600.0)
        self.time_window.setSingleStep(1.0)
        self.time_window.setDecimals(1)
        self.time_window.setSuffix(' s')
        self.time_window.setSpecialValueText('Off (any frame)')
        self.time_window.setToolTip('A point takes colour only from camera frames taken this close to when it '
                                    'was scanned, so people walking by do not paint the walls.')

        form.addRow(self.normals)
        form.addRow(self.loop_closure)
        form.addRow(loop_note)
        form.addRow(self.keep_work_files)
        form.addRow('Threads for SLAM:', self.threads)
        form.addRow('Colour time window:', self.time_window)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.restore_button = buttons.addButton('Restore defaults', QDialogButtonBox.ButtonRole.ResetRole)
        buttons.rejected.connect(self.close)
        self.restore_button.clicked.connect(window.restore_defaults)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)

        for box, key in ((self.normals, 'normals'), (self.loop_closure, 'loop_closure'),
                         (self.keep_work_files, 'keep_work_files')):
            box.toggled.connect(lambda on, key=key: window.set_setting(key, bool(on)))
        self.threads.valueChanged.connect(lambda value: window.set_setting('threads', int(value)))
        self.time_window.valueChanged.connect(lambda value: window.set_setting('time_window_s', float(value)))

    def load(self, settings):
        for widget, value in ((self.normals, settings['normals']), (self.loop_closure, settings['loop_closure']),
                              (self.keep_work_files, settings['keep_work_files'])):
            widget.blockSignals(True)
            widget.setChecked(value)
            widget.blockSignals(False)
        self.threads.blockSignals(True)
        self.threads.setValue(int(settings['threads']))
        self.threads.blockSignals(False)
        self.time_window.blockSignals(True)
        self.time_window.setValue(float(settings['time_window_s']))
        self.time_window.blockSignals(False)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f'{APP_NAME} {__version__}')
        self.setAcceptDrops(True)
        self.settings = settings_module.load()
        self.worker = None
        self.started_at = None
        self.capture = None            # pipeline.Capture when the capture field is valid
        self.output_follows_capture = not self.settings['last_output_dir']
        self.last_report = None
        self.close_when_stopped = False

        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)

        # --- folders --------------------------------------------------------------------------------
        folders = QGroupBox('Folders')
        grid = QGridLayout(folders)
        self.capture_edit = QLineEdit()
        self.capture_edit.setPlaceholderText('Drop a capture folder here, or choose one')
        self.capture_button = QPushButton('Choose…')
        self.capture_status = QLabel()
        self.capture_status.setWordWrap(True)
        self.output_edit = QLineEdit()
        self.output_edit.setPlaceholderText('Where the point clouds go')
        self.output_button = QPushButton('Choose…')
        grid.addWidget(QLabel('Capture:'), 0, 0)
        grid.addWidget(self.capture_edit, 0, 1)
        grid.addWidget(self.capture_button, 0, 2)
        grid.addWidget(self.capture_status, 1, 1, 1, 2)
        grid.addWidget(QLabel('Output:'), 2, 0)
        grid.addWidget(self.output_edit, 2, 1)
        grid.addWidget(self.output_button, 2, 2)
        layout.addWidget(folders)

        # --- formats -----------------------------------------------------------------------------
        formats = QGroupBox('Output formats')
        format_grid = QGridLayout(formats)
        self.format_boxes = {}
        for index, (ext, label) in enumerate(settings_module.FORMATS.items()):
            box = QCheckBox(label)
            box.toggled.connect(lambda on, ext=ext: self.set_format(ext, on))
            format_grid.addWidget(box, index // 2, index % 2)
            self.format_boxes[ext] = box
        layout.addWidget(formats)

        # --- common options ----------------------------------------------------------------------
        options = QGroupBox('Options')
        option_form = QFormLayout(options)
        self.units_combo = QComboBox()
        for unit in settings_module.UNITS:
            self.units_combo.addItem(UNIT_LABELS.get(unit, unit), unit)
        self.units_combo.setToolTip('RCS files are always stored in metres, as Autodesk expects.')
        self.origin_combo = QComboBox()
        for origin in settings_module.ORIGINS:
            self.origin_combo.addItem(ORIGIN_LABELS.get(origin, origin), origin)
        self.color_combo = QComboBox()
        for source in settings_module.COLOR_SOURCES:
            self.color_combo.addItem(COLOR_SOURCE_LABELS.get(source, source), source)
            if source not in AVAILABLE_COLOR_SOURCES:
                item = self.color_combo.model().item(self.color_combo.count() - 1)
                item.setEnabled(False)
        self.level_floor_box = QCheckBox('Level the floor')
        self.square_walls_box = QCheckBox('Square the walls to the axes')
        option_form.addRow('Units:', self.units_combo)
        option_form.addRow('Origin:', self.origin_combo)
        option_form.addRow('Colour from:', self.color_combo)
        checks = QHBoxLayout()
        checks.addWidget(self.level_floor_box)
        checks.addWidget(self.square_walls_box)
        checks.addStretch(1)
        self.settings_button = QPushButton('More settings…')
        checks.addWidget(self.settings_button)
        option_form.addRow(checks)
        layout.addWidget(options)

        # --- progress ----------------------------------------------------------------------------
        progress = QGroupBox('Progress')
        progress_layout = QVBoxLayout(progress)
        stages = QHBoxLayout()
        self.stage_labels = {}
        for stage in pipeline.STAGES:
            label = QLabel(pipeline.STAGE_LABELS[stage])
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            label.setFrameShape(QFrame.Shape.StyledPanel)
            label.setWordWrap(True)
            label.setMinimumHeight(40)
            stages.addWidget(label, 1)
            self.stage_labels[stage] = label
        progress_layout.addLayout(stages)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 1000)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(False)
        progress_layout.addWidget(self.progress_bar)
        status_row = QHBoxLayout()
        self.message_label = QLabel('Ready')
        self.message_label.setWordWrap(True)
        self.elapsed_label = QLabel('')
        status_row.addWidget(self.message_label, 1)
        status_row.addWidget(self.elapsed_label)
        progress_layout.addLayout(status_row)
        layout.addWidget(progress)

        # --- results -----------------------------------------------------------------------------
        results = QGroupBox('Files written')
        results_layout = QVBoxLayout(results)
        self.results_tree = QTreeWidget()
        self.results_tree.setHeaderLabels(['File', 'Size'])
        self.results_tree.setRootIsDecorated(False)
        self.results_tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.results_tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.results_tree.setMinimumHeight(130)
        self.results_tree.itemDoubleClicked.connect(lambda item, _: reveal(item.data(0, Qt.ItemDataRole.UserRole)))
        results_layout.addWidget(self.results_tree)
        layout.addWidget(results, 1)

        # --- buttons -----------------------------------------------------------------------------
        buttons = QHBoxLayout()
        self.reveal_button = QPushButton('Show in Finder' if sys.platform == 'darwin' else 'Show in Explorer')
        self.reveal_button.setEnabled(False)
        self.start_button = QPushButton('Start')
        self.start_button.setDefault(True)
        self.cancel_button = QPushButton('Cancel')
        self.cancel_button.setEnabled(False)
        buttons.addWidget(self.reveal_button)
        buttons.addStretch(1)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.start_button)
        layout.addLayout(buttons)

        self.settings_dialog = SettingsDialog(self)
        self._build_menus()

        self.timer = QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self._tick)

        self.capture_button.clicked.connect(self.choose_capture)
        self.output_button.clicked.connect(self.choose_output)
        self.capture_edit.editingFinished.connect(lambda: self.set_capture(self.capture_edit.text()))
        self.output_edit.editingFinished.connect(lambda: self.set_output(self.output_edit.text(), chosen=True))
        self.units_combo.currentIndexChanged.connect(
            lambda: self.set_setting('units', self.units_combo.currentData()))
        self.origin_combo.currentIndexChanged.connect(
            lambda: self.set_setting('origin', self.origin_combo.currentData()))
        self.color_combo.currentIndexChanged.connect(
            lambda: self.set_setting('color_source', self.color_combo.currentData()))
        self.level_floor_box.toggled.connect(lambda on: self.set_setting('level_floor', bool(on)))
        self.square_walls_box.toggled.connect(lambda on: self.set_setting('square_walls', bool(on)))
        self.settings_button.clicked.connect(self.show_settings)
        self.start_button.clicked.connect(self.start)
        self.cancel_button.clicked.connect(self.cancel)
        self.reveal_button.clicked.connect(self.reveal_output)

        self.load_settings_into_widgets()
        if self.settings['last_output_dir']:
            self.output_edit.setText(self.settings['last_output_dir'])
        if self.settings['last_capture_dir']:
            self.set_capture(self.settings['last_capture_dir'], save=False)
        else:
            self._show_capture_status('', None)
        self.reset_stages()
        self.resize(760, 720)

    # --- menus -----------------------------------------------------------------------------------
    def _build_menus(self):
        file_menu = self.menuBar().addMenu('&File')
        choose_capture = QAction('Choose capture folder…', self)
        choose_capture.setShortcut(QKeySequence.StandardKey.Open)
        choose_capture.triggered.connect(self.choose_capture)
        choose_output = QAction('Choose output folder…', self)
        choose_output.triggered.connect(self.choose_output)
        settings_action = QAction('Settings…', self)
        settings_action.setMenuRole(QAction.MenuRole.PreferencesRole)
        settings_action.setShortcut(QKeySequence.StandardKey.Preferences)
        settings_action.triggered.connect(self.show_settings)
        self.restore_action = QAction('Restore defaults', self)
        self.restore_action.triggered.connect(self.restore_defaults)
        quit_action = QAction('Quit', self)
        quit_action.setMenuRole(QAction.MenuRole.QuitRole)
        quit_action.setShortcut(QKeySequence.StandardKey.Quit)
        quit_action.triggered.connect(self.close)
        for action in (choose_capture, choose_output, None, settings_action, self.restore_action, None, quit_action):
            if action is None:
                file_menu.addSeparator()
            else:
                file_menu.addAction(action)
        help_menu = self.menuBar().addMenu('&Help')
        about = QAction(f'About {APP_NAME}', self)
        about.setMenuRole(QAction.MenuRole.AboutRole)
        about.triggered.connect(self.show_about)
        help_menu.addAction(about)

    def show_about(self):
        QMessageBox.about(self, f'About {APP_NAME}',
                          f'<h3>{APP_NAME} {__version__}</h3>'
                          '<p>Turns a raw 3DMakerPro Eagle capture folder (LIDAR and IMAGE bags plus '
                          'calibration) into coloured point clouds: E57, RCS, LAS, PLY, PCD, PTS and XYZ.</p>'
                          '<p>Built on the open-source LidarCamera360 project (MIT licence).</p>')

    def show_settings(self):
        self.settings_dialog.load(self.settings)
        self.settings_dialog.show()
        self.settings_dialog.raise_()
        self.settings_dialog.activateWindow()

    # --- settings --------------------------------------------------------------------------------
    def save_settings(self):
        try:
            settings_module.save(self.settings)
        except OSError as error:
            self.message_label.setText(f'Could not save settings: {error}')

    def set_setting(self, key, value):
        if self.settings.get(key) == value:
            return
        self.settings[key] = value
        self.save_settings()

    def set_format(self, ext, on):
        if self.settings['formats'].get(ext) == bool(on):
            return
        self.settings['formats'][ext] = bool(on)
        self.save_settings()
        self._update_start_enabled()

    def load_settings_into_widgets(self):
        """Show self.settings in every widget without triggering saves."""
        widgets = [*self.format_boxes.values(), self.units_combo, self.origin_combo, self.color_combo,
                   self.level_floor_box, self.square_walls_box]
        for widget in widgets:
            widget.blockSignals(True)
        try:
            for ext, box in self.format_boxes.items():
                box.setChecked(bool(self.settings['formats'].get(ext)))
            for combo, key in ((self.units_combo, 'units'), (self.origin_combo, 'origin'),
                               (self.color_combo, 'color_source')):
                index = combo.findData(self.settings[key])
                combo.setCurrentIndex(max(index, 0))
            self.level_floor_box.setChecked(self.settings['level_floor'])
            self.square_walls_box.setChecked(self.settings['square_walls'])
        finally:
            for widget in widgets:
                widget.blockSignals(False)
        self.settings_dialog.load(self.settings)
        self._update_start_enabled()

    def restore_defaults(self):
        """Every processing setting back to its default; the remembered folders stay."""
        kept = {key: self.settings[key] for key in ('last_capture_dir', 'last_output_dir')}
        self.settings = copy.deepcopy(settings_module.DEFAULTS)
        self.settings.update(kept)
        self.load_settings_into_widgets()
        self.save_settings()
        self.message_label.setText('Settings restored to their defaults')

    # --- folders ---------------------------------------------------------------------------------
    def choose_capture(self):
        start = self.capture_edit.text() or self.settings['last_capture_dir'] or str(Path.home())
        folder = QFileDialog.getExistingDirectory(self, 'Choose the capture folder', start)
        if folder:
            self.set_capture(folder)

    def choose_output(self):
        start = self.output_edit.text() or str(Path.home())
        folder = QFileDialog.getExistingDirectory(self, 'Choose the output folder', start)
        if folder:
            self.set_output(folder, chosen=True)

    def set_capture(self, folder, save=True):
        """Validate folder as a capture; remembers it either way so the user sees what they picked."""
        folder = str(folder).strip()
        self.capture_edit.setText(folder)
        self.capture = None
        if not folder:
            self._show_capture_status('', None)
        else:
            try:
                self.capture = pipeline.find_capture(folder)
            except pipeline.PipelineError as error:
                self._show_capture_status(str(error), False)
            else:
                bags = len(self.capture.lidar_bags)
                self._show_capture_status(
                    f'Eagle capture {self.capture.name}: {bags} LiDAR bag{"s" if bags != 1 else ""}, '
                    'camera bag and calibration found', True)
                if save:
                    self.set_setting('last_capture_dir', str(self.capture.folder))
                if self.output_follows_capture or not self.output_edit.text().strip():
                    self.set_output(default_output_for(self.capture.folder), chosen=False)
        self._update_start_enabled()

    def set_output(self, folder, chosen):
        folder = str(folder).strip()
        self.output_edit.setText(folder)
        if chosen:
            self.output_follows_capture = False
        if folder:
            self.set_setting('last_output_dir', folder)
        self._update_start_enabled()

    def _show_capture_status(self, text, ok):
        if ok is None:
            self.capture_status.setText(text or 'Choose the folder the scanner wrote: it holds LIDAR_*.bag, '
                                                'IMAGE_*.bag and calibration/calib.json.')
            self.capture_status.setStyleSheet(muted())
        else:
            self.capture_status.setText(('✓ ' if ok else '✗ ') + text)
            self.capture_status.setStyleSheet('color: #2e8b57;' if ok else 'color: #d0342c;')

    def dragEnterEvent(self, event):
        if self._dropped_folder(event) is not None and self.worker is None:
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        self.dragEnterEvent(event)

    def dropEvent(self, event):
        folder = self._dropped_folder(event)
        if folder is not None and self.worker is None:
            self.set_capture(folder)
            event.acceptProposedAction()

    @staticmethod
    def _dropped_folder(event):
        mime = event.mimeData()
        if not mime.hasUrls():
            return None
        for url in mime.urls():
            if url.isLocalFile():
                path = Path(url.toLocalFile())
                if path.is_dir():
                    return str(path)
                if path.is_file() and path.parent.name == 'calibration':
                    return str(path.parent.parent)
                if path.is_file():
                    return str(path.parent)   # a bag dropped from inside the capture
        return None

    # --- running ---------------------------------------------------------------------------------
    def _update_start_enabled(self):
        ready = (self.worker is None and self.capture is not None and bool(self.output_edit.text().strip())
                 and any(self.settings['formats'].get(ext) for ext in settings_module.FORMATS))
        self.start_button.setEnabled(ready)

    def _set_inputs_enabled(self, enabled):
        for widget in (self.capture_edit, self.capture_button, self.output_edit, self.output_button,
                       self.units_combo, self.origin_combo, self.color_combo, self.level_floor_box,
                       self.square_walls_box, self.settings_button, self.restore_action,
                       *self.format_boxes.values()):
            widget.setEnabled(enabled)
        self.settings_dialog.setEnabled(enabled)

    def reset_stages(self):
        for stage in pipeline.STAGES:
            self._style_stage(stage, 'pending')

    def _style_stage(self, stage, state):
        label = self.stage_labels[stage]
        text = pipeline.STAGE_LABELS[stage]
        if stage == 'loop_closure' and not self.settings['loop_closure'] and state == 'pending':
            state, text = 'skipped', text + '\n(off)'
        styles = {
            'pending': muted(),
            'skipped': muted() + ' font-style: italic;',
            'current': 'background: palette(highlight); color: palette(highlighted-text); font-weight: bold;',
            'done': 'color: #2e8b57;',
            'failed': 'color: #d0342c; font-weight: bold;',
        }
        label.setText(('✓ ' if state == 'done' else '') + text)
        label.setStyleSheet(styles[state] + ' padding: 4px;')
        label.setProperty('state', state)

    def start(self):
        if self.worker is not None:
            return
        if self.capture is None:
            self.set_capture(self.capture_edit.text())
            if self.capture is None:
                return
        output = self.output_edit.text().strip()
        if not output:
            QMessageBox.warning(self, APP_NAME, 'Choose an output folder first.')
            return
        self.set_output(output, chosen=not self.output_follows_capture)
        self.results_tree.clear()
        self.reveal_button.setEnabled(False)
        self.last_report = None
        self.current_stage = None
        self.reset_stages()
        self.progress_bar.setRange(0, 0)
        self.message_label.setText('Starting…')
        self.started_at = time.monotonic()
        self.elapsed_label.setText('0:00')
        self.timer.start()

        self.worker = Worker(str(self.capture.folder), output, self.settings, self)
        self.worker.progressed.connect(self.on_progress)
        self.worker.succeeded.connect(self.on_succeeded)
        self.worker.failed.connect(self.on_failed)
        self.worker.cancelled.connect(self.on_cancelled)
        self.worker.finished.connect(self.on_worker_finished)
        self._set_inputs_enabled(False)
        self.start_button.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self.worker.start()

    def cancel(self):
        if self.worker is None:
            return
        self.worker.cancel_event.set()
        self.cancel_button.setEnabled(False)
        self.message_label.setText('Cancelling… (stops at the end of the current step)')

    def on_progress(self, stage, fraction, message):
        if stage != self.current_stage:
            for done in pipeline.STAGES[:pipeline.STAGES.index(stage)] if stage in pipeline.STAGES else ():
                if self.stage_labels[done].property('state') == 'current':
                    self._style_stage(done, 'done')
            self.current_stage = stage
        if stage in self.stage_labels:
            self._style_stage(stage, 'done' if fraction == 1.0 and stage == 'export' else 'current')
        if fraction is None:
            self.progress_bar.setRange(0, 0)
        else:
            self.progress_bar.setRange(0, 1000)
            self.progress_bar.setValue(int(max(0.0, min(1.0, float(fraction))) * 1000))
        if message:
            self.message_label.setText(f'{pipeline.STAGE_LABELS.get(stage, stage)}: {message}')

    def _tick(self):
        if self.started_at is not None:
            self.elapsed_label.setText(format_elapsed(time.monotonic() - self.started_at))

    def _stop_progress(self):
        self.timer.stop()
        self._tick()
        self.progress_bar.setRange(0, 1000)

    def on_succeeded(self, report):
        self._stop_progress()
        self.last_report = report
        for stage in pipeline.STAGES:
            if self.stage_labels[stage].property('state') == 'current':
                self._style_stage(stage, 'done')
        self._style_stage('export', 'done')
        self.progress_bar.setValue(1000)
        self.show_results(report)
        total = report.get('total_seconds')
        self.message_label.setText(f'Finished in {format_elapsed(total)}' if total is not None else 'Finished')

    def show_results(self, report):
        self.results_tree.clear()
        output_dir = Path(self.worker.output_dir if self.worker else self.output_edit.text())
        files = [Path(entry['path']) for entry in report.get('outputs', [])]
        files.append(output_dir / f'{report.get("capture", "")}.report.json')
        files = [extra for path in files for extra in (path, Path(str(path) + '.transform.json'))
                 if extra == path or extra.is_file()]
        for path in files:
            size = path.stat().st_size if path.is_file() else None
            item = QTreeWidgetItem([path.name, human_size(size) if size is not None else 'missing'])
            item.setData(0, Qt.ItemDataRole.UserRole, str(path))
            item.setToolTip(0, str(path))
            item.setTextAlignment(1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.results_tree.addTopLevelItem(item)
        work = output_dir / f'{report.get("capture", "")}.work'
        if work.is_dir():
            item = QTreeWidgetItem([work.name + os.sep, 'work files'])
            item.setData(0, Qt.ItemDataRole.UserRole, str(work))
            self.results_tree.addTopLevelItem(item)
        self.reveal_button.setEnabled(True)

    def on_failed(self, message, details):
        self._stop_progress()
        if self.current_stage in self.stage_labels:
            self._style_stage(self.current_stage, 'failed')
        self.message_label.setText('Failed: ' + message.splitlines()[0] if message else 'Failed')
        box = QMessageBox(QMessageBox.Icon.Critical if details else QMessageBox.Icon.Warning,
                          APP_NAME, message or 'Processing failed.', parent=self)
        if details:
            box.setInformativeText('Something unexpected went wrong. The details below help with a bug report.')
            box.setDetailedText(details)
        self.error_box = box
        box.open()

    def on_cancelled(self):
        self._stop_progress()
        self.progress_bar.setValue(0)
        if self.current_stage in self.stage_labels:
            self._style_stage(self.current_stage, 'failed')
        self.message_label.setText('Cancelled')

    def on_worker_finished(self):
        self.worker.deleteLater()
        self.worker = None
        self._set_inputs_enabled(True)
        self.cancel_button.setEnabled(False)
        self._update_start_enabled()
        if self.close_when_stopped:
            self.close()

    def reveal_output(self):
        target = self.output_edit.text().strip()
        if self.last_report and self.last_report.get('outputs'):
            target = self.last_report['outputs'][0]['path']
        if target:
            reveal(target)

    def closeEvent(self, event):
        if self.worker is not None:
            if not self.close_when_stopped:
                answer = QMessageBox.question(self, APP_NAME, 'A capture is being processed. Stop it and quit?')
                if answer != QMessageBox.StandardButton.Yes:
                    event.ignore()
                    return
                self.close_when_stopped = True
                self.cancel()
            event.ignore()   # closes from on_worker_finished once the worker has stopped
            return
        self.settings_dialog.close()
        event.accept()


def main():
    """Open the window; returns the exit code."""
    # Set before the QApplication exists: macOS builds the application menu ("About …",
    # "Quit …") from the name at construction time, which would otherwise be __main__.py.
    QApplication.setApplicationName(APP_NAME)
    app = QApplication.instance() or QApplication([APP_NAME])
    app.setApplicationVersion(__version__)
    window = MainWindow()
    window.show()
    window.raise_()
    return app.exec()


if __name__ == '__main__':
    sys.exit(main())
