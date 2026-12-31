"""Offscreen tests for the RawLidarProcessor window (no scanner data or native tools needed)."""
import json
import os
import threading
import time

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest  # noqa: E402
from PyQt6.QtCore import QPoint, QPointF, Qt  # noqa: E402
from PyQt6.QtGui import QWheelEvent  # noqa: E402
from PyQt6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from rawlidarprocessor import APP_NAME, __version__, gui, pipeline, settings as settings_module  # noqa: E402


@pytest.fixture(scope='module')
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def settings_file(tmp_path, monkeypatch):
    target = tmp_path / 'settings.json'
    monkeypatch.setenv('RAWLIDARPROCESSOR_SETTINGS', str(target))
    return target


@pytest.fixture
def capture(tmp_path):
    folder = tmp_path / 'captures' / '20200101120000'
    (folder / 'calibration').mkdir(parents=True)
    (folder / 'LIDAR_0.bag').write_bytes(b'')
    (folder / 'IMAGE_0.bag').write_bytes(b'')
    (folder / 'calibration' / 'calib.json').write_text('{}')
    return folder


@pytest.fixture
def window(app, settings_file):
    created = []

    def make():
        w = gui.MainWindow()
        created.append(w)
        return w
    yield make
    for w in created:
        w.worker = None
        w.close()
        w.deleteLater()
    app.processEvents()


def wait_for(app, condition, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.01)
    return False


def test_defaults_check_e57_and_rcs_only(window, settings_file):
    w = window()
    assert w.windowTitle() == f'{APP_NAME} {__version__}'
    checked = {ext for ext, box in w.format_boxes.items() if box.isChecked()}
    assert checked == {'e57', 'rcs'}
    assert list(w.format_boxes) == list(settings_module.FORMATS)
    assert w.units_combo.currentData() == 'meters'
    assert w.origin_combo.currentData() == 'lower-left'
    assert w.color_combo.currentData() == 'eagle'
    assert w.level_floor_box.isChecked() and w.square_walls_box.isChecked()
    assert not w.start_button.isEnabled()  # no capture yet
    assert not settings_file.exists()       # nothing saved until something changes


def test_insta360_listed_but_disabled(window):
    w = window()
    index = w.color_combo.findData('insta360')
    assert index >= 0
    assert 'coming later' in w.color_combo.itemText(index)
    assert not w.color_combo.model().item(index).isEnabled()


def test_settings_round_trip_through_widgets(window, settings_file, capture, tmp_path):
    w = window()
    w.format_boxes['las'].setChecked(True)
    w.format_boxes['rcs'].setChecked(False)
    w.units_combo.setCurrentIndex(w.units_combo.findData('feet'))
    w.origin_combo.setCurrentIndex(w.origin_combo.findData('walk-start'))
    w.level_floor_box.setChecked(False)
    w.square_walls_box.setChecked(False)
    d = w.settings_dialog
    d.normals.setChecked(False)
    d.loop_closure.setChecked(True)
    d.keep_work_files.setChecked(False)
    d.threads.setValue(2)
    d.time_window.setValue(3.5)
    w.set_capture(str(capture))
    output = tmp_path / 'elsewhere'
    w.set_output(str(output), chosen=True)

    saved = json.loads(settings_file.read_text())
    assert saved['formats']['las'] and not saved['formats']['rcs'] and saved['formats']['e57']
    assert saved['units'] == 'feet' and saved['origin'] == 'walk-start'
    assert saved['level_floor'] is False and saved['square_walls'] is False
    assert saved['normals'] is False and saved['loop_closure'] is True and saved['keep_work_files'] is False
    assert saved['threads'] == 2 and saved['time_window_s'] == 3.5
    assert saved['last_capture_dir'] == str(capture) and saved['last_output_dir'] == str(output)

    again = window()  # a relaunch
    assert {ext for ext, box in again.format_boxes.items() if box.isChecked()} == {'e57', 'las'}
    assert again.units_combo.currentData() == 'feet'
    assert again.origin_combo.currentData() == 'walk-start'
    assert not again.level_floor_box.isChecked() and not again.square_walls_box.isChecked()
    assert not again.settings_dialog.normals.isChecked()
    assert again.settings_dialog.loop_closure.isChecked()
    assert not again.settings_dialog.keep_work_files.isChecked()
    assert again.settings_dialog.threads.value() == 2
    assert again.settings_dialog.time_window.value() == 3.5
    assert again.capture_edit.text() == str(capture) and again.capture is not None
    assert again.output_edit.text() == str(output)
    assert again.start_button.isEnabled()

    again.restore_defaults()
    saved = json.loads(settings_file.read_text())
    assert saved['formats'] == settings_module.DEFAULTS['formats']
    assert saved['units'] == 'meters' and saved['loop_closure'] is False and saved['threads'] == 0
    assert saved['last_capture_dir'] == str(capture)  # folders are remembered, not reset
    assert {ext for ext, box in again.format_boxes.items() if box.isChecked()} == {'e57', 'rcs'}
    assert again.settings_dialog.normals.isChecked()


