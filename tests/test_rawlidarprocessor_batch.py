"""Batch processing: discovery, the automatic concurrency rule, failure isolation and cancel.

The heavy work is replaced by a small fake child that speaks the real parent/child protocol,
so the process handling, stage gates and kill-on-cancel are exercised for real.
"""
import copy
import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path

import pytest

from raven_app import eagle_cameras
from rawlidarprocessor import __main__ as cli, batch, pipeline, settings as settings_module

FAKE_CHILD = r'''
import json, os, sys, time
from pathlib import Path
PROTOCOL = '@@RLP '
settings_path, capture, output = sys.argv[1:]
settings = json.loads(Path(settings_path).read_text())
name = Path(capture).name
log = Path(os.environ['FAKE_GATE_LOG'] + '.' + name)   # one file per child, see GateLog

def send(**m):
    sys.stdout.write(PROTOCOL + json.dumps(m) + '\n'); sys.stdout.flush()

def note(text):
    with open(log, 'a') as f:
        f.write(f'{time.time():.4f} {name} {text}\n')

print('some library chatter that is not protocol', flush=True)
if 'crash' in name:
    os._exit(7)
out = Path(output); out.mkdir(parents=True, exist_ok=True)
for stage in ('slam', 'color', 'export'):
    send(event='need', stage=stage)
    if sys.stdin.readline().strip() != 'go':
        send(event='cancelled'); sys.exit(3)
    note(f'start {stage} threads={settings["threads"]}')
    send(event='progress', stage=stage, fraction=None, message=f'{stage} working')
    if 'slow' in name:
        with open(out / f'{name}.pid', 'w') as f:
            f.write(str(os.getpid()))
        time.sleep(60)
    if 'fail' in name and stage == 'color':
        note(f'end {stage}')
        send(event='failed', message='GPU colorizer failed', details='Traceback: fake'); sys.exit(2)
    time.sleep(0.15)
    note(f'end {stage}')
files = []
for ext in ('e57', 'rcs'):
    path = out / f'{name}.{ext}'; path.write_bytes(b'x' * 100)
    files.append({'format': ext, 'path': str(path), 'bytes': 100, 'points': 1, 'seconds': 0.1})
send(event='progress', stage='export', fraction=1.0, message='Done')
send(event='done', report={'capture': name, 'outputs': files})
'''


def make_capture(parent, name, complete=True):
    folder = Path(parent) / name
    (folder / 'calibration').mkdir(parents=True)
    (folder / 'LIDAR_0.bag').write_bytes(b'')
    if complete:
        (folder / 'IMAGE_0.bag').write_bytes(b'')
        (folder / 'calibration' / 'calib.json').write_text('{}')
    return folder


class GateLog:
    """The fake children's gate log (gates.log.<capture>, one file per child), read as one text in time order.

    Appends from several processes to one file are not atomic on Windows (the C runtime seeks to the
    end, then writes), so with one shared file lines were lost there.
    """

    def __init__(self, path):
        self.path = path

    def read_text(self):
        files = sorted(self.path.parent.glob(self.path.name + '.*'))
        lines = [line for path in files for line in path.read_text().splitlines()]
        return ''.join(line + '\n' for line in sorted(lines, key=lambda line: float(line.split()[0])))


@pytest.fixture
def fake_child(tmp_path, monkeypatch):
    script = tmp_path / 'fake_child.py'
    script.write_text(FAKE_CHILD)
    gate_log = GateLog(tmp_path / 'gates.log')
    monkeypatch.setenv('FAKE_GATE_LOG', str(gate_log.path))
    monkeypatch.setattr(batch, 'child_command',
                        lambda capture, output, settings_path: [sys.executable, str(script), str(settings_path),
                                                                str(capture), str(output)])
    return gate_log


def settings(**changes):
    value = json.loads(json.dumps(settings_module.DEFAULTS))
    value.update(changes)
    return value


