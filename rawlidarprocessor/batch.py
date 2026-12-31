"""Several captures in one go.

    find_captures(folder) -> [Path]           one capture folder, or the capture folders one level down
    plan_for(count, setting, ...) -> Plan     how many captures run at once, decided from cores and RAM
    run_batch(captures, output_dir, settings, progress=None, cancel=None) -> batch report dict

Every capture runs in its own child process (`python -m rawlidarprocessor --batch-child ...`),
so one capture that crashes cannot take the others with it and Cancel can stop every child at
once, even in the middle of colouring.  Each child asks the parent before it starts a stage
(SLAM, colour, export); the parent lets at most Plan.slam_slots SLAM runs and Plan.color_slots
colour steps run at the same time, so captures overlap where the machine has room (one capture
colouring on the GPU while another builds its map on the CPU) without fighting over the GPU.

Output layout is exactly what pipeline.run writes for one capture: everything lands in the
chosen output folder, named after the capture.  A batch of more than one capture also writes
batch-<date>-<time>.report.json there.
"""
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path

from . import pipeline, raven_card, settings as settings_module

#: Measured on an 8-core (6 performance + 2 efficiency), 16 GB Apple Silicon Mac with a 3-minute
#: and a 4.5-minute Eagle Max scan, default settings, fresh output (no reused map):
#:
#:   stage      alone            both at once
#:   SLAM       15 s /  39 s     24 s /  60 s   (alone: 4.6 cores and 0.9 GB for the 3-minute scan)
#:   colour     37 s /  57 s     44 s /  61 s   (GPU, Metal; one at a time)
#:   export     38 s / 102 s     48 s / 101 s
#:
#:   whole run: 93 s and 201 s, so 294 s back to back; both at once 232 s (21 % less).  The most
#:   memory in use at any time was 4.2 and 5.8 GB alone, and 5.3 GB for both at once.
#:
#: So the automatic rule runs two captures at once when there are at least 4 cores and about
#: 5 GB of RAM per capture beyond a reserve for the system and other programs, lets both build
#: their maps together, and keeps colouring to one capture at a time on the one GPU.  More than
#: two at once was not measured, so the automatic rule stops at two; "Up to N at once" allows more.
CAPTURE_PEAK_GB = 5.0      # one capture at its most memory-hungry stage, when its size is not known
CAPTURE_BASE_GB = 3.0      # to keep for a capture of known size: this much, and this much per GB of its laser
CAPTURE_GB_PER_GB = 2.0    # recording (1.9 GB in a 9.5-minute scan, which took up to 7.4 GB)
SYSTEM_RESERVE_GB = 6.0    # the system and the programs people keep open beside this one
CORES_PER_CAPTURE = 4      # one SLAM run keeps 4 to 5 cores busy when it has them all
AUTO_MAX_JOBS = 2          # what was measured; more is a choice in the settings
MIN_SLAM_THREADS = 2

PROTOCOL = '@@RLP '        # child -> parent lines start with this; anything else is log text


# --- discovery ---------------------------------------------------------------------------------
def looks_like_capture(folder):
    """True when folder holds scanner files, complete or not (so a broken capture is reported, not skipped)."""
    folder = Path(folder)
    try:
        return (any(folder.glob('LIDAR_*.bag')) or any(folder.glob('IMAGE_*.bag'))
                or (folder / 'calibration' / 'calib.json').is_file())
    except OSError:
        return False


def find_captures(folder):
    """[folder] when it is a capture; otherwise its subfolders that look like captures, sorted.

    Only one level down is searched.  On a Raven's card, given as its drive (F:\\) or a place on it,
    every scan there is found.  Raises PipelineError when nothing is found.
    """
    folder = Path(folder)
    if raven_card.is_card(folder):
        try:
            found = sorted(Path(scan.path) for scan in raven_card.scans_under(folder))
        except raven_card.CardError as error:
            raise pipeline.PipelineError(str(error)) from error
        if not found:
            raise pipeline.PipelineError(f'No scan at {folder} on the Raven card')
        return found
    if not pipeline.is_folder(folder):
        raise pipeline.PipelineError(f'Not a folder: {folder}')
    if looks_like_capture(folder):
        return [folder]
    try:
        found = sorted((sub for sub in folder.iterdir() if sub.is_dir() and not sub.name.startswith('.')
                        and not sub.name.endswith('.work') and looks_like_capture(sub)),
                       key=lambda path: path.name.lower())
    except OSError as error:
        raise pipeline.PipelineError(f'Cannot read {folder}: {error}') from error
    if not found:
        raise pipeline.PipelineError(f'{folder.name} is not an Eagle or Raven capture folder and holds none '
                                     '(looked one level down for LIDAR_*.bag, IMAGE_*.bag and calibration/calib.json)')
    return found