def test_capture_validation(window, capture, tmp_path, settings_file):
    w = window()
    w.set_capture(str(tmp_path))
    assert w.capture is None
    assert 'not an Eagle or Raven capture folder' in w.capture_status.text()
    assert 'LIDAR_*.bag' in w.capture_status.text()
    assert not w.start_button.isEnabled()

    w.set_capture(str(tmp_path / 'does-not-exist'))
    assert w.capture is None and 'Not a folder' in w.capture_status.text()

    w.set_capture(str(capture))
    assert w.capture is not None and w.capture.name == capture.name
    assert w.capture_status.text().startswith('✓')
    # with no output chosen yet, an 'output' folder next to the capture is proposed
    assert w.output_edit.text() == str(capture.parent / 'output')
    assert w.start_button.isEnabled()
    for ext in w.format_boxes:
        w.format_boxes[ext].setChecked(False)
    assert not w.start_button.isEnabled()  # no format, no start


def test_run_with_patched_pipeline(window, capture, tmp_path, monkeypatch, app):
    output = tmp_path / 'out'
    seen = {}

    def fake_run(capture_dir, output_dir, settings, progress=None, cancel=None):
        seen.update(capture=capture_dir, output=output_dir, settings=settings,
                    thread=threading.current_thread() is threading.main_thread())
        Path = pipeline.Path
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        for stage in pipeline.STAGES:
            progress(stage, None, f'{stage} working')
            progress(stage, 0.5, f'{stage} half')
        files = []
        for ext in ('e57', 'rcs'):
            path = out / f'{Path(capture_dir).name}.{ext}'
            path.write_bytes(b'x' * 2048)
            files.append({'format': ext, 'path': str(path), 'bytes': 2048, 'points': 10, 'seconds': 0.1})
        (out / f'{Path(capture_dir).name}.report.json').write_text('{}')
        progress('export', 1.0, 'Done')
        return {'capture': Path(capture_dir).name, 'outputs': files, 'total_seconds': 1.0}

    monkeypatch.setattr(pipeline, 'run', fake_run)
    w = window()
    w.set_capture(str(capture))
    w.set_output(str(output), chosen=True)
    w.start()
    assert w.worker is not None and w.cancel_button.isEnabled() and not w.capture_button.isEnabled()
    assert wait_for(app, lambda: w.worker is None)
    assert seen['thread'] is False  # ran off the UI thread
    assert seen['output'] == str(output) and seen['settings']['formats']['e57']
    names = [w.results_tree.topLevelItem(i).text(0) for i in range(w.results_tree.topLevelItemCount())]
    assert names == [f'{capture.name}.e57', f'{capture.name}.rcs', f'{capture.name}.report.json']
    assert w.results_tree.topLevelItem(0).text(1) == '2.0 KB'
    assert w.reveal_button.isEnabled()
    assert w.message_label.text().startswith('Finished')
    assert w.stage_labels['export'].property('state') == 'done'
    assert w.stage_labels['slam'].property('state') == 'done'
    assert w.capture_button.isEnabled() and w.start_button.isEnabled() and not w.cancel_button.isEnabled()