def max_overlap(gate_log, stage):
    """Most captures inside `stage` at the same moment, from the fake child's log."""
    events = []
    for line in gate_log.read_text().splitlines():
        stamp, _name, kind, what, *_ = line.split()
        if what == stage:
            events.append((float(stamp), 1 if kind == 'start' else -1))
    current = peak = 0
    for _, delta in sorted(events, key=lambda e: (e[0], e[1])):
        current += delta
        peak = max(peak, current)
    return peak


# --- discovery ---------------------------------------------------------------------------------
def test_find_captures_one_capture(tmp_path):
    capture = make_capture(tmp_path, 'a')
    assert batch.find_captures(capture) == [capture]


def test_find_captures_parent_folder(tmp_path):
    b = make_capture(tmp_path, 'B_scan')
    a = make_capture(tmp_path, 'a_scan')
    broken = make_capture(tmp_path, 'c_broken', complete=False)
    (tmp_path / 'notes').mkdir()
    (tmp_path / 'a_scan.work').mkdir()            # output of an earlier run is not a capture
    make_capture(tmp_path / 'deeper', 'inner')    # two levels down is not searched
    assert batch.find_captures(tmp_path) == [a, b, broken]


def test_find_captures_nothing(tmp_path):
    (tmp_path / 'empty').mkdir()
    with pytest.raises(pipeline.PipelineError, match='holds none'):
        batch.find_captures(tmp_path)
    with pytest.raises(pipeline.PipelineError, match='Not a folder'):
        batch.find_captures(tmp_path / 'missing')


def test_expand_mixes_parents_and_captures_without_duplicates(tmp_path):
    a = make_capture(tmp_path / 'p', 'a')
    b = make_capture(tmp_path / 'p', 'b')
    c = make_capture(tmp_path, 'c')
    captures, problems = batch.expand([tmp_path / 'p', c, a, tmp_path / 'nothing-here'])
    assert captures == [a, b, c]
    assert len(problems) == 1 and 'Not a folder' in problems[0][1]


# --- the automatic rule ------------------------------------------------------------------------
@pytest.mark.parametrize('cores, memory, jobs', [
    (8, 16, 2),      # the measured Mac: two at once
    (16, 32, 2),     # automatic never goes past what was measured
    (32, 128, 2),
    (8, 12, 1),      # 12 GB: two captures at their peak do not fit beside the system
    (8, 8, 1),
    (6, 32, 1),      # 6 cores: two SLAM runs would want them all
    (4, 32, 1),
    (2, 4, 1),
])
def test_automatic_rule(cores, memory, jobs):
    plan = batch.plan_for(5, 0, cores=cores, memory_gb=memory)
    assert plan.reason.startswith('automatic')
    assert (plan.jobs, plan.slam_slots, plan.color_slots, plan.export_slots) == (jobs, jobs, 1, jobs)
    if jobs > 1:
        assert plan.slam_threads == cores // jobs     # the cores are shared, not oversubscribed
    else:
        assert plan.slam_threads == 0                 # all cores for the one SLAM run


def test_automatic_rule_unknown_machine_is_one_at_a_time():
    assert batch.plan_for(3, 0, cores=16, memory_gb=0).jobs == 1
    plan = batch.plan_for(3, 0, cores=0, memory_gb=64)
    assert plan.jobs == 1 and 'could not read' in plan.reason


def test_automatic_rule_on_this_machine():
    plan = batch.plan_for(2, 0)
    assert plan.jobs in (1, 2) and plan.color_slots == 1


def test_settings_one_at_a_time_and_fixed_count():
    assert batch.plan_for(4, 1, cores=32, memory_gb=128).jobs == 1
    plan = batch.plan_for(4, 3, cores=32, memory_gb=128)
    assert (plan.jobs, plan.slam_slots, plan.color_slots) == (3, 3, 1)
    assert plan.slam_threads == 32 // 3
    assert batch.plan_for(2, 3, cores=32, memory_gb=128).jobs == 2      # not more than there are captures
    reduced = batch.plan_for(4, 4, cores=8, memory_gb=16)               # does not fit: fewer at once
    assert reduced.jobs == 2 and 'reduced to 2' in reduced.reason
    assert batch.plan_for(4, 3, cores=8, memory_gb=8).jobs == 1
    assert batch.plan_for(1, 4, cores=32, memory_gb=128).jobs == 1