def expand(paths):
    """Captures from a mix of capture folders and parent folders, without duplicates, in order.

    Returns (captures, problems): problems are (path, message) for paths that hold no capture.
    """
    captures, problems, seen = [], [], set()
    for path in paths:
        try:
            found = find_captures(path)
        except pipeline.PipelineError as error:
            problems.append((Path(path), str(error)))
            continue
        for capture in found:
            key = os.path.normcase(os.path.abspath(capture))
            if key not in seen:
                seen.add(key)
                captures.append(Path(capture))
    return captures, problems


def check(folder):
    """The reason folder cannot be processed, or None."""
    try:
        pipeline.find_capture(folder)
    except pipeline.PipelineError as error:
        return str(error)
    return None


# --- the machine and the plan ------------------------------------------------------------------
def total_memory_gb():
    """Installed RAM in GB, or None when it cannot be read."""
    try:
        if sys.platform == 'darwin':
            out = subprocess.run(['/usr/sbin/sysctl', '-n', 'hw.memsize'], capture_output=True, text=True,
                                 timeout=5).stdout.strip()
            return int(out) / 2**30
        if os.name == 'nt':
            import ctypes

            class MemoryStatus(ctypes.Structure):
                _fields_ = [('dwLength', ctypes.c_ulong), ('dwMemoryLoad', ctypes.c_ulong),
                            ('ullTotalPhys', ctypes.c_ulonglong), ('ullAvailPhys', ctypes.c_ulonglong),
                            ('ullTotalPageFile', ctypes.c_ulonglong), ('ullAvailPageFile', ctypes.c_ulonglong),
                            ('ullTotalVirtual', ctypes.c_ulonglong), ('ullAvailVirtual', ctypes.c_ulonglong),
                            ('ullAvailExtendedVirtual', ctypes.c_ulonglong)]
            status = MemoryStatus()
            status.dwLength = ctypes.sizeof(MemoryStatus)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return None
            return status.ullTotalPhys / 2**30
        return os.sysconf('SC_PAGE_SIZE') * os.sysconf('SC_PHYS_PAGES') / 2**30
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return None


@dataclass
class Plan:
    jobs: int                 # captures alive at once
    slam_slots: int           # SLAM runs at once
    color_slots: int          # colour steps at once (one GPU)
    export_slots: int         # exports at once
    slam_threads: int         # --threads for each SLAM run (0 = all cores)
    reason: str = ''
    cores: int = 0
    memory_gb: float = None

    def as_dict(self):
        return {k: getattr(self, k) for k in ('jobs', 'slam_slots', 'color_slots', 'export_slots', 'slam_threads',
                                              'reason', 'cores', 'memory_gb')}