def test_cancel_stops_the_run(window, capture, tmp_path, monkeypatch, app):
    started = threading.Event()

    def slow_run(capture_dir, output_dir, settings, progress=None, cancel=None):
        progress('slam', None, 'Reading the LiDAR bag')
        started.set()
        for _ in range(1000):
            if cancel.is_set():
                raise pipeline.Cancelled()
            time.sleep(0.01)
        raise AssertionError('cancel was never seen')

    monkeypatch.setattr(pipeline, 'run', slow_run)
    w = window()
    w.set_capture(str(capture))
    w.set_output(str(tmp_path / 'out'), chosen=True)
    w.start()
    assert wait_for(app, started.is_set)
    w.cancel()
    assert wait_for(app, lambda: w.worker is None, timeout=5)
    assert w.message_label.text() == 'Cancelled'
    assert w.results_tree.topLevelItemCount() == 0


def _run_and_capture_error(window, capture, tmp_path, monkeypatch, app, error):
    def failing_run(*args, **kwargs):
        raise error
    monkeypatch.setattr(pipeline, 'run', failing_run)
    monkeypatch.setattr(QMessageBox, 'open', lambda self: None)  # do not block on the dialog
    w = window()
    w.set_capture(str(capture))
    w.set_output(str(tmp_path / 'out'), chosen=True)
    w.start()
    assert wait_for(app, lambda: w.worker is None)
    return w


def test_pipeline_error_shows_message(window, capture, tmp_path, monkeypatch, app):
    w = _run_and_capture_error(window, capture, tmp_path, monkeypatch, app,
                               pipeline.PipelineError('rcs_export is not built'))
    assert w.error_box.text() == 'rcs_export is not built'
    assert not w.error_box.detailedText()
    assert 'rcs_export is not built' in w.message_label.text()


@pytest.mark.parametrize('note', ['', 'too few flat walls'])
def test_a_floor_that_was_not_clear_is_said(window, note):
    w = window()
    w.on_succeeded({'total_seconds': 75, 'outputs': [{'path': 'scan.rcs', 'floor_note': note}]})
    assert w.message_label.text() == 'Finished in 1:15' + (f'. Check the floor: {note}' if note else '')


def test_unexpected_error_shows_traceback(window, capture, tmp_path, monkeypatch, app):
    w = _run_and_capture_error(window, capture, tmp_path, monkeypatch, app, RuntimeError('GPU colorizer failed'))
    assert 'RuntimeError: GPU colorizer failed' in w.error_box.text()
    assert 'Traceback' in w.error_box.detailedText()


def test_helpers():
    assert gui.human_size(512) == '512 B'
    assert gui.human_size(5 * 1024 * 1024) == '5.0 MB'
    assert gui.format_elapsed(75) == '1:15'
    assert gui.format_elapsed(3725) == '1:02:05'


# --- several captures --------------------------------------------------------------------------
from test_rawlidarprocessor_batch import FAKE_CHILD, make_capture  # noqa: E402
from rawlidarprocessor import batch  # noqa: E402


@pytest.fixture
def fake_child(tmp_path, monkeypatch):
    import sys
    script = tmp_path / 'fake_child.py'
    script.write_text(FAKE_CHILD)
    (tmp_path / 'gates.log').write_text('')
    monkeypatch.setenv('FAKE_GATE_LOG', str(tmp_path / 'gates.log'))
    monkeypatch.setattr(batch, 'child_command',
                        lambda capture, output, settings_path: [sys.executable, str(script), str(settings_path),
                                                                str(capture), str(output)])


def queue_rows(w):
    tree = w.queue_tree
    return [(tree.topLevelItem(i).text(0), tree.topLevelItem(i).text(1)) for i in range(tree.topLevelItemCount())]