def test_user_threads_are_shared():
    plan = batch.plan_for(4, 2, cores=16, memory_gb=64, threads=6)
    assert plan.slam_threads == 3


def test_memory_is_read():
    memory = batch.total_memory_gb()
    assert memory is None or 1 < memory < 4096


# --- running -----------------------------------------------------------------------------------
def test_batch_runs_everything_and_isolates_failures(tmp_path, fake_child):
    parent = tmp_path / 'captures'
    good1, fail, crash, broken, good2 = (make_capture(parent, n) for n in ('a_good', 'b_fail', 'c_crash', 'd_broken',
                                                                            'e_good'))
    (broken / 'IMAGE_0.bag').unlink()
    events = []
    plan = batch.Plan(jobs=3, slam_slots=2, color_slots=1, export_slots=3, slam_threads=4)
    report = batch.run_batch([good1, fail, crash, broken, good2], tmp_path / 'out', settings(), plan=plan,
                             progress=lambda *e: events.append(e))
    states = {item['capture']: item['status'] for item in report['captures']}
    assert states == {'a_good': 'ok', 'b_fail': 'failed', 'c_crash': 'failed', 'd_broken': 'failed', 'e_good': 'ok'}
    by_name = {item.name: item for item in report['items']}
    assert by_name['b_fail'].error == 'GPU colorizer failed' and 'fake' in by_name['b_fail'].details
    assert 'stopped unexpectedly' in by_name['c_crash'].error and 'chatter' in by_name['c_crash'].details
    assert 'missing IMAGE_*.bag' in by_name['d_broken'].error
    assert [Path(o['path']).name for o in by_name['e_good'].outputs] == ['e_good.e57', 'e_good.rcs']
    assert report['counts'] == {'ok': 2, 'failed': 3, 'cancelled': 0}
    written = json.loads(Path(report['report_path']).read_text())
    assert written['counts'] == report['counts'] and written['captures'][1]['error'] == 'GPU colorizer failed'
    assert not (tmp_path / 'out' / '.batch').exists()
    # the gates held: never two colour steps at once, at most two SLAM runs, threads shared
    assert max_overlap(fake_child, 'color') == 1
    assert max_overlap(fake_child, 'slam') <= 2
    assert 'threads=4' in fake_child.read_text()
    assert any(e[1] == 'running' and e[2] == 'color' for e in events)


def test_batch_overlaps_slam_with_colour(tmp_path, fake_child):
    captures = [make_capture(tmp_path / 'c', f'cap{i}') for i in range(3)]
    plan = batch.Plan(jobs=2, slam_slots=1, color_slots=1, export_slots=2, slam_threads=4)
    report = batch.run_batch(captures, tmp_path / 'out', settings(), plan=plan)
    assert report['counts']['ok'] == 3
    assert max_overlap(fake_child, 'slam') == 1 and max_overlap(fake_child, 'color') == 1
    # some capture was in SLAM while another was colouring
    log = [line.split() for line in fake_child.read_text().splitlines()]
    active, overlapped = {}, False
    for _, name, kind, stage, *_ in log:
        active[name] = stage if kind == 'start' else None
        overlapped |= {'slam', 'color'} <= set(active.values())
    assert overlapped


def test_one_at_a_time_never_overlaps(tmp_path, fake_child):
    captures = [make_capture(tmp_path / 'c', f'cap{i}') for i in range(3)]
    report = batch.run_batch(captures, tmp_path / 'out', settings(batch_jobs=1))
    assert report['plan']['jobs'] == 1 and report['counts']['ok'] == 3
    names_in_order = [line.split()[1] for line in fake_child.read_text().splitlines()]
    assert names_in_order == sorted(names_in_order)


