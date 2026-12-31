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

from PyQt6.QtCore import QDateTime, QEvent, QLocale, QThread, QTimer, QUrl, Qt, pyqtSignal
from PyQt6.QtGui import QAction, QBrush, QColor, QDesktopServices, QKeySequence, QPalette
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout,
    QFrame, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow, QMessageBox,
    QProgressBar, QPushButton, QScrollArea, QSizePolicy, QSpinBox, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

from . import APP_NAME, __version__, batch, pipeline, raven_card, settings as settings_module

STEAM_LABELS = {'off': 'Off: keep every point', 'gentle': 'Gentle: most of it, safer for wires',
                'standard': 'Standard: nearly all of it'}
MOVING_LABELS = {'off': 'Off: keep every point', 'standard': 'On: people, doors, moved loads'}
NOISE_LABELS = {'off': 'Off: keep every point', 'light': 'Light: lone points (like RayStudio)',
                'standard': 'Standard: also small floating clumps', 'strong': 'Strong: also thin haze'}
SMOOTH_LABELS = {'off': 'Off: raw measurements', 'gentle': 'Gentle: small areas only',
                 'standard': 'Standard: closest to RayStudio', 'strong': 'Strong: flattest walls'}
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


def mac_form(form):
    """Form layout as macOS lays it out: labels right-aligned, fields at their natural width."""
    if sys.platform == 'darwin':
        return  # macOS already lays forms out this way
    form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.FieldsStayAtSizeHint)
    form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    form.setFormAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)


def muted():
    """Style for secondary text that follows the light / dark system palette."""
    app = QApplication.instance()
    if app is None:
        return 'color: gray;'
    return f'color: {app.palette().color(QPalette.ColorRole.PlaceholderText).name()};'


#: share of a capture's time each stage takes (measured), for the overall batch progress bar
STAGE_WEIGHTS = {'slam': 0.15, 'loop_closure': 0.0, 'color': 0.35, 'export': 0.50}
STATE_LABELS = {'queued': 'Queued', 'waiting': 'Waiting', 'running': 'Running', 'ok': 'Done', 'failed': 'Failed',
                'cancelled': 'Cancelled', 'problem': 'Not a capture'}
JOB_CHOICES = [(0, 'Automatic (decided from cores and RAM)'), (1, 'One at a time')] + \
    [(n, f'Up to {n} at once') for n in range(2, settings_module.MAX_BATCH_JOBS + 1)]


def capture_fraction(state, stage, fraction):
    """How far one capture of a batch is, 0..1, for the overall progress bar."""
    if state in ('ok', 'failed', 'cancelled', 'problem'):
        return 1.0
    if state == 'queued' or stage not in STAGE_WEIGHTS:
        return 0.0
    done = sum(STAGE_WEIGHTS[s] for s in pipeline.STAGES[:pipeline.STAGES.index(stage)])
    within = 0.0 if fraction is None or state == 'waiting' else max(0.0, min(1.0, float(fraction)))
    return min(1.0, done + STAGE_WEIGHTS[stage] * within)


def when(seconds):
    """A Unix time as this computer writes dates."""
    return QLocale.system().toString(QDateTime.fromSecsSinceEpoch(int(seconds)), QLocale.FormatType.ShortFormat)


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


class BatchWorker(QThread):
    """batch.run_batch on a thread; every capture runs in its own child process."""
    progressed = pyqtSignal(int, str, str, object, str)   # index, state, stage, fraction, message
    completed = pyqtSignal(dict)
    crashed = pyqtSignal(str, str)

    def __init__(self, captures, output_dir, settings, parent=None):
        super().__init__(parent)
        self.captures, self.output_dir = list(captures), output_dir
        self.settings = copy.deepcopy(settings)
        self.cancel_event = threading.Event()

    def run(self):
        try:
            report = batch.run_batch(self.captures, self.output_dir, self.settings,
                                     progress=lambda *event: self.progressed.emit(*event), cancel=self.cancel_event)
        except Exception as error:  # the scheduler itself failed: show the traceback
            self.crashed.emit(f'{type(error).__name__}: {error}', traceback.format_exc())
        else:
            self.completed.emit(report)


class CardDialog(QDialog):
    """Which of the scans on a Raven's card to process; the newest is ticked."""

    def __init__(self, scans, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Scans on the Raven card')
        self.scans = scans
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel('Tick the scans to process:'))
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(['Scan', 'Recorded', 'Length', 'Size'])
        self.tree.setRootIsDecorated(False)
        for index, scan in enumerate(scans):
            item = QTreeWidgetItem([scan.name, when(scan.recorded),
                                    format_elapsed(scan.seconds) if scan.seconds is not None else '', human_size(scan.size)])
            item.setCheckState(0, Qt.CheckState.Unchecked if index else Qt.CheckState.Checked)
            self.tree.addTopLevelItem(item)
        for column in range(4):
            self.tree.resizeColumnToContents(column)
        layout.addWidget(self.tree)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText('Use these scans')
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.tree.itemChanged.connect(self._update_ok)
        self.resize(560, 320)

    def chosen(self):
        return [scan for index, scan in enumerate(self.scans)
                if self.tree.topLevelItem(index).checkState(0) == Qt.CheckState.Checked]

    def _update_ok(self):
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(bool(self.chosen()))