def test_parent_folder_becomes_a_list_and_persists(window, tmp_path, settings_file):
    parent = tmp_path / 'day'
    make_capture(parent, 'a')
    make_capture(parent, 'b')
    broken = make_capture(parent, 'c', complete=False)
    w = window()
    w.show()
    w.set_capture(str(parent))
    assert w.queue_box.isVisible() and not w.capture_edit.isVisible() and not w.stage_row.isVisible()
    assert queue_rows(w) == [('a', 'Queued'), ('b', 'Queued'), ('c', 'Not a capture')]
    assert 'missing IMAGE_*.bag' in w.queue_tree.topLevelItem(2).toolTip(1)
    assert '2 captures to process' in w.capture_status.text() and '1 folder with a problem' in w.capture_status.text()
    assert w.output_edit.text() == str(parent / 'output')
    assert w.start_button.isEnabled()
    saved = json.loads(settings_file.read_text())
    assert saved['last_capture_dirs'] == [str(parent / 'a'), str(parent / 'b'), str(broken)]

    again = window()  # relaunch: the list comes back
    assert [row[0] for row in queue_rows(again)] == ['a', 'b', 'c']

    again.queue_tree.topLevelItem(2).setSelected(True)
    again.remove_selected()
    assert [row[0] for row in queue_rows(again)] == ['a', 'b']
    again.queue_tree.topLevelItem(1).setSelected(True)
    again.remove_selected()   # one left: back to the simple one-capture view
    assert not again.queue and again.capture_edit.text() == str(parent / 'a') and again.capture is not None
    assert json.loads(settings_file.read_text())['last_capture_dirs'] == []


def test_drops_and_add(window, tmp_path):
    first = make_capture(tmp_path, 'first')
    second = make_capture(tmp_path, 'second')
    third = make_capture(tmp_path, 'third')
    w = window()
    w.drop_folders([str(first)])
    assert w.capture is not None and not w.queue           # one folder: as before
    w.drop_folders([str(second)])
    assert w.capture.name == 'second' and not w.queue      # still replaces in the one-capture view
    w.add_captures([str(first)])
    assert [row[0] for row in queue_rows(w)] == ['second', 'first']
    w.drop_folders([str(third), str(first)])               # onto a list: adds, without duplicates
    assert [row[0] for row in queue_rows(w)] == ['second', 'first', 'third']
    w.clear_queue()
    assert not w.queue and w.capture is None and not w.start_button.isEnabled()


def test_jobs_setting_persists(window, settings_file):
    w = window()
    combo = w.settings_dialog.jobs
    assert combo.currentData() == 0 and 'On this computer' in w.settings_dialog.jobs_note.text()
    combo.setCurrentIndex(combo.findData(1))
    assert json.loads(settings_file.read_text())['batch_jobs'] == 1
    assert 'one at a time' in w.settings_dialog.jobs_note.text()
    assert window().settings_dialog.jobs.currentData() == 1


def test_batch_run_in_the_window(window, tmp_path, fake_child, app):
    parent = tmp_path / 'day'
    for name in ('a_good', 'b_fail', 'c_good'):
        make_capture(parent, name)
    make_capture(parent, 'd_broken', complete=False)
    w = window()
    w.set_capture(str(parent))
    w.set_output(str(tmp_path / 'out'), chosen=True)
    w.start()
    assert isinstance(w.worker, gui.BatchWorker) and w.cancel_button.isEnabled()
    assert not w.add_button.isEnabled() and not w.clear_button.isEnabled()
    assert wait_for(app, lambda: w.worker is None, timeout=30)
    assert queue_rows(w) == [('a_good', 'Done'), ('b_fail', 'Failed'), ('c_good', 'Done'), ('d_broken', 'Not a capture')]
    assert 'GPU colorizer failed' in w.queue_tree.topLevelItem(1).toolTip(1)
    assert w.progress_bar.value() == 1000
    assert w.message_label.text().startswith('Finished: 2 done, 1 failed, 1 skipped')
    tree = w.results_tree
    tops = [tree.topLevelItem(i) for i in range(tree.topLevelItemCount())]
    assert tops[0].text(0).startswith('a_good: Done')
    assert [tops[0].child(i).text(0) for i in range(tops[0].childCount())] == ['a_good.e57', 'a_good.rcs',
                                                                                'a_good.report.json']
    assert tops[1].text(0) == 'b_fail: Failed' or tops[1].text(0).startswith('b_fail: Failed')
    assert tops[1].child(0).text(0) == 'GPU colorizer failed'
    assert tops[3].text(0) == 'd_broken: Skipped' and 'missing' in tops[3].child(0).text(0)
    assert tops[-1].text(0).startswith('batch-') and tops[-1].text(0).endswith('.report.json')
    assert w.start_button.isEnabled() and w.add_button.isEnabled() and w.reveal_button.isEnabled()