def test_long_captures_wait_until_there_is_memory(tmp_path, fake_child, monkeypatch):
    assert batch.peak_memory_gb(tmp_path) == batch.CAPTURE_BASE_GB
    captures = [make_capture(tmp_path / 'c', name) for name in ('1_long', '2_long', '3_short', '4_short', '5_short')]
    (captures[0] / 'LIDAR_1.bag').write_bytes(bytes(5_000_000))
    assert abs(batch.peak_memory_gb(captures[0]) - batch.CAPTURE_BASE_GB - 0.005 * batch.CAPTURE_GB_PER_GB) < 1e-9
    monkeypatch.setattr(batch, 'peak_memory_gb', lambda folder: 7.4 if 'long' in Path(folder).name else 4.2)
    report = batch.run_batch(captures, tmp_path / 'out', settings(), plan=batch.plan_for(5, 2, cores=8, memory_gb=16))
    assert report['plan']['jobs'] == 2 and report['counts']['ok'] == 5
    active, together = set(), set()
    for _, name, kind, stage, *_ in (line.split() for line in fake_child.read_text().splitlines()):
        if (kind, stage) == ('end', 'export'):
            active.discard(name)
        else:
            active.add(name)
        together.add(frozenset(active))
    assert not any(len(names) > 1 and any('long' in name for name in names) for names in together)
    assert any(len(names) == 2 for names in together)                   # the short ones do run side by side


def test_same_name_twice_is_refused(tmp_path, fake_child):
    first = make_capture(tmp_path / 'x', 'scan')
    second = make_capture(tmp_path / 'y', 'scan')
    report = batch.run_batch([first, second], tmp_path / 'out', settings())
    assert [item['status'] for item in report['captures']] == ['ok', 'failed']
    assert 'also called scan' in report['captures'][1]['error']


def _alive(pid):
    if os.name == 'nt':
        # os.kill(pid, 0) is CTRL_C_EVENT on Windows, not a probe: ask the process for its exit code
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259   # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def test_cancel_stops_every_child(tmp_path, fake_child):
    captures = [make_capture(tmp_path / 'c', f'slow{i}') for i in range(3)]
    plan = batch.Plan(jobs=2, slam_slots=2, color_slots=1, export_slots=2, slam_threads=4)
    cancel = threading.Event()
    result = {}
    worker = threading.Thread(target=lambda: result.update(
        report=batch.run_batch(captures, tmp_path / 'out', settings(), cancel=cancel, plan=plan)))
    worker.start()
    try:
        pid_files = [tmp_path / 'out' / f'slow{i}.pid' for i in range(2)]
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not all(p.exists() and p.read_text() for p in pid_files):
            time.sleep(0.05)
        pids = [int(p.read_text()) for p in pid_files]
        assert all(_alive(pid) for pid in pids)
        started = time.monotonic()
        cancel.set()
        worker.join(timeout=30)
        assert not worker.is_alive() and time.monotonic() - started < 15
    finally:
        # a failed assertion must not leave the batch running: after teardown it would start real children
        cancel.set()
        worker.join(timeout=30)
    time.sleep(0.2)
    assert not any(_alive(pid) for pid in pids)
    report = result['report']
    assert report['cancelled'] and report['counts'] == {'ok': 0, 'failed': 0, 'cancelled': 3}


# --- command line ------------------------------------------------------------------------------
def test_command_line_batch(tmp_path, fake_child, monkeypatch, capsys):
    monkeypatch.setenv('RAWLIDARPROCESSOR_SETTINGS', str(tmp_path / 'settings.json'))
    parent = tmp_path / 'captures'
    make_capture(parent, 'one')
    make_capture(parent, 'two_fail')
    code = cli.main([str(parent), str(tmp_path / 'out'), '--jobs', '2'])
    out = capsys.readouterr().out
    assert code == 1   # one capture failed
    assert '2 captures, 2 at once (setting)' in out
    assert 'one' in out and 'OK' in out and 'FAILED' in out and 'GPU colorizer failed' in out
    assert not (tmp_path / 'settings.json').exists()   # the command line never saves settings