class SettingsDialog(QDialog):
    """The less-used settings; every change is applied and saved at once."""

    def __init__(self, window):
        super().__init__(window)
        self.setWindowTitle('Settings')
        self.window_ = window
        form = QFormLayout()
        mac_form(form)

        self.normals = QCheckBox('Compute normals (better shading in ReCap)')
        self.loop_closure = QCheckBox('Loop closure')
        loop_note = QLabel('Looks for places scanned twice, and corrects the map when they do not line up. Takes a few '
                           'seconds when the map shows no drift, and some minutes when it does.')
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
                                    'was scanned, so people walking by do not paint the walls. Left at 6 s, a Raven scan '
                                    'uses 20 s: with one camera instead of four, many surfaces are photographed later '
                                    'than they are scanned. That takes about a minute longer for a 5-minute scan.')

        form.addRow(self.normals)
        form.addRow(self.loop_closure)
        form.addRow(loop_note)
        form.addRow(self.keep_work_files)
        form.addRow('Threads for SLAM:', self.threads)
        form.addRow('Colour time window:', self.time_window)
        self.jobs = QComboBox()
        for value, label in JOB_CHOICES:
            self.jobs.addItem(label, value)
        self.jobs_note = QLabel()
        self.jobs_note.setWordWrap(True)
        self.jobs_note.setStyleSheet(muted())
        form.addRow('Several captures:', self.jobs)
        form.addRow(self.jobs_note)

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
        self.jobs.currentIndexChanged.connect(self._jobs_changed)

    def _jobs_changed(self):
        self.window_.set_setting('batch_jobs', int(self.jobs.currentData()))
        self._explain_jobs()

    def _explain_jobs(self):
        setting = int(self.jobs.currentData())
        plan = batch.plan_for(2, setting, threads=self.window_.settings['threads'])
        text = f'On this computer ({plan.cores} cores, {plan.memory_gb or "?"} GB RAM): '
        text += (plan.reason.split(' (')[0].replace('automatic: ', '') if setting == 0 else plan.reason) + '.'
        if plan.jobs > 1:
            text += ' Only one capture colours on the GPU at a time. A long scan that needs the memory runs alone.'
        self.jobs_note.setText(text)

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
        self.jobs.blockSignals(True)
        self.jobs.setCurrentIndex(max(0, self.jobs.findData(int(settings['batch_jobs']))))
        self.jobs.blockSignals(False)
        self._explain_jobs()