def test_batch_cancel_in_the_window(window, tmp_path, fake_child, app):
    for name in ('slow1', 'slow2', 'slow3'):
        make_capture(tmp_path / 'day', name)
    w = window()
    w.set_capture(str(tmp_path / 'day'))
    w.set_output(str(tmp_path / 'out'), chosen=True)
    w.start()
    assert wait_for(app, lambda: (tmp_path / 'out' / 'slow1.pid').exists(), timeout=20)
    w.cancel()
    assert 'stopping every capture' in w.message_label.text()
    assert wait_for(app, lambda: w.worker is None, timeout=20)
    assert all(status == 'Cancelled' for _, status in queue_rows(w))
    assert w.message_label.text().startswith('Cancelled: 0 done, 3 cancelled')
    assert w.progress_bar.value() == 0


def test_capture_fraction():
    assert gui.capture_fraction('queued', '', None) == 0
    assert gui.capture_fraction('running', 'slam', None) == 0
    assert sum(gui.STAGE_WEIGHTS.values()) == pytest.approx(1)
    assert gui.capture_fraction('running', 'color', None) == pytest.approx(gui.STAGE_WEIGHTS['slam'])
    assert gui.capture_fraction('running', 'export', 0.5) == pytest.approx(1 - gui.STAGE_WEIGHTS['export'] / 2)
    assert gui.capture_fraction('failed', 'color', None) == 1


def test_batch_results_show_reasons_expanded(window, tmp_path, fake_child, app):
    parent = tmp_path / 'day'
    make_capture(parent, 'a_good')
    make_capture(parent, 'b_fail')
    make_capture(parent, 'c_broken', complete=False)
    w = window()
    w.set_capture(str(parent))
    w.set_output(str(tmp_path / 'out'), chosen=True)
    w.start()
    assert wait_for(app, lambda: w.worker is None, timeout=30)
    tree = w.results_tree
    tops = {tree.topLevelItem(i).text(0).split(':')[0]: tree.topLevelItem(i) for i in range(tree.topLevelItemCount())}
    for name in ('b_fail', 'c_broken'):
        assert tops[name].isExpanded() and tops[name].child(0).isFirstColumnSpanned()
    assert 'missing IMAGE_*.bag' in tops['c_broken'].child(0).text(0)


@pytest.mark.parametrize('batch_list', [False, True])
def test_start_stays_in_view_on_a_small_screen(window, app, batch_list):
    w = window()
    w.show()
    w.queue_box.setVisible(batch_list)
    assert wait_for(app, lambda: w.fitted)
    app.processEvents()
    room = w.screen().availableGeometry()
    assert w.frameGeometry().height() <= room.height() and w.frameGeometry().bottom() <= room.bottom()
    w.resize(w.width(), 520)                                           # a low screen, or Windows set to large text
    app.processEvents()
    assert w.height() == 520
    for button in (w.start_button, w.cancel_button, w.reveal_button):
        assert w.rect().contains(button.mapTo(w, button.rect().bottomRight()))
    bar = w.scroll.verticalScrollBar()
    assert bar.maximum() > 0                                           # the rest is reached by scrolling
    bar.setValue(bar.maximum())
    app.processEvents()
    assert w.scroll.rect().contains(w.results_tree.mapTo(w.scroll, w.results_tree.rect().bottomRight()))


def test_the_mouse_wheel_does_not_change_a_setting(window, app, settings_file):
    w = window()
    w.show()
    app.processEvents()
    for combo in (w.units_combo, w.noise_combo, w.smooth_combo, w.thin_combo):
        at = QPointF(combo.rect().center())
        app.sendEvent(combo, QWheelEvent(at, QPointF(combo.mapToGlobal(at.toPoint())), QPoint(0, 0), QPoint(0, -120),
                                         Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False))
        assert combo.currentIndex() == 0
    assert not settings_file.exists()