def test_command_line_single_capture_runs_in_process(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('RAWLIDARPROCESSOR_SETTINGS', str(tmp_path / 'settings.json'))
    capture = make_capture(tmp_path, 'only')
    seen = {}

    def fake_run(capture_dir, output_dir, settings, progress=None, cancel=None, gate=None):
        seen['capture'] = capture_dir
        progress('slam', None, 'Reading the LiDAR bag')
        for percent in range(0, 101, 5):
            progress('export', percent / 100, 'Smoothing' if percent < 50 else 'only.e57: Writing')
        return {'capture': 'only', 'outputs': []}
    monkeypatch.setattr(pipeline, 'run', fake_run)
    assert cli.main([str(capture), str(tmp_path / 'out')]) == 0
    assert seen['capture'] == str(capture)
    printed = capsys.readouterr().out.splitlines()
    assert printed[:3] == ['[Building the map (SLAM)] Reading the LiDAR bag', '[Writing point clouds] Smoothing',
                           '[Writing point clouds] only.e57: Writing']                       # each step, once
    assert not printed[3].startswith('[')


def test_command_line_bad_jobs(tmp_path, monkeypatch):
    monkeypatch.setenv('RAWLIDARPROCESSOR_SETTINGS', str(tmp_path / 'settings.json'))
    with pytest.raises(SystemExit):
        cli.main([str(tmp_path), str(tmp_path / 'out'), '--jobs', 'many'])


CHILD_WITH_GRANDCHILD = r'''
import subprocess, sys
from pathlib import Path
from rawlidarprocessor import batch, pipeline

def slow_run(capture_dir, output_dir, settings, progress=None, cancel=None, gate=None):
    gate('slam')
    helper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
    Path(output_dir, 'helper.pid').write_text(str(helper.pid))
    helper.wait()

pipeline.run = slow_run
sys.exit(batch.child_main(sys.argv[1:]))
'''


@pytest.mark.skipif(os.name == 'nt', reason='process groups are POSIX; Windows uses taskkill /T')
def test_child_stops_with_its_helpers_when_the_parent_goes(tmp_path):
    """A child whose parent vanished (stdin closed) kills itself and what it started."""
    import subprocess
    script = tmp_path / 'child.py'
    script.write_text(CHILD_WITH_GRANDCHILD)
    settings_path = tmp_path / 'settings.json'
    settings_path.write_text(json.dumps(settings_module.DEFAULTS))
    out = tmp_path / 'out'
    out.mkdir()
    root = Path(__file__).resolve().parents[1]
    child = subprocess.Popen([sys.executable, str(script), str(settings_path), str(make_capture(tmp_path, 'c')),
                              str(out)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                             start_new_session=True, cwd=root, env=dict(os.environ, PYTHONPATH=str(root)))
    assert child.stdout.readline().startswith(batch.PROTOCOL)   # asks for the SLAM gate
    child.stdin.write('go\n')
    child.stdin.flush()
    pid_file = out / 'helper.pid'
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and not (pid_file.exists() and pid_file.read_text()):
        time.sleep(0.05)
    helper = int(pid_file.read_text())
    assert _alive(helper)
    child.stdin.close()                    # the parent is gone
    child.wait(timeout=10)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and _alive(helper):
        time.sleep(0.05)
    assert not _alive(helper)


def test_split_bags_are_read_in_recording_order(tmp_path):
    from rawlidarprocessor import pipeline
    (tmp_path / 'calibration').mkdir()
    (tmp_path / 'calibration' / 'calib.json').write_text('{}')
    for name in ('LIDAR_20200101000000_0', *(f'IMAGE_20200101000000_{n}' for n in (0, 1, 2, 10))):
        (tmp_path / f'{name}.bag').write_bytes(b'')
    capture = pipeline.find_capture(tmp_path)
    assert [p.stem.rsplit('_', 1)[1] for p in capture.image_bags] == ['0', '1', '2', '10']


def test_a_run_that_cannot_fit_stops_early(tmp_path, monkeypatch):
    capture = make_capture(tmp_path, 'scan')
    (capture / 'LIDAR_0.bag').write_bytes(bytes(33_000))    # 1,000 points or more
    (capture / 'IMAGE_0.bag').write_bytes(bytes(5_000))
    out, settings = tmp_path / 'out', copy.deepcopy(settings_module.DEFAULTS)
    # camera frames + points x (map, coloured cloud, e57 with normals, rcs)
    needed = 5_000 + 1_000 * (32 + 15 + 39 + 12)
    free, points = {}, {}
    monkeypatch.setattr(pipeline, 'tool', lambda name: Path(name))
    monkeypatch.setattr(pipeline.shutil, 'disk_usage', lambda path: type('Usage', (), {'free': free['bytes']}))

    def slam(capture, work, *_):
        (work / 'slam' / 'pcd').mkdir(parents=True, exist_ok=True)
        (work / 'slam' / 'pcd' / 'all_raw_points.pcd').write_bytes(bytes(32 * points['map']))
        free['bytes'] -= 32 * points['map']
        return work / 'slam', 1.0
    monkeypatch.setattr(pipeline, '_slam', slam)

    def outcome(room, in_map=1_000, **changes):
        """How far a run gets with this much room."""
        shutil.rmtree(out / 'scan.work', ignore_errors=True)
        free['bytes'], points['map'], stages = room, in_map, []
        monkeypatch.setattr(eagle_cameras, 'colorize', lambda *_, **__: 1 / 0)     # far enough
        try:
            pipeline.run(capture, out, dict(settings, **changes), progress=lambda stage, *_: stages.append(stage))
        except pipeline.PipelineError as error:
            assert str(error).startswith('Not enough free disk space in the output folder: scan needs at least')
        except ZeroDivisionError:
            return 'colours'
        return 'map' if stages else 'nothing'

    assert outcome(needed - 1) == 'nothing' and outcome(needed) == 'colours'
    # the recording only tells the least; the map tells how many points there are
    assert outcome(needed, in_map=1_001) == 'map' and outcome(needed + 98, in_map=1_001) == 'colours'
    (out / 'scan.e57').write_bytes(b'x')                    # an earlier result is overwritten: its room counts
    assert outcome(needed - 1) == 'colours'
    (out / 'scan.e57').unlink()
    # cleaning up keeps one more copy of the cloud
    assert outcome(needed + 14_999, noise_filter='light') == 'nothing' and outcome(needed + 15_000, noise_filter='light') == 'colours'
    # thinned files can be tiny: only what is certain counts
    assert outcome(5_000 + 47_000, thin_spacing_cm=2.0) == 'colours' and outcome(5_000 + 46_999, thin_spacing_cm=2.0) == 'nothing'


@pytest.mark.parametrize('ending', ['error', 'cancel'])
def test_a_half_written_file_is_not_left_behind(tmp_path, monkeypatch, ending):
    settings = copy.deepcopy(settings_module.DEFAULTS)
    settings['formats'] = dict(settings['formats'], las=True)
    for ext in ('e57', 'rcs', 'las'):
        (tmp_path / f'scan.{ext}').write_bytes(b'earlier run')
        os.utime(tmp_path / f'scan.{ext}', (1_000_000_000, 1_000_000_000))
    monkeypatch.setattr(pipeline, 'tool', lambda name: Path(name))

    def fails_in_the_second_file(command, log_path, cancel, on_line):
        (tmp_path / 'scan.e57').write_bytes(b'complete')
        on_line('RESULT ' + json.dumps({'output_format': 'e57'}))
        (tmp_path / 'scan.rcs').write_bytes(b'only half')
        if ending == 'cancel':
            raise pipeline.Cancelled()
        on_line('ERROR: No space left on device')
        return 1
    monkeypatch.setattr(pipeline, '_run', fails_in_the_second_file)
    with pytest.raises(pipeline.Cancelled if ending == 'cancel' else pipeline.PipelineError) as error:
        pipeline.export(tmp_path / 'cloud.ply', tmp_path, 'scan', settings)
    if ending == 'error':
        assert str(error.value) == 'No space left on device'
    assert (tmp_path / 'scan.e57').read_bytes() == b'complete'
    assert not (tmp_path / 'scan.rcs').exists()
    assert (tmp_path / 'scan.las').read_bytes() == b'earlier run'