class MainWindow(QMainWindow):
    cards_seen = pyqtSignal(object)    # [(raven_card.Card, [Scan, ...])] in the card readers, from look_for_cards

    def __init__(self):
        super().__init__()
        self.setWindowTitle(f'{APP_NAME} {__version__}')
        self.setAcceptDrops(True)
        self.settings = settings_module.load()
        self.worker = None
        self.started_at = None
        self.capture = None            # pipeline.Capture when the capture field is valid
        self.queue = []                # several captures: [{'folder', 'problem', 'state', 'stage', ...}]
        self.batch_report = None
        self.output_follows_capture = not self.settings['last_output_dir']
        self.output_chosen = False     # the output folder was picked or used since the window opened
        self.cards, self.card_roots, self.looking = [], set(), False
        self.last_report = None
        self.close_when_stopped = False
        self.fitted = False            # set once the window has been fitted to the screen it opened on

        # The sections are on a page that scrolls when the screen is too low for all of them, for example
        # with the list of a batch; the buttons stay below it, always in view.
        central = QWidget()
        self.setCentralWidget(central)
        window_layout = QVBoxLayout(central)
        self.page = QWidget()
        layout = QVBoxLayout(self.page)
        layout.setContentsMargins(0, 0, 0, 0)
        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setWidget(self.page)
        window_layout.addWidget(self.scroll, 1)

        # --- folders --------------------------------------------------------------------------------
        folders = QGroupBox('Folders')
        grid = QGridLayout(folders)
        self.capture_edit = QLineEdit()
        self.capture_edit.setPlaceholderText('Drop a capture folder here (or several, or a folder of captures)' +
                                             (', or put in a Raven card' if sys.platform == 'win32' else ''))
        self.capture_button = QPushButton('Choose…')
        self.add_button = QPushButton('Add…')
        self.add_button.setToolTip('Add another capture, or a folder holding several captures, to process them '
                                   'one after another in one go')
        self.queue_tree = QTreeWidget()
        self.queue_tree.setHeaderLabels(['Capture', 'Status', 'Stage', 'Time'])
        self.queue_tree.setRootIsDecorated(False)
        self.queue_tree.setSelectionMode(QTreeWidget.SelectionMode.ExtendedSelection)
        self.queue_tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in (1, 2, 3):
            self.queue_tree.header().setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.queue_tree.setMinimumHeight(110)
        self.remove_button = QPushButton('Remove')
        self.clear_button = QPushButton('Clear list')
        queue_buttons = QHBoxLayout()
        queue_buttons.addWidget(self.remove_button)
        queue_buttons.addWidget(self.clear_button)
        queue_buttons.addStretch(1)
        self.queue_box = QWidget()
        queue_layout = QVBoxLayout(self.queue_box)
        queue_layout.setContentsMargins(0, 0, 0, 0)
        queue_layout.addWidget(self.queue_tree)
        queue_layout.addLayout(queue_buttons)
        self.queue_box.hide()
        self.capture_status = QLabel()
        self.capture_status.setWordWrap(True)
        # A Raven's card (added on Windows 2026-12-30): shown only while one is in a card reader, see raven_card.py
        self.card_label = QLabel()
        self.card_label.setWordWrap(True)
        self.card_button = QPushButton('Use scans…')
        self.card_row = QWidget()
        card_layout = QHBoxLayout(self.card_row)
        card_layout.setContentsMargins(0, 0, 0, 0)
        card_layout.addWidget(self.card_label, 1)
        card_layout.addWidget(self.card_button)
        for widget in (self.card_row, self.card_label, self.card_button):
            widget.setToolTip(
                '<b>Scans on a Raven card</b><br>Processes scans straight from the SD card of a 3DMakerPro Raven. '
                'Windows cannot read that card (it is in a Linux format) and offers to format it: choose Cancel, '
                'formatting erases the scans.<br><br>The row shows up by itself when a card is in a card reader. '
                'Nothing on the card is changed.<br><br><b>Start</b> first copies the scan to the working files in the '
                'output folder, about 20 seconds for a 5-minute scan (3 GB). After that the card can be taken out. The '
                'copy stays there as long as the other working files do (More settings…).')
        self.card_row.hide()
        self.output_edit = QLineEdit()
        self.output_edit.setPlaceholderText('Where the point clouds go')
        self.output_button = QPushButton('Choose…')
        self.capture_label = QLabel('Capture:')
        grid.addWidget(self.capture_label, 0, 0, Qt.AlignmentFlag.AlignTop)
        grid.addWidget(self.capture_edit, 0, 1)
        grid.addWidget(self.queue_box, 0, 1)
        side = QVBoxLayout()
        side.addWidget(self.capture_button)
        side.addWidget(self.add_button)
        side.addStretch(1)
        grid.addLayout(side, 0, 2)
        grid.addWidget(self.capture_status, 1, 1, 1, 2)
        grid.addWidget(self.card_row, 2, 1, 1, 2)
        grid.addWidget(QLabel('Output:'), 3, 0)
        grid.addWidget(self.output_edit, 3, 1)
        grid.addWidget(self.output_button, 3, 2)
        layout.addWidget(folders)

        # --- formats -----------------------------------------------------------------------------
        formats = QGroupBox('Output formats')
        format_grid = QGridLayout(formats)
        self.format_boxes = {}
        for index, (ext, label) in enumerate(settings_module.FORMATS.items()):
            box = QCheckBox(label)
            box.toggled.connect(lambda on, ext=ext: self.set_format(ext, on))
            format_grid.addWidget(box, index // 3, index % 3)
            self.format_boxes[ext] = box
        if sys.platform != 'darwin':
            format_grid.setVerticalSpacing(2)  # as tight as the Mac draws them
        layout.addWidget(formats)

        # --- common options ----------------------------------------------------------------------
        options = QGroupBox('Options')
        option_form = QFormLayout(options)
        mac_form(option_form)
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
        # Clean-up: noise filter, thinning, smoothing (see refine.py and docs/MAC-PORT-LOG.md)
        self.thin_combo = QComboBox()
        for cm in settings_module.THIN_CHOICES_CM:
            self.thin_combo.addItem('Off: keep every point' if not cm else f'One point per {cm:g} cm', cm)
        self.thin_combo.setToolTip(
            '<b>Thinning</b> (off by default)<br>Keeps one measured point in each cube of the size chosen, '
            'the one nearest its centre, and drops the rest. Points are not moved or averaged, so '
            'colours stay as the cameras saw them.<br><br>Gives smaller files that open and move faster in ReCap '
            'and AutoCAD, but less detail close to the scanner. Of 97 million points in a 9.5-minute scan, 0.3 cm '
            'keeps 71 million, 0.5 cm 50 million, 1 cm 24 million and 2 cm 9 million. RayStudio kept 36 million.'
            '<br><br>Takes a few seconds and saves more than that: smoothing and writing the files get '
            'faster. Off keeps every point the scanner measured.')
        # Steam filter, noise filter and smoothing levels (added on the Mac 2026-12-22)
        self.steam_combo = QComboBox()
        for level in settings_module.STEAM_CHOICES:
            self.steam_combo.addItem(STEAM_LABELS[level], level)
        self.steam_combo.setToolTip(
            '<b>Steam filter</b> (off by default)<br>Removes steam plumes, and may help with smoke and dust. '
            'Points are only dropped, never moved.<br><br>Steam returns almost no laser light, and it drifts, '
            'so each spot is hit during a few seconds only. A point is dropped only when both are true around '
            'it.<br><br>On a 9.5-minute test scan <b>Standard</b> removed 99% of a plume and <b>Gentle</b> '
            '93%, with less than 0.1% of the building. Both can also remove the far ends of overhead wires, '
            'thin distant treetops, and other dim things you only passed briefly: Standard 6% of the trees '
            'and wires there, Gentle 2.5%.<br><br>Adds a second or two on that scan.')
        # Moving things (added on the Mac 2026-12-22, with the cloud_refine program)
        self.moving_combo = QComboBox()
        for level in settings_module.MOVING_CHOICES:
            self.moving_combo.addItem(MOVING_LABELS[level], level)
        self.moving_combo.setToolTip(
            '<b>Moving things</b> (off by default)<br>Removes people who walked by, and things that moved '
            'during the scan. Points are only dropped, never moved.<br><br>A spot is cleared when laser beams '
            'ended there at one time and went straight through at another, over an area the size of a person, or '
            'a smaller one when very many beams went through. It works within 10 metres of the scanner.<br><br>'
            'A door or curtain that moved during the scan goes too, where it stood for the shorter time. Someone '
            'who stayed in one spot for the whole scan stays in the cloud.<br><br>'
            'Adds about 5 seconds on a 3-minute scan, 10 to 20 on a 9.5-minute one.')
        self.noise_combo = QComboBox()
        for level in settings_module.NOISE_CHOICES:
            self.noise_combo.addItem(NOISE_LABELS[level], level)
        self.noise_combo.setToolTip(
            '<b>Noise filter</b> (off by default)<br>Removes stray points hanging in the air. Points are '
            'only dropped, never moved.<br><br><b>Light</b>: points with next to nothing around them, as '
            'RayStudio does.<br><b>Standard</b>: also loose groups of a few points, and small clumps '
            'floating free.<br><b>Strong</b>: also thin haze and larger floating clumps. Can remove real '
            'but sparsely scanned things, such as distant wires.<br><br>With standard or strong smoothing, every '
            'level also drops loose points that hang a few centimetres beside a densely scanned surface; cables '
            'and pipes in front of a wall stay.<br><br>On a 3-minute test scan the levels removed 0.4%, 0.9% and '
            '2.5% of the points, and the loose points were 0.3% on three others. Adds a second or two.')
        self.smooth_combo = QComboBox()
        for level in settings_module.SMOOTH_CHOICES:
            self.smooth_combo.addItem(SMOOTH_LABELS[level], level)
        self.smooth_combo.setToolTip(
            '<b>Smoothing</b> (off by default)<br>Moves each point onto the surface around it, so walls, floors, '
            'pipes and equipment come out thinner and cleaner. Edges, corners and both faces of thin panels are '
            'kept.<br><br><b>Gentle</b>: averages over up to 9 cm, moves points up to 2 cm.<br><b>Standard</b>: '
            'over up to 28 cm where the surface allows it, moves up to 2.5 cm. Closest to RayStudio, with '
            'thinner surfaces.<br><b>Strong</b>: wide areas everywhere, moves up to 3 cm. Flattest walls, but '
            'can soften steps of 2 cm or less.<br><br>In tests with known shapes, standard left 1 mm of error on '
            'walls, 2 to 3 mm at edges and on pipes 6 cm across, and 4 mm on 3 cm pipes, from 6 mm of scanner noise.'
            '<br><br>Leave it off when you need the raw measurements, for example to check flatness or '
            'deflection. It is the slowest of these steps: with every point kept it adds 1 to 2 minutes on a '
            '3-minute scan and 4 to 6 minutes on a 9.5-minute one. Thinning makes it faster.')
        self.level_floor_box = QCheckBox('Level the floor')
        self.square_walls_box = QCheckBox('Square the walls to the axes')
        # two per row, so the window still fits a 14-inch laptop screen
        pairs = QGridLayout()
        for at, (text, combo) in enumerate((
                ('Units:', self.units_combo), ('Origin:', self.origin_combo),
                ('Colour from:', self.color_combo), ('Steam filter:', self.steam_combo),
                ('Moving things:', self.moving_combo), ('Noise filter:', self.noise_combo),
                ('Thinning:', self.thin_combo), ('Smoothing:', self.smooth_combo))):
            label = QLabel(text)
            label.setToolTip(combo.toolTip())
            combo.installEventFilter(self)  # see eventFilter
            pairs.addWidget(label, at // 2, at % 2 * 2)
            pairs.addWidget(combo, at // 2, at % 2 * 2 + 1)
        pairs.setColumnStretch(1, 1)
        pairs.setColumnStretch(3, 1)
        option_form.addRow(pairs)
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
        self.stage_row = QWidget()
        stages = QHBoxLayout(self.stage_row)
        stages.setContentsMargins(0, 0, 0, 0)
        self.stage_labels = {}
        for stage in pipeline.STAGES:
            label = QLabel(pipeline.STAGE_LABELS[stage])
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            label.setFrameShape(QFrame.Shape.StyledPanel)
            label.setWordWrap(True)
            label.setMinimumHeight(40)
            stages.addWidget(label, 1)
            self.stage_labels[stage] = label
        progress_layout.addWidget(self.stage_row)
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
        self.results_tree.setMinimumHeight(70)  # it takes whatever height is left over, and scrolls by itself
        self.results_tree.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        self.results_tree.itemDoubleClicked.connect(self._result_double_clicked)
        results_layout.addWidget(self.results_tree)
        layout.addWidget(results, 1)
        if sys.platform != 'darwin':
            for box in (folders, formats, options, progress, results):  # mac_look.py adds its own padding
                box.layout().setContentsMargins(9, 3, 9, 3)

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
        window_layout.addLayout(buttons)

        self.settings_dialog = SettingsDialog(self)
        self._build_menus()

        self.timer = QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self._tick)

        self.card_timer = QTimer(self)  # runs while the window is shown
        self.card_timer.setInterval(3000)
        self.card_timer.timeout.connect(self.look_for_cards)
        self.cards_seen.connect(self.on_cards)
        self.card_button.clicked.connect(self.choose_from_card)

        self.capture_button.clicked.connect(self.choose_capture)
        self.add_button.clicked.connect(self.choose_more)
        self.remove_button.clicked.connect(self.remove_selected)
        self.clear_button.clicked.connect(self.clear_queue)
        self.queue_tree.itemSelectionChanged.connect(self._update_queue_buttons)
        self.output_button.clicked.connect(self.choose_output)
        self.capture_edit.editingFinished.connect(lambda: self.set_capture(self.capture_edit.text()))
        self.output_edit.editingFinished.connect(lambda: self.set_output(self.output_edit.text(), chosen=True))
        self.units_combo.currentIndexChanged.connect(
            lambda: self.set_setting('units', self.units_combo.currentData()))
        self.origin_combo.currentIndexChanged.connect(
            lambda: self.set_setting('origin', self.origin_combo.currentData()))
        self.color_combo.currentIndexChanged.connect(
            lambda: self.set_setting('color_source', self.color_combo.currentData()))
        self.thin_combo.currentIndexChanged.connect(
            lambda: self.set_setting('thin_spacing_cm', self.thin_combo.currentData()))
        self.steam_combo.currentIndexChanged.connect(
            lambda: self.set_setting('steam_filter', self.steam_combo.currentData()))
        self.moving_combo.currentIndexChanged.connect(
            lambda: self.set_setting('moving_filter', self.moving_combo.currentData()))
        self.noise_combo.currentIndexChanged.connect(
            lambda: self.set_setting('noise_filter', self.noise_combo.currentData()))
        self.smooth_combo.currentIndexChanged.connect(
            lambda: self.set_setting('smooth', self.smooth_combo.currentData()))
        self.level_floor_box.toggled.connect(lambda on: self.set_setting('level_floor', bool(on)))
        self.square_walls_box.toggled.connect(lambda on: self.set_setting('square_walls', bool(on)))
        self.settings_button.clicked.connect(self.show_settings)
        self.start_button.clicked.connect(self.start)
        self.cancel_button.clicked.connect(self.cancel)
        self.reveal_button.clicked.connect(self.reveal_output)

        self.load_settings_into_widgets()
        if self.settings['last_output_dir']:
            self.output_edit.setText(self.settings['last_output_dir'])
        if len(self.settings['last_capture_dirs']) > 1:
            self.set_queue(self.settings['last_capture_dirs'], save=False)
        elif self.settings['last_capture_dir']:
            self.set_capture(self.settings['last_capture_dir'], save=False)
        else:
            self._show_capture_status('', None)
        self.reset_stages()
        self.resize(760, 720)

    # --- size ------------------------------------------------------------------------------------
    def showEvent(self, event):
        super().showEvent(event)
        if not self.fitted:
            self.fitted = True
            if sys.platform == 'win32':
                self.look_for_cards()
                self.card_timer.start()
            QTimer.singleShot(0, self.fit_to_screen)  # the title bar has its size only once the window is up

    def fit_to_screen(self):
        """Tall enough for every section, but never taller than the screen, and all of it on the screen."""
        self.scroll.setMinimumWidth(self.page.minimumSizeHint().width() + self.scroll.verticalScrollBar().sizeHint().width())
        room, frame = self.screen().availableGeometry(), self.frameGeometry()
        borders = frame.height() - self.height()
        wanted = self.height() - self.scroll.height() + self.page.sizeHint().height() + 60  # 60: more lines of results
        self.resize(self.width(), min(wanted, room.height() - borders))
        top = min(frame.top(), room.bottom() + 1 - self.height() - borders)
        self.move(frame.left(), max(top, room.top()))

    def eventFilter(self, watched, event):
        """The mouse wheel scrolls the page; over a drop-down it would change a setting unnoticed."""
        if event.type() == QEvent.Type.Wheel and isinstance(watched, QComboBox):
            event.ignore()
            return True
        return super().eventFilter(watched, event)

    # --- menus -----------------------------------------------------------------------------------
    def _build_menus(self):
        file_menu = self.menuBar().addMenu('&File')
        choose_capture = QAction('Choose capture folder…', self)
        choose_capture.setShortcut(QKeySequence.StandardKey.Open)
        choose_capture.triggered.connect(self.choose_capture)
        add_captures = QAction('Add captures…', self)
        add_captures.triggered.connect(self.choose_more)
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
        from_card = QAction('Scans on a Raven card…', self)
        from_card.triggered.connect(self.choose_from_card)
        from_card.setVisible(sys.platform == 'win32')
        for action in (choose_capture, add_captures, from_card, choose_output, None, settings_action, self.restore_action, None, quit_action):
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
                          '<p>Turns a raw 3DMakerPro Eagle or Raven capture folder (LIDAR and IMAGE bags plus '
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
                   self.level_floor_box, self.square_walls_box, self.steam_combo, self.moving_combo,
                   self.noise_combo, self.thin_combo, self.smooth_combo]
        for widget in widgets:
            widget.blockSignals(True)
        try:
            for ext, box in self.format_boxes.items():
                box.setChecked(bool(self.settings['formats'].get(ext)))
            for combo, key in ((self.units_combo, 'units'), (self.origin_combo, 'origin'),
                               (self.color_combo, 'color_source'), (self.thin_combo, 'thin_spacing_cm'),
                               (self.steam_combo, 'steam_filter'), (self.moving_combo, 'moving_filter'),
                               (self.noise_combo, 'noise_filter'), (self.smooth_combo, 'smooth')):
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
        kept = {key: self.settings[key] for key in ('last_capture_dir', 'last_output_dir', 'last_capture_dirs')}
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
        start = self.output_edit.text() or self.settings['last_output_dir'] or str(Path.home())
        folder = QFileDialog.getExistingDirectory(self, 'Choose the output folder', start)
        if folder:
            self.set_output(folder, chosen=True)
            self.output_chosen = True

    # --- a Raven's card --------------------------------------------------------------------------
    def look_for_cards(self):
        """See what the card readers hold, on a thread: a slow reader must not freeze the window."""
        if self.looking or self.worker is not None:
            return
        self.looking = True
        known = {(card.root, card.stamp): scans for card, scans in self.cards}

        def look():
            found = []
            try:
                for card in raven_card.cards():
                    try:
                        scans = known.get((card.root, card.stamp))
                        found.append((card, card.scans() if scans is None else scans))
                    except raven_card.CardError:
                        pass                    # taken out while it was read
            finally:
                try:
                    self.cards_seen.emit(found)
                except RuntimeError:
                    pass                        # the window is gone
        threading.Thread(target=look, daemon=True).start()

    def on_cards(self, found):
        self.looking = False
        before, now = ([(card.root, card.stamp) for card, _ in cards] for cards in (self.cards, found))
        self.cards = found
        if before == now or self.worker is not None:
            return
        self.card_roots.update(card.root for card, _ in found)
        lines = []
        for card, scans in found:
            text = f'Raven card in {card.root[:2]} '
            if not scans:
                text += 'No scans on it'
            else:
                text += f'{len(scans)} scan{"s, the newest" if len(scans) > 1 else ","} recorded {when(scans[0].recorded)}'
            lines.append(text if card.shut_down else f'{text}. {raven_card.NOT_SHUT_DOWN}')
        self.card_label.setText('\n'.join(lines))
        self.card_label.setStyleSheet('' if all(card.shut_down for card, _ in found) else 'color: #b8860b;')
        self.card_button.setEnabled(any(scans for _, scans in found))
        self.card_row.setVisible(bool(found))
        # what was chosen from a card may have gone, or be back
        if self.queue:
            for entry in self.queue:
                if self._from_card(entry['folder']) and entry['state'] in ('queued', 'problem'):
                    entry['problem'] = batch.check(entry['folder'])
                    entry.update(state='problem' if entry['problem'] else 'queued', message=entry['problem'] or '')
            self._refresh_queue()
            self._update_start_enabled()
        elif self._from_card(self.capture_edit.text().strip()):
            self.set_capture(self.capture_edit.text(), save=False, expand=False)

    def _from_card(self, path):
        """True for a path on a Raven card, also when that card has been taken out again."""
        return bool(path) and (os.path.splitdrive(path)[0].upper() + '\\' in self.card_roots or raven_card.is_card(path))

    def choose_from_card(self):
        scans = [scan for _, scans in self.cards for scan in scans]
        if not scans:
            QMessageBox.information(self, APP_NAME, 'No Raven card with scans found. Put the card in a card reader and wait a '
                                                    'few seconds. If Windows offers to format it, choose Cancel.')
            return
        if len(scans) > 1:
            dialog = CardDialog(scans, self)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            scans = dialog.chosen()
        self.use_from_card(scans)

    def use_from_card(self, scans):
        """Take scans from a card as the captures to process, the oldest first.

        There is no folder next to them for the results, and the last one used may belong to another place,
        so the first time the output folder is asked for.
        """
        if not self.output_chosen:
            self.output_edit.clear()
        self.set_queue([scan.path for scan in reversed(scans)])
        if not self.output_edit.text().strip():
            self.choose_output()

    def choose_more(self):
        start = self.output_edit.text() if not self.queue and not self.capture_edit.text() else \
            str(Path(self.queue[-1]['folder'] if self.queue else self.capture_edit.text()).parent)
        folder = QFileDialog.getExistingDirectory(self, 'Add a capture folder, or a folder holding captures', start)
        if folder:
            self.add_captures([folder])

    def current_folders(self):
        """The folders the next Start processes."""
        if self.queue:
            return [entry['folder'] for entry in self.queue]
        text = self.capture_edit.text().strip()
        return [text] if text else []

    def add_captures(self, paths):
        """Add capture folders and folders of captures to what is already there."""
        self.set_queue(self.current_folders() + [str(p) for p in paths])

    def set_queue(self, paths, save=True):
        """Show paths (captures and folders holding captures) as the list to process.

        One capture is shown in the simple one-capture view; two or more as a list.
        """
        folders, problems = [], []
        seen = set()
        for path in paths:
            path = str(path).strip()
            if not path:
                continue
            try:
                found = [str(f) for f in batch.find_captures(path)]
            except pipeline.PipelineError as error:
                found, problem = [path], str(error)
            else:
                problem = None
            for folder in found:
                key = os.path.normcase(os.path.abspath(folder))
                if key in seen:
                    continue
                seen.add(key)
                folders.append(folder)
                problems.append(problem if problem is not None else batch.check(folder))
        if len(folders) <= 1:
            self.queue = []
            self._show_queue(False)
            if save:
                self.set_setting('last_capture_dirs', [])
            self.set_capture(folders[0] if folders else '', save=save, expand=False)
            return
        self.queue = [{'folder': folder, 'problem': problem, 'state': 'problem' if problem else 'queued',
                       'stage': '', 'fraction': None, 'message': problem or '', 'started': None, 'seconds': None}
                      for folder, problem in zip(folders, problems)]
        self.capture = None
        self.capture_edit.setText('')
        self._show_queue(True)
        from_card = any(self._from_card(folder) for folder in folders)  # not there any more at the next start
        if save:
            self.set_setting('last_capture_dirs', [] if from_card else folders)
        if not from_card and (self.output_follows_capture or not self.output_edit.text().strip()):
            first_good = next((entry['folder'] for entry in self.queue if not entry['problem']), folders[0])
            self.set_output(default_output_for(first_good), chosen=False)
        self._refresh_queue()
        self._update_start_enabled()

    def _show_queue(self, on):
        self.queue_box.setVisible(on)
        self.capture_edit.setVisible(not on)
        self.capture_label.setText('Captures:' if on else 'Capture:')
        self.capture_button.setText('Choose…')
        self.stage_row.setVisible(not on)
        if on:
            self.reset_stages()

    def _refresh_queue(self):
        """Redraw the list from self.queue and summarise it under the list."""
        tree = self.queue_tree
        while tree.topLevelItemCount() < len(self.queue):
            tree.addTopLevelItem(QTreeWidgetItem(['', '', '', '']))
        while tree.topLevelItemCount() > len(self.queue):
            tree.takeTopLevelItem(tree.topLevelItemCount() - 1)
        colours = {'ok': '#2e8b57', 'failed': '#d0342c', 'problem': '#d0342c', 'cancelled': '#b8860b'}
        for index, entry in enumerate(self.queue):
            item = tree.topLevelItem(index)
            item.setText(0, Path(entry['folder']).name)
            item.setToolTip(0, entry['folder'])
            state = entry['state']
            if state == 'running' and entry['fraction'] is not None and entry['stage'] == 'export':
                status = f'Running {entry["fraction"]:.0%}'
            else:
                status = STATE_LABELS.get(state, state)
            item.setText(1, status)
            item.setText(2, pipeline.STAGE_LABELS.get(entry['stage'], '') if state in ('running', 'waiting') else '')
            seconds = entry['seconds']
            if seconds is None and entry['started'] is not None:
                seconds = time.monotonic() - entry['started']
            item.setText(3, format_elapsed(seconds) if seconds is not None else '')
            tip = entry['message'] if state in ('failed', 'problem') else entry['folder']
            for column in (1, 2):
                item.setToolTip(column, tip)
            brush = QBrush(QColor(colours[state])) if state in colours else QBrush()
            item.setForeground(1, brush)
        ready = [entry for entry in self.queue if not entry['problem']]
        bad = len(self.queue) - len(ready)
        text = f'{len(ready)} capture{"s" if len(ready) != 1 else ""} to process'
        if bad:
            text += f'; {bad} folder{"s" if bad != 1 else ""} with a problem (hover for the reason) will be reported, not processed'
        if ready and bad:
            self.capture_status.setText(text)
            self.capture_status.setStyleSheet('color: #b8860b;')
        else:
            self._show_capture_status(text, bool(ready))
        self._update_queue_buttons()

    def _update_queue_buttons(self):
        idle = self.worker is None
        self.remove_button.setEnabled(idle and bool(self.queue_tree.selectedItems()))
        self.clear_button.setEnabled(idle and bool(self.queue))

    def remove_selected(self):
        rows = {self.queue_tree.indexOfTopLevelItem(item) for item in self.queue_tree.selectedItems()}
        self.set_queue([entry['folder'] for index, entry in enumerate(self.queue) if index not in rows])

    def clear_queue(self):
        self.set_queue([])

    def set_capture(self, folder, save=True, expand=True):
        """Validate folder as a capture; remembers it either way so the user sees what they picked.

        A folder that holds several captures (one level down) becomes the list of captures.
        """
        folder = str(folder).strip()
        if expand and folder:
            try:
                found = batch.find_captures(folder)
            except pipeline.PipelineError:
                found = []
            if len(found) > 1 or (len(found) == 1 and Path(found[0]) != Path(folder)):
                self.set_queue([str(f) for f in found], save=save)
                return
            if self.queue:
                self.queue = []
                self._show_queue(False)
                if save:
                    self.set_setting('last_capture_dirs', [])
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
                    f'{self.capture.scanner} capture {self.capture.name}{" on the card" if self.capture.on_card else ""}: {bags} LiDAR bag{"s" if bags != 1 else ""}, '
                    'camera bag and calibration found', True)
                if save and not self.capture.on_card:
                    self.set_setting('last_capture_dir', str(self.capture.folder))
                if not self.capture.on_card and (self.output_follows_capture or not self.output_edit.text().strip()):
                    self.set_output(default_output_for(self.capture.folder), chosen=False)
        self._update_start_enabled()

    def set_output(self, folder, chosen):
        folder = str(folder).strip()
        self.output_edit.setText(folder)
        if chosen:
            self.output_follows_capture = False
            self.output_chosen = self.output_chosen or (bool(folder) and folder != self.settings['last_output_dir'])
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
        if self._dropped_folders(event) and self.worker is None:
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        self.dragEnterEvent(event)

    def dropEvent(self, event):
        folders = self._dropped_folders(event)
        if folders and self.worker is None:
            self.drop_folders(folders)
            event.acceptProposedAction()

    def drop_folders(self, folders):
        """One folder replaces the capture (as before); several, or a drop onto a list, add to it."""
        if len(folders) == 1 and not self.queue:
            self.set_capture(folders[0])
        else:
            self.add_captures(folders)

    @staticmethod
    def _dropped_folders(event):
        mime = event.mimeData()
        if not mime.hasUrls():
            return []
        folders = []
        for url in mime.urls():
            if url.isLocalFile():
                path = Path(url.toLocalFile())
                if path.is_file() and path.parent.name == 'calibration':
                    path = path.parent.parent
                elif path.is_file():
                    path = path.parent   # a bag dropped from inside the capture
                if path.is_dir() and str(path) not in folders:
                    folders.append(str(path))
        return folders

    # --- running ---------------------------------------------------------------------------------
    def _update_start_enabled(self):
        has_input = (any(not entry['problem'] for entry in self.queue) if self.queue else self.capture is not None)
        ready = (self.worker is None and has_input and bool(self.output_edit.text().strip())
                 and any(self.settings['formats'].get(ext) for ext in settings_module.FORMATS))
        self.start_button.setEnabled(ready)

    def _set_inputs_enabled(self, enabled):
        for widget in (self.capture_edit, self.capture_button, self.add_button, self.card_button, self.output_edit, self.output_button,
                       self.units_combo, self.origin_combo, self.color_combo, self.level_floor_box,
                       self.square_walls_box, self.steam_combo, self.moving_combo, self.noise_combo,
                       self.thin_combo, self.smooth_combo, self.settings_button,
                       self.restore_action,
                       *self.format_boxes.values()):
            widget.setEnabled(enabled)
        self.settings_dialog.setEnabled(enabled)
        self._update_queue_buttons()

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
        if self.queue:
            self.start_batch()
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
        self.output_chosen = True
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
        if isinstance(self.worker, BatchWorker):
            self.message_label.setText('Cancelling… stopping every capture')
        else:
            self.message_label.setText('Cancelling… (stops at the end of the current step)')

    # --- several captures ------------------------------------------------------------------------
    def start_batch(self):
        output = self.output_edit.text().strip()
        if not output:
            QMessageBox.warning(self, APP_NAME, 'Choose an output folder first.')
            return
        self.set_output(output, chosen=not self.output_follows_capture)
        for entry in self.queue:   # the folder may have changed since it was added
            entry['problem'] = batch.check(entry['folder'])
            entry.update(state='problem' if entry['problem'] else 'queued', stage='', fraction=None,
                         message=entry['problem'] or '', started=None, seconds=None)
        runnable = [entry for entry in self.queue if not entry['problem']]
        if not runnable:
            self._refresh_queue()
            return
        self.output_chosen = True
        self.batch_entries = runnable
        self.current_stage = None
        self.batch_report = None
        self.last_report = None
        self.results_tree.clear()
        self.reveal_button.setEnabled(False)
        plan = batch.plan_for(len(runnable), self.settings['batch_jobs'], threads=self.settings['threads'])
        self.plan_text = plan.reason
        self.progress_bar.setRange(0, 1000)
        self.progress_bar.setValue(0)
        self.message_label.setText(f'Starting {len(runnable)} captures ({plan.reason})')
        self.started_at = time.monotonic()
        self.elapsed_label.setText('0:00')
        self.timer.start()
        self.worker = BatchWorker([entry['folder'] for entry in runnable], output, self.settings, self)
        self.worker.progressed.connect(self.on_batch_progress)
        self.worker.completed.connect(self.on_batch_completed)
        self.worker.crashed.connect(self.on_failed)
        self.worker.finished.connect(self.on_worker_finished)
        self._set_inputs_enabled(False)
        self.start_button.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self._refresh_queue()
        self.worker.start()

    def on_batch_progress(self, index, state, stage, fraction, message):
        entry = self.batch_entries[index]
        if entry['started'] is None and state in ('waiting', 'running'):
            entry['started'] = time.monotonic()
        if state in ('ok', 'failed', 'cancelled') and entry['started'] is not None and entry['seconds'] is None:
            entry['seconds'] = time.monotonic() - entry['started']
        entry.update(state=state, stage=stage or entry['stage'], fraction=fraction)
        if message:
            entry['message'] = message
        self._refresh_queue()
        self._update_batch_summary()

    def _update_batch_summary(self):
        entries = self.batch_entries
        overall = sum(capture_fraction(e['state'], e['stage'], e['fraction']) for e in entries) / len(entries)
        self.progress_bar.setValue(int(overall * 1000))
        finished = sum(1 for e in entries if e['state'] in ('ok', 'failed', 'cancelled'))
        active = [e for e in entries if e['state'] in ('running', 'waiting')]
        parts = [f'{finished} of {len(entries)} finished']
        for entry in active:
            label = pipeline.STAGE_LABELS.get(entry['stage'], '')
            parts.append(f'{Path(entry["folder"]).name}: {label}' + (' (waiting)' if entry['state'] == 'waiting' else ''))
        if self.worker is not None and not self.worker.cancel_event.is_set():
            self.message_label.setText(' · '.join(parts))

    def _tick(self):
        if self.started_at is not None:
            self.elapsed_label.setText(format_elapsed(time.monotonic() - self.started_at))
        if self.queue and self.worker is not None:
            self._refresh_queue()

    def on_batch_completed(self, report):
        self.timer.stop()
        self.elapsed_label.setText(format_elapsed(report.get('seconds') or 0))
        self.batch_report = report
        items = report.get('items', [])
        for entry, item in zip(self.batch_entries, items):
            entry.update(state=item.state, seconds=item.seconds if item.seconds is not None else entry['seconds'])
            if item.error:
                entry['message'] = item.error
            entry['details'] = item.details
        self._refresh_queue()
        counts = report.get('counts', {})
        finished = counts.get('ok', 0) + counts.get('failed', 0)
        self.progress_bar.setValue(1000 if not report.get('cancelled') else
                                   int(1000 * finished / max(1, len(self.batch_entries))))
        text = f"{counts.get('ok', 0)} done"
        if counts.get('failed'):
            text += f", {counts['failed']} failed"
        if counts.get('cancelled'):
            text += f", {counts['cancelled']} cancelled"
        problems = sum(1 for entry in self.queue if entry['state'] == 'problem')
        if problems:
            text += f', {problems} skipped (not a capture)'
        self.message_label.setText(('Cancelled: ' if report.get('cancelled') else 'Finished: ') + text +
                                   f' in {format_elapsed(report.get("seconds") or 0)}')
        self.show_batch_results(report)

    def show_batch_results(self, report):
        """The files of every capture, grouped by capture; failures show their message."""
        self.results_tree.clear()
        self.results_tree.setRootIsDecorated(True)
        output_dir = Path(self.worker.output_dir if self.worker else self.output_edit.text())
        red, amber = QBrush(QColor('#d0342c')), QBrush(QColor('#b8860b'))
        for entry, item in zip(self.batch_entries, report.get('items', [])):
            label = {'ok': 'Done', 'failed': 'Failed', 'cancelled': 'Cancelled'}.get(item.state, item.state)
            seconds = f' in {format_elapsed(item.seconds)}' if item.seconds is not None else ''
            top = QTreeWidgetItem([f'{item.name}: {label}{seconds}', ''])
            top.setData(0, Qt.ItemDataRole.UserRole, entry['folder'])
            top.setToolTip(0, entry['folder'])
            self.results_tree.addTopLevelItem(top)
            if item.state == 'ok':
                files = [Path(o['path']) for o in item.outputs] + [output_dir / f'{item.name}.report.json']
                files = [extra for path in files for extra in (path, Path(str(path) + '.transform.json'))
                         if extra == path or extra.is_file()]
                for path in files:
                    size = path.stat().st_size if path.is_file() else None
                    child = QTreeWidgetItem([path.name, human_size(size) if size is not None else 'missing'])
                    child.setData(0, Qt.ItemDataRole.UserRole, str(path))
                    child.setToolTip(0, str(path))
                    child.setTextAlignment(1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                    top.addChild(child)
                top.setExpanded(len(report.get('items', [])) <= 3)
                warning = pipeline.floor_warning(item.outputs)
                if warning:
                    message = QTreeWidgetItem([warning, ''])
                    message.setForeground(0, amber)
                    message.setToolTip(0, warning)
                    top.insertChild(0, message)
                    message.setFirstColumnSpanned(True)
                    top.setExpanded(True)
            else:
                top.setForeground(0, red if item.state == 'failed' else amber)
                if item.state == 'failed':
                    message = QTreeWidgetItem([item.error or 'Failed', 'details…' if item.details else ''])
                    message.setForeground(0, red)
                    message.setToolTip(0, item.error)
                    message.setData(0, Qt.ItemDataRole.UserRole + 1, item.details or item.error)
                    top.addChild(message)
                    message.setFirstColumnSpanned(True)
                    top.setExpanded(True)
        for entry in self.queue:
            if entry['state'] == 'problem':
                top = QTreeWidgetItem([f'{Path(entry["folder"]).name}: Skipped', ''])
                top.setForeground(0, red)
                self.results_tree.addTopLevelItem(top)
                reason = QTreeWidgetItem([entry['problem'], ''])
                reason.setToolTip(0, entry['problem'])
                reason.setData(0, Qt.ItemDataRole.UserRole + 1, entry['problem'])
                top.addChild(reason)
                reason.setFirstColumnSpanned(True)
                top.setExpanded(True)
        if report.get('report_path'):
            path = Path(report['report_path'])
            item = QTreeWidgetItem([path.name, human_size(path.stat().st_size) if path.is_file() else ''])
            item.setData(0, Qt.ItemDataRole.UserRole, str(path))
            item.setToolTip(0, 'Summary of the whole batch')
            self.results_tree.addTopLevelItem(item)
        self.reveal_button.setEnabled(True)

    def _result_double_clicked(self, item, _column):
        details = item.data(0, Qt.ItemDataRole.UserRole + 1)
        if details:
            box = QMessageBox(QMessageBox.Icon.Warning, APP_NAME, item.text(0), parent=self)
            if details != item.text(0):
                box.setDetailedText(details)
            self.error_box = box
            box.open()
            return
        target = item.data(0, Qt.ItemDataRole.UserRole)
        if target:
            reveal(target)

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
        text = f'Finished in {format_elapsed(total)}' if total is not None else 'Finished'
        warning = pipeline.floor_warning(report.get('outputs', []))
        self.message_label.setText(f'{text}. {warning}' if warning else text)

    def show_results(self, report):
        self.results_tree.clear()
        self.results_tree.setRootIsDecorated(False)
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
        elif self.batch_report and self.batch_report.get('report_path'):
            target = self.batch_report['report_path']
        if target:
            reveal(target)

    def closeEvent(self, event):
        if self.worker is not None:
            if not self.close_when_stopped:
                answer = QMessageBox.question(self, APP_NAME, 'Captures are being processed. Stop them and quit?'
                                              if self.queue else 'A capture is being processed. Stop it and quit?')
                if answer != QMessageBox.StandardButton.Yes:
                    event.ignore()
                    return
                self.close_when_stopped = True
                self.cancel()
            event.ignore()   # closes from on_worker_finished once the worker has stopped
            return
        self.card_timer.stop()
        self.settings_dialog.close()
        event.accept()


def main():
    """Open the window; returns the exit code."""
    # Set before the QApplication exists: macOS builds the application menu ("About …",
    # "Quit …") from the name at construction time, which would otherwise be __main__.py.
    QApplication.setApplicationName(APP_NAME)
    app = QApplication.instance() or QApplication([APP_NAME])
    app.setApplicationVersion(__version__)
    if sys.platform != 'darwin':
        # Windows and Linux: draw the window the way it looks on a Mac (see mac_look.py).
        from rawlidarprocessor import mac_look
        mac_look.apply(app)
    window = MainWindow()
    window.show()
    window.raise_()
    return app.exec()


if __name__ == '__main__':
    sys.exit(main())