def plan_for(count, setting=0, cores=None, memory_gb=None, threads=0):
    """How count captures run.  setting: 0 = automatic, 1 = one at a time, N = up to N at once.

    cores / memory_gb default to this machine (tests pass them).  threads is the user's SLAM
    thread setting (0 = all cores); the cores are shared between SLAM runs that overlap.
    """
    cores = cores if cores is not None else (os.cpu_count() or 0)
    if memory_gb is None:
        memory_gb = total_memory_gb()
    memory = round(memory_gb, 1) if memory_gb else None
    count = max(1, int(count))
    fits = int((memory_gb - SYSTEM_RESERVE_GB) // CAPTURE_PEAK_GB) if memory_gb else 0

    def one_at_a_time(reason):
        return Plan(1, 1, 1, 1, threads, reason, cores, memory)

    if count == 1:
        return one_at_a_time('one capture')
    if setting == 1:
        return one_at_a_time('one at a time (setting)')
    if setting == 0:
        if not memory_gb or not cores:
            return one_at_a_time('automatic: could not read the number of cores or the RAM size, so one at a time')
        jobs = min(AUTO_MAX_JOBS, fits, cores // CORES_PER_CAPTURE)
        if jobs < 2:
            why = (f'{memory_gb:.0f} GB RAM' if fits < 2 else f'{cores} cores')
            return one_at_a_time(f'automatic: one at a time ({why} is not enough to run two at once)')
        reason = f'automatic: {jobs} at once ({cores} cores, {memory_gb:.0f} GB RAM)'
    else:
        jobs = int(setting)
        reason = f'{jobs} at once (setting)'
        if memory_gb and fits < jobs:
            jobs = max(1, fits)
            reason += f', reduced to {jobs} to fit in {memory_gb:.0f} GB RAM'
            if jobs == 1:
                return one_at_a_time(reason)
    jobs = min(jobs, count)
    total_threads = threads or cores or 1
    slam_threads = max(MIN_SLAM_THREADS, total_threads // jobs) if jobs > 1 else threads
    return Plan(jobs, jobs, 1, jobs, slam_threads, reason, cores, memory)


def peak_memory_gb(folder):
    """The memory to keep for a capture beside others, from the size of its laser recording."""
    try:
        recorded = pipeline.bag_bytes(raven_card.find_scan(folder).bags('LIDAR') if raven_card.is_card(folder)
                                      else Path(folder).glob('LIDAR_*.bag'))
    except (OSError, raven_card.CardError):
        recorded = 0
    return CAPTURE_BASE_GB + CAPTURE_GB_PER_GB * recorded / 1e9


# --- the child process -------------------------------------------------------------------------
def child_command(capture, output_dir, settings_path):
    """The command that processes one capture in a child process (tests replace this)."""
    if getattr(sys, 'frozen', False):
        return [sys.executable, '--batch-child', str(settings_path), str(capture), str(output_dir)]
    return [sys.executable, '-u', '-m', 'rawlidarprocessor', '--batch-child', str(settings_path), str(capture),
            str(output_dir)]


def child_main(argv):
    """Entry point of a child: run one capture, talk to the parent over stdout / stdin."""
    settings_path, capture, output_dir = argv
    out = sys.stdout
    answers = queue.Queue()

    def send(**message):
        out.write(PROTOCOL + json.dumps(message) + '\n')
        out.flush()

    def watch_parent():
        # The parent holds our stdin open for as long as it runs; end of file means it is gone
        # (killed, crashed or quit) and nobody will collect this capture: stop at once, with
        # everything this child started.
        for line in sys.stdin:
            answers.put(line.strip())
        answers.put(None)
        _stop_own_tree()

    threading.Thread(target=watch_parent, daemon=True).start()

    def gate(stage):
        send(event='need', stage=stage)
        if answers.get() != 'go':
            raise pipeline.Cancelled()

    try:
        settings = json.loads(Path(settings_path).read_text(encoding='utf-8'))
        report = pipeline.run(capture, output_dir, settings,
                              progress=lambda stage, fraction, message: send(event='progress', stage=stage,
                                                                             fraction=fraction, message=message),
                              gate=gate)
    except pipeline.Cancelled:
        send(event='cancelled')
        return 3
    except pipeline.PipelineError as error:
        send(event='failed', message=str(error), details='')
        return 1
    except BaseException as error:  # noqa: BLE001 - reported to the parent, which shows it
        send(event='failed', message=f'{type(error).__name__}: {error}', details=traceback.format_exc())
        return 2
    send(event='done', report=report)
    return 0


def _stop_own_tree():
    """Kill this child process and everything it started (used when the parent disappears)."""
    try:
        if os.name == 'nt':
            subprocess.run(['taskkill', '/T', '/F', '/PID', str(os.getpid())], capture_output=True,
                           creationflags=subprocess.CREATE_NO_WINDOW, timeout=30)
        elif os.getpgid(0) == os.getpid():   # only when run_batch started us as a group leader
            os.killpg(os.getpid(), signal.SIGKILL)
    finally:
        os._exit(4)


def _kill_tree(process):
    """Stop a child and everything it started (SLAM, the colourer, rcs_export)."""
    if process.poll() is not None:
        return
    try:
        if os.name == 'nt':
            subprocess.run(['taskkill', '/T', '/F', '/PID', str(process.pid)], capture_output=True,
                           creationflags=subprocess.CREATE_NO_WINDOW, timeout=30)
        else:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        process.kill()
        process.wait(timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass


# --- the batch ---------------------------------------------------------------------------------
STATES = ('queued', 'waiting', 'running', 'ok', 'failed', 'cancelled')
GATE_CLASS = {'slam': 'slam', 'color': 'color', 'export': 'export'}


@dataclass
class Item:
    index: int
    folder: Path
    name: str
    state: str = 'queued'
    stage: str = ''
    error: str = ''
    details: str = ''
    outputs: list = field(default_factory=list)
    seconds: float = None
    started: float = None
    log_tail: list = field(default_factory=list)

    def as_dict(self):
        return {'capture': self.name, 'folder': str(self.folder), 'status': self.state,
                'outputs': self.outputs, 'seconds': self.seconds, 'error': self.error or None}


class _Child:
    def __init__(self, item, process, settings_path):
        self.item, self.process, self.settings_path = item, process, settings_path
        self.holding = None          # gate class this child holds
        self.waiting_for = None      # gate class it asked for
        self.asked_at = 0.0
        self.final = None            # the last protocol event: done / failed / cancelled


def run_batch(captures, output_dir, settings=None, progress=None, cancel=None, plan=None):
    """Process every capture; returns the batch report (also written to the output folder when
    there is more than one capture).

    captures: folders (str / Path).  progress(index, state, stage, fraction, message) is called
    from this thread for every change; state is one of STATES.  cancel: threading.Event.
    One capture failing never stops the others.
    """
    settings = settings or settings_module.load()
    output_dir = Path(output_dir)
    items = [Item(i, Path(folder), Path(folder).name) for i, folder in enumerate(captures)]
    plan = plan or plan_for(len(items), settings.get('batch_jobs', 0), threads=settings.get('threads', 0))
    started_at = time.time()
    clock = time.perf_counter()

    def tell(item, fraction=None, message=''):
        if progress:
            progress(item.index, item.state, item.stage, fraction, message)

    def finish(item, state, error='', details=''):
        item.state, item.error, item.details = state, error, details
        if item.started is not None:
            item.seconds = round(time.perf_counter() - item.started, 1)
        tell(item, None, error or {'ok': 'Done', 'cancelled': 'Cancelled'}.get(state, ''))

    # Checks that need no child: missing files, two captures with the same name.
    names = {}
    for item in items:
        problem = check(item.folder)
        if problem is None and item.name in names:
            problem = (f'Another capture in this batch is also called {item.name}; its files would '
                       'overwrite each other. Process it separately or into another output folder.')
        if problem:
            finish(item, 'failed', problem)
        else:
            names[item.name] = item
            tell(item, None, 'Queued')

    child_settings = dict(settings)
    if plan.slam_slots > 1:
        child_settings['threads'] = plan.slam_threads
    output_dir.mkdir(parents=True, exist_ok=True)
    events = queue.Queue()
    pending = [item for item in items if item.state == 'queued']
    running = {}
    peak = {item.index: peak_memory_gb(item.folder) for item in pending}
    room = plan.memory_gb - SYSTEM_RESERVE_GB if plan.memory_gb else float('inf')
    capacity = {'slam': plan.slam_slots, 'color': plan.color_slots, 'export': plan.export_slots}
    cancelled = False
    temp_dir = output_dir / '.batch'

    def reader(child):
        for line in child.process.stdout:
            line = line.rstrip('\r\n')
            if line.startswith(PROTOCOL):
                try:
                    events.put((child, json.loads(line[len(PROTOCOL):])))
                except ValueError:
                    pass
            elif line.strip():
                child.item.log_tail = (child.item.log_tail + [line])[-40:]
        events.put((child, {'event': 'exit'}))

    def start(item):
        temp_dir.mkdir(exist_ok=True)
        settings_path = temp_dir / f'{item.index}-{os.getpid()}.json'
        settings_path.write_text(json.dumps(child_settings), encoding='utf-8')
        kwargs = {}
        if os.name == 'nt':
            kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs['start_new_session'] = True
        environment = dict(os.environ, PYTHONUNBUFFERED='1', PYTHONIOENCODING='utf-8')
        process = subprocess.Popen(child_command(item.folder, output_dir, settings_path), stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding='utf-8',
                                   errors='replace', env=environment, **kwargs)
        child = _Child(item, process, settings_path)
        running[item.index] = child
        item.state, item.started = 'waiting', time.perf_counter()
        tell(item, None, 'Starting')
        threading.Thread(target=reader, args=(child,), daemon=True).start()

    def next_capture():
        """The first one that fits in the memory beside those that run; with none running, any does."""
        used = sum(peak[index] for index in running)
        return next((item for item in pending if not running or used + peak[item.index] <= room), None)

    def in_use(kind):
        return sum(1 for child in running.values() if child.holding == kind)

    def grant():
        waiting = sorted((child for child in running.values() if child.waiting_for), key=lambda c: c.asked_at)
        for child in waiting:
            kind = child.waiting_for
            if in_use(kind) < capacity[kind]:
                child.holding, child.waiting_for = kind, None
                child.item.state = 'running'
                try:
                    child.process.stdin.write('go\n')
                    child.process.stdin.flush()
                except OSError:
                    pass

    try:
        while pending or running:
            if cancel is not None and cancel.is_set():
                cancelled = True
                break
            while len(running) < plan.jobs and (item := next_capture()):
                pending.remove(item)
                start(item)
            try:
                child, event = events.get(timeout=0.2)
            except queue.Empty:
                continue
            item, kind = child.item, event.get('event')
            if kind == 'progress':
                item.stage = event.get('stage') or item.stage
                tell(item, event.get('fraction'), event.get('message') or '')
            elif kind == 'need':
                stage = event.get('stage')
                child.holding = None                      # a new stage frees the previous slot
                child.waiting_for = GATE_CLASS.get(stage, 'export')
                child.asked_at = time.perf_counter()
                item.stage = stage
                item.state = 'waiting'
                tell(item, None, f'Waiting for a free {"GPU" if stage == "color" else "slot"}'
                     if in_use(child.waiting_for) >= capacity[child.waiting_for] else 'Starting')
                grant()
            elif kind in ('done', 'failed', 'cancelled'):
                child.final = event
            elif kind == 'exit':
                child.process.wait()
                running.pop(item.index, None)
                _remove(child.settings_path)
                final = child.final or {}
                if final.get('event') == 'done':
                    report = final.get('report') or {}
                    item.outputs = report.get('outputs', [])
                    finish(item, 'ok')
                elif final.get('event') == 'failed':
                    finish(item, 'failed', final.get('message') or 'Failed', final.get('details') or '')
                elif final.get('event') == 'cancelled' and cancel is not None and cancel.is_set():
                    finish(item, 'cancelled')
                else:
                    tail = '\n'.join(item.log_tail[-15:])
                    finish(item, 'failed', f'The capture stopped unexpectedly (exit code {child.process.returncode})',
                           tail)
                grant()
    finally:
        for child in list(running.values()):
            _kill_tree(child.process)
            _remove(child.settings_path)
            if child.item.state not in ('ok', 'failed'):
                finish(child.item, 'cancelled')
        running.clear()
        try:
            temp_dir.rmdir()
        except OSError:
            pass
    for item in pending:
        if cancelled:
            finish(item, 'cancelled')

    report = {
        'started': time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(started_at)),
        'seconds': round(time.perf_counter() - clock, 1),
        'plan': plan.as_dict(),
        'cancelled': cancelled,
        'counts': {state: sum(1 for item in items if item.state == state) for state in ('ok', 'failed', 'cancelled')},
        'captures': [item.as_dict() for item in items],
    }
    if len(items) > 1:
        name = time.strftime('batch-%Y%m%d-%H%M%S.report.json', time.localtime(started_at))
        try:
            (output_dir / name).write_text(json.dumps(report, indent=2), encoding='utf-8')
            report['report_path'] = str(output_dir / name)
        except OSError:
            pass
    report['items'] = items  # for the caller (not written): the details of failures
    return report


def _remove(path):
    try:
        Path(path).unlink()
    except OSError:
        pass
