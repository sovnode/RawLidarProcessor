"""Reading a Raven's SD card (raven_card.py), on small made-up ext4 cards, and using its scans in the pipeline and window."""
import json
import os
import struct
import threading

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import numpy as np  # noqa: E402
import pytest  # noqa: E402

from raven_app.eagle_cameras import CAMERAS, EAGLE_MAX_ROTATIONS, RAVEN_ROTATIONS, load_calibration, scanner_cameras  # noqa: E402
from rawlidarprocessor import batch, pipeline, raven_card, settings as settings_module  # noqa: E402

BLOCK, INODE = 4096, 256
MADE, CHANGED = 1577880000, 1577880100
CALIB = json.dumps({'device': {'model': 'JMK7'}, 'camera_info': {'front': {'image_width': 3000, 'image_height': 4000}},
                    'out_put': {'front': {}}}).encode()


class Ext4Image:
    """The smallest ext4 file system that holds a tree of folders (dicts) and files (bytes)."""

    def __init__(self, path, tree, needs_recovery=False, wide=True, deep=()):
        self.data, self.next_block, self.next_inode, self.deep = bytearray(2048 * BLOCK), 40, 11, set(deep)
        self.wide = wide
        self.folder(2, tree, 2)
        block = bytearray(1024)
        for at, kind, value in ((0x0, '<I', 512), (0x4, '<I', len(self.data) // BLOCK), (0x14, '<I', 0), (0x18, '<I', 2),
                                (0x28, '<I', 512), (0x30, '<I', CHANGED), (0x38, '<H', 0xEF53), (0x3A, '<H', 1), (0x58, '<H', INODE),
                                (0x60, '<I', 0x2 | 0x40 | (0x80 if wide else 0) | (0x4 if needs_recovery else 0)),
                                (0xFE, '<H', 64 if wide else 0)):
            struct.pack_into(kind, block, at, value)
        self.data[1024:2048] = block
        struct.pack_into('<I', self.data, BLOCK + 0x8, 2)      # the inode table starts in block 2
        path.write_bytes(self.data)

    def blocks(self, content):
        first, count = self.next_block, max(1, -(-len(content) // BLOCK))
        self.next_block += count + 1                           # a gap, so that nothing is in one piece by accident
        self.data[first * BLOCK:first * BLOCK + len(content)] = content
        return first, count

    def inode(self, number, mode, content, name=''):
        half = BLOCK * (max(1, -(-len(content) // BLOCK)) // 2)
        extents, at = [], 0
        for part in (content[:half], content[half:]) if half else (content,):   # two pieces, when there is enough
            first, count = self.blocks(part)
            extents.append(struct.pack('<IHHI', at, count, 0, first))
            at += count
        if name in self.deep:                                  # the list of pieces in a block of its own
            leaf, _ = self.blocks(struct.pack('<HHHHI', 0xF30A, len(extents), 340, 0, 0) + b''.join(extents))
            tree = struct.pack('<HHHHI', 0xF30A, 1, 4, 1, 0) + struct.pack('<IIHH', 0, leaf, 0, 0)
        else:
            tree = struct.pack('<HHHHI', 0xF30A, len(extents), 4, 0, 0) + b''.join(extents)
        node = bytearray(INODE)
        for offset, kind, value in ((0, '<H', mode), (0x4, '<I', len(content)), (0x10, '<I', CHANGED), (0x20, '<I', 0x80000),
                                    (0x80, '<H', 32), (0x90, '<I', MADE)):
            struct.pack_into(kind, node, offset, value)
        node[0x28:0x28 + len(tree)] = tree
        start = 2 * BLOCK + (number - 1) * INODE
        self.data[start:start + INODE] = node

    def folder(self, number, tree, parent):
        entries = [(b'.', number, 2), (b'..', parent, 2)]
        for name, content in tree.items():
            child, self.next_inode = self.next_inode, self.next_inode + 1
            if isinstance(content, dict):
                self.folder(child, content, number)
            else:
                self.inode(child, 0x81A4, content, name)
            entries.append((name.encode(), child, 2 if isinstance(content, dict) else 1))
        content = bytearray()
        for i, (name, child, kind) in enumerate(entries):
            length = -(-(8 + len(name)) // 4) * 4 if i + 1 < len(entries) else BLOCK - len(content)
            content += struct.pack('<IHBB', child, length, len(name), kind) + name.ljust(length - 8, b'\0')
        self.inode(number, 0x41ED, bytes(content))


def bag(size, closed=True):
    start = b'#ROSBAG V2.0\n' + struct.pack('<I', 69) + b'....index_pos=' + struct.pack('<Q', size - 10 if closed else 0)
    return start + bytes(np.random.default_rng(size).integers(0, 256, size - len(start), dtype=np.uint8))


def scan_tree(closed=True, **extra):
    return {'LIDAR_1.bag': bag(30_000), 'IMAGE_1.bag': bag(50_001, closed), 'calibration': {'calib.json': CALIB},
            'camera': {'camera_front': {}}, 'controlpoint.txt': b'', **extra}


@pytest.fixture
def reader(tmp_path, monkeypatch):
    """put(tree, ...) puts a card with these folders in drive Q:; put(None) takes it out."""
    held = {}

    def put(tree, **options):
        held.clear()
        if tree is not None:
            image = tmp_path / 'card.img'
            Ext4Image(image, tree, **options)
            held['image'] = str(image)

    def card_in(root):
        return raven_card.Card(root, held['image']) if root == 'Q:\\' and held else None
    monkeypatch.setattr(raven_card, '_card_in', card_in)
    monkeypatch.setattr(raven_card, 'cards', lambda: [card for card in [card_in('Q:\\')] if card])
    return put


windows_paths = pytest.mark.skipif(os.name != 'nt', reason='a card has a drive letter on Windows only')


@windows_paths
@pytest.mark.parametrize('options', [{}, {'wide': False}, {'deep': ['IMAGE_1.bag']}])
def test_a_scan_is_listed_and_copied(reader, tmp_path, options):
    tree = scan_tree()
    reader({'lost+found': {}, 'data': {'20200101120000': tree, 'notes': {'a.txt': b'x'}}}, **options)
    card, = raven_card.cards()
    scan, = card.scans()
    assert card.shut_down and scan.path == 'Q:\\data\\20200101120000' and scan.problem() is None
    assert (scan.recorded, scan.seconds) == (MADE, CHANGED - MADE)
    seen = []
    target = scan.copy(tmp_path / 'plant', lambda done, total: seen.append((done, total)), check=True)
    for name in ('LIDAR_1.bag', 'IMAGE_1.bag', 'controlpoint.txt'):
        with open(os.path.join(target, name), 'rb') as copy:
            assert copy.read() == tree[name]
        assert os.path.getmtime(os.path.join(target, name)) == CHANGED
    assert os.path.isdir(os.path.join(target, 'camera', 'camera_front'))
    assert seen[-1] == (2 * scan.size, 2 * scan.size) and scan.copied_to(tmp_path / 'plant')
    # what another program wrote in the copy stays; a damaged recording is copied again
    (tmp_path / 'plant' / scan.name / 'controlpoint.txt').write_text('mine')
    (tmp_path / 'plant' / scan.name / 'LIDAR_1.bag').write_bytes(b'cut off')
    assert not scan.copied_to(tmp_path / 'plant')
    scan.copy(tmp_path / 'plant')
    assert (tmp_path / 'plant' / scan.name / 'controlpoint.txt').read_text() == 'mine'
    assert (tmp_path / 'plant' / scan.name / 'LIDAR_1.bag').read_bytes() == tree['LIDAR_1.bag']


@windows_paths
def test_a_stopped_or_failed_copy_leaves_no_half_file(reader, tmp_path, monkeypatch):
    reader({'data': {'one': scan_tree()}})
    scan, = raven_card.scans_under('Q:\\')
    with pytest.raises(raven_card.Stopped):
        scan.copy(tmp_path / 'a', cancelled=lambda: True)
    monkeypatch.setattr(raven_card._Volume, 'read', lambda *_: (_ for _ in ()).throw(raven_card.CardError('gone')))
    with pytest.raises(raven_card.CardError):
        scan.copy(tmp_path / 'b')
    assert not [path for path in tmp_path.rglob('*') if path.is_file() and path.name != 'card.img']


@windows_paths
def test_the_card_is_never_written_to(reader, tmp_path):
    reader({'data': {'one': scan_tree()}})
    before = (tmp_path / 'card.img').read_bytes()
    raven_card.find_scan('q:\\data\\one').copy(tmp_path / 'out', check=True)
    assert (tmp_path / 'card.img').read_bytes() == before


@windows_paths
def test_what_is_wrong_with_a_scan_is_said(reader):
    reader({'data': {'open': scan_tree(closed=False), 'part': {'LIDAR_1.bag': bag(9000)}}}, needs_recovery=True)
    assert not raven_card.cards()[0].shut_down
    with pytest.raises(pipeline.PipelineError, match='open is not finished: IMAGE_1.bag .*put the card back in the Raven'):
        pipeline.find_capture('Q:\\data\\open')
    with pytest.raises(pipeline.PipelineError, match='missing IMAGE_\\*.bag, calibration/calib.json'):
        pipeline.find_capture('Q:\\data\\part')
    with pytest.raises(pipeline.PipelineError, match='other is not on the card'):
        pipeline.find_capture('Q:\\data\\other')
    reader(None)
    with pytest.raises(pipeline.PipelineError, match='part was on a Raven card in Q: that is not in the reader now'):
        pipeline.find_capture('Q:\\data\\part')


def test_a_file_that_is_not_a_card(tmp_path):
    (tmp_path / 'x').write_bytes(bytes(8192))
    with pytest.raises(raven_card.CardError, match='Not a Raven card'):
        raven_card.Card('Q:\\', str(tmp_path / 'x'))
    assert not raven_card.is_card(tmp_path)


def test_names_from_the_card_are_safe():
    names = [raven_card.safe_name(name) for name in ('plant 10:30', 'a/b\\c', 'dot. ', 'nul', '..', 'ok 1')]
    assert names == ['plant 10_30', 'a_b_c', 'dot', '_nul', '_', 'ok 1']


@windows_paths
def test_a_run_from_the_card_copies_once(reader, tmp_path, monkeypatch):
    reader({'data': {'20200101120000': scan_tree()}})
    out, used, settings = tmp_path / 'out', [], dict(settings_module.DEFAULTS)
    monkeypatch.setattr(pipeline, 'tool', lambda name: name)

    def slam(capture, work, *_):
        used.append(capture)
        raise pipeline.PipelineError('far enough')
    monkeypatch.setattr(pipeline, '_slam', slam)
    copies, copy = [], raven_card.Scan.copy
    monkeypatch.setattr(raven_card.Scan, 'copy', lambda self, *a, **k: copies.append(self.name) or copy(self, *a, **k))

    def run(messages=None):
        with pytest.raises(pipeline.PipelineError, match='far enough'):
            pipeline.run('Q:\\data\\20200101120000', out, settings,
                         progress=lambda stage, fraction, message: messages is not None and messages.append(message))
    messages = []
    run(messages)
    assert messages[0].startswith('Copying the scan from the card') and 'this card can be taken out' in messages[-1]
    copied = out / '20200101120000.work' / 'scan' / '20200101120000'
    assert used[0].folder == copied and used[0].scanner == 'Raven' and used[0].lidar_bags[0].stat().st_size == 30_000
    run()                     # the copy is still there
    reader(None)
    run()                     # and serves without the card too
    assert len(used) == 3 and copies == ['20200101120000']


@windows_paths
def test_the_card_as_a_batch(reader):
    reader({'data': {'b': scan_tree(), 'a': scan_tree()}})
    assert [str(path) for path in batch.find_captures('Q:\\')] == ['Q:\\data\\a', 'Q:\\data\\b']
    assert batch.check('Q:\\data\\a') is None
    assert batch.peak_memory_gb('Q:\\data\\a') > batch.CAPTURE_BASE_GB
    reader({'data': {}})
    with pytest.raises(pipeline.PipelineError, match='No scan'):
        batch.find_captures('Q:\\')


# --- which scanner -------------------------------------------------------------------------------
def test_the_scanner_is_told_by_its_cameras(tmp_path):
    def calib(cameras, size):
        path = tmp_path / 'calib.json'
        path.write_text(json.dumps({'camera_info': {c: dict(zip(('image_width', 'image_height'), size)) for c in cameras},
                                    'out_put': {c: {} for c in cameras}}))
        return path
    assert scanner_cameras(calib(CAMERAS, (4000, 3000))) == (CAMERAS, EAGLE_MAX_ROTATIONS)
    assert scanner_cameras(calib(['front'], (3000, 4000))) == (('front',), RAVEN_ROTATIONS)
    with pytest.raises(ValueError, match='not supported yet'):
        scanner_cameras(calib(['front', 'left'], (4000, 3000)))
    assert pipeline.Capture(tmp_path, [], [], calib(CAMERAS, (4000, 3000))).scanner == 'Eagle'
    assert pipeline.Capture(tmp_path, [], [], calib(['front'], (3000, 4000))).scanner == 'Raven'


def test_a_photo_stored_a_quarter_turned(tmp_path):
    """A point lands on the same spot of the photo, whether that is upright or as the Raven stores it."""
    turn = np.array([[0.2, -0.95, 0.1], [0.1, -0.08, -0.99], [0.97, 0.21, 0.08]])
    u, _, v = np.linalg.svd(turn)
    matrix = np.eye(4)
    matrix[:3, :3], matrix[:3, 3] = u @ v, (0.02, 0.05, -0.03)
    path = tmp_path / 'calib.json'
    path.write_text(json.dumps({'camera_info': {'front': {'K': [1100, 0, 1490, 0, 1105, 2010, 0, 0, 1], 'coeff': [0, 0, 0, 0],
                                                          'image_width': 3000, 'image_height': 4000}},
                                'out_put': {'front': {'transform_matrix': matrix.tolist()}}}))

    def pixel(rotations, size, point):
        params, R, t = load_calibration(path, ('front',), rotations, size)['front']
        x, y, z = R @ point + t
        angle = np.arctan2(np.hypot(x, y), z) / np.hypot(x, y)
        return np.array([params[0] * angle * x + params[2], params[1] * angle * y + params[3]])
    for point in ([2.0, 0.3, 0.4], [1.0, -0.8, -0.5], [3.0, 1.5, 1.0]):
        column, row = pixel(None, (3000, 4000), np.array(point))
        # a quarter turn clockwise: the upright picture's row r, column c is stored in row c, column 3999 - r
        assert pixel(RAVEN_ROTATIONS, (4000, 3000), np.array(point)) == pytest.approx([3999 - row, column])


# --- the window ----------------------------------------------------------------------------------
@pytest.fixture
def window(tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QApplication

    from rawlidarprocessor import gui
    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv('RAWLIDARPROCESSOR_SETTINGS', str(tmp_path / 'settings.json'))
    w = gui.MainWindow()

    def look():
        w.look_for_cards()
        for thread in threading.enumerate():
            if thread is not threading.current_thread() and thread.daemon and 'look' in thread.name:
                thread.join(10)
        app.processEvents()
        assert not w.looking
    w.look = look
    yield w
    w.worker = None
    w.close()
    w.deleteLater()
    app.processEvents()


@windows_paths
def test_the_window_offers_the_card(reader, window, tmp_path, monkeypatch):
    from rawlidarprocessor import gui
    w, asked = window, []
    monkeypatch.setattr(gui.QFileDialog, 'getExistingDirectory', lambda *a: asked.append(a[2]) or str(tmp_path / 'plant'))
    w.look()
    assert w.card_row.isHidden()
    reader({'data': {'20200101120000': scan_tree()}})
    w.look()
    assert not w.card_row.isHidden() and w.card_label.text().startswith('Raven card in Q: 1 scan')
    w.card_button.click()
    assert w.capture.on_card and 'Raven capture 20200101120000 on the card' in w.capture_status.text()
    assert len(asked) == 1 and w.output_edit.text() == str(tmp_path / 'plant') and w.start_button.isEnabled()
    saved = settings_module.load()
    assert saved['last_output_dir'] == str(tmp_path / 'plant') and not saved['last_capture_dir']
    reader(None)
    w.look()
    assert w.card_row.isHidden() and not w.start_button.isEnabled() and 'not in the reader now' in w.capture_status.text()
    reader({'data': {'20200101120000': scan_tree()}})
    w.look()
    assert w.start_button.isEnabled()


@windows_paths
def test_several_scans_on_the_card(reader, window, tmp_path, monkeypatch):
    from rawlidarprocessor import gui
    w = window
    w.set_output(str(tmp_path / 'chosen'), chosen=True)
    reader({'data': {name: scan_tree() for name in ('a', 'b', 'c')}}, needs_recovery=True)
    w.look()
    assert 'still on when its card was taken out' in w.card_label.text()
    scans = w.cards[0][1]
    dialog = gui.CardDialog(scans, w)
    assert dialog.chosen() == scans[:1]           # only the newest is ticked
    w.use_from_card(scans[:2])
    assert [entry['folder'] for entry in w.queue] == [scan.path for scan in reversed(scans[:2])]
    assert w.output_edit.text() == str(tmp_path / 'chosen') and w.start_button.isEnabled()
    assert settings_module.load()['last_capture_dirs'] == []
    reader(None)
    w.look()
    assert {entry['state'] for entry in w.queue} == {'problem'} and not w.start_button.isEnabled()
