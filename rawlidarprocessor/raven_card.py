"""Read the scans on a 3DMakerPro Raven's SD card on Windows, without changing anything on the card.

The Raven formats its card as ext4, the Linux file system. Windows cannot read that: it calls the card
unreadable and offers to format it, which would erase the scans. This module reads ext4 itself. It opens the
card for reading only and needs no administrator rights (Windows gives everybody read access to a removable card).

    cards()                 [Card] in the card readers now; card.scans() -> [Scan], newest first
    is_card(path)           True when path (F:\\ or F:\\data\\NAME) is on such a card
    find_scan(path)         the Scan at F:\\data\\NAME; CardError when it is not there
    scan.copy(folder, ...)  copy one scan to folder\\NAME

A scan is addressed by the path it would have if Windows could open the card, such as F:\\data\\20260101120000.
The card is opened for each step and closed again, so it can be taken out whenever nothing is being copied.

Standard library only. This file is used by two programs, RawLidarProcessor and Raven Card Copy: keep the copies the same.
"""
import hashlib
import os
import re
import string
import struct
import sys
from dataclasses import dataclass

CHUNK = 4 << 20
SECTOR = 4096                     # reads from a volume must start and end on whole sectors
DEEPEST = 3                       # folders below the root where a scan is looked for; the Raven uses /data/NAME
#: ext4 features this reader handles or may ignore: file types, journal to replay, extents, 64 bit, flexible groups,
#: large extended attributes, checksum seed, large directories, data inside the inode
KNOWN_FEATURES = 0x2 | 0x4 | 0x40 | 0x80 | 0x200 | 0x400 | 0x2000 | 0x4000 | 0x8000
NOT_SHUT_DOWN = ('The Raven was still on when its card was taken out, so the newest scan may be missing or not finished here. '
                 'To fix it: put the card back in the Raven, turn it on, turn it off, then try again.')


class CardError(Exception):
    """A problem the user can act on; the message is shown as is."""


class Stopped(Exception):
    """The copy was cancelled."""


# --- the volume and its file system --------------------------------------------------------------
class _Volume:
    def __init__(self, source):
        try:
            self.handle = os.open(source, os.O_RDONLY | getattr(os, 'O_BINARY', 0))
        except OSError as error:
            raise CardError(f'Cannot read the card: {error.strerror or error}') from error

    def close(self):
        if self.handle is not None:
            os.close(self.handle)
            self.handle = None

    def read(self, offset, count):
        first = offset - offset % SECTOR
        wanted = (offset + count - first + SECTOR - 1) // SECTOR * SECTOR
        data = bytearray()
        try:
            os.lseek(self.handle, first, os.SEEK_SET)
            while len(data) < wanted:
                piece = os.read(self.handle, wanted - len(data))
                if not piece:
                    break
                data += piece
        except OSError as error:
            raise CardError('The card stopped answering. Was it taken out?') from error
        if len(data) < offset - first + count:
            raise CardError('The card stopped answering. Was it taken out?')
        return bytes(data[offset - first:offset - first + count])


@dataclass
class _Node:
    number: int
    mode: int
    size: int
    changed: int                  # Unix time
    created: int                  # Unix time, 0 when not recorded
    flags: int
    block: bytes

    @property
    def is_folder(self):
        return self.mode & 0xF000 == 0x4000

    @property
    def is_file(self):
        return self.mode & 0xF000 == 0x8000


class _Ext4:
    def __init__(self, source):
        self.volume = _Volume(source)
        try:
            self._read_superblock()
        except BaseException:
            self.volume.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.volume.close()

    def _read_superblock(self):
        block = self.volume.read(1024, 1024)
        if struct.unpack_from('<H', block, 0x38)[0] != 0xEF53:
            raise CardError('Not a Raven card (no ext4 file system)')

        def number(at, kind='<I'):
            return struct.unpack_from(kind, block, at)[0]
        features = number(0x60)
        if features & ~KNOWN_FEATURES or not features & 0x40:
            raise CardError(f'This card uses ext4 features this program does not know ({features:#x})')
        wide = bool(features & 0x80)
        self.block_size = 1024 << number(0x18)
        self.size = (number(0x4) | (number(0x150) << 32 if wide else 0)) * self.block_size
        self.first_block, self.inodes_per_group = number(0x14), number(0x28)
        self.inode_size = number(0x58, '<H')
        self.descriptor_size = number(0xFE, '<H') if wide else 32
        self.shut_down = not features & 0x4 and bool(number(0x3A, '<H') & 1)
        self.stamp = block[0x68:0x78] + block[0x30:0x34]  # which card, and when it was last written to

    def node(self, number):
        group, index = divmod(number - 1, self.inodes_per_group)
        at = (self.first_block + 1) * self.block_size + group * self.descriptor_size
        descriptor = self.volume.read(at, self.descriptor_size)
        table = struct.unpack_from('<I', descriptor, 0x8)[0]
        if self.descriptor_size >= 64:
            table |= struct.unpack_from('<I', descriptor, 0x28)[0] << 32
        raw = self.volume.read(table * self.block_size + index * self.inode_size, self.inode_size)
        size = struct.unpack_from('<I', raw, 0x4)[0] | struct.unpack_from('<I', raw, 0x6C)[0] << 32
        extra = struct.unpack_from('<H', raw, 0x80)[0] if self.inode_size > 128 else 0
        created = struct.unpack_from('<I', raw, 0x90)[0] if extra >= 0x14 else 0
        return _Node(number, struct.unpack_from('<H', raw, 0)[0], size, struct.unpack_from('<I', raw, 0x10)[0],
                     created, struct.unpack_from('<I', raw, 0x20)[0], raw[0x28:0x64])

    def _extents(self, block, depth_left=6):
        """(first block in the file, first block on the card, blocks, written) of every piece of a file."""
        magic, entries, _, depth = struct.unpack_from('<HHHH', block, 0)
        if magic != 0xF30A or depth_left == 0:
            raise CardError('The file system on the card is damaged')
        for at in range(12, 12 + 12 * entries, 12):
            if depth == 0:
                logical, count, high, low = struct.unpack_from('<IHHI', block, at)
                written = count <= 32768
                yield logical, high << 32 | low, count if written else count - 32768, written
            else:
                _, low, high = struct.unpack_from('<IIH', block, at)
                yield from self._extents(self.volume.read((high << 32 | low) * self.block_size, self.block_size), depth_left - 1)

    def pieces(self, node):
        """The content of a file, in order; parts never written read as zeros."""
        if node.flags & 0x10000000:
            if node.size > len(node.block):
                raise CardError('The card holds a kind of file this program does not know')
            yield node.block[:node.size]
            return
        if not node.flags & 0x80000:
            raise CardError('The card holds a kind of file this program does not know')
        done = 0
        for logical, physical, count, written in sorted(self._extents(node.block)):
            while done < min(logical * self.block_size, node.size):
                gap = min(min(logical * self.block_size, node.size) - done, CHUNK)
                yield bytes(gap)
                done += gap
            offset, left = physical * self.block_size, min(count * self.block_size, node.size - done)
            while left > 0:
                part = min(left, CHUNK)
                yield self.volume.read(offset, part) if written else bytes(part)
                offset, left, done = offset + part, left - part, done + part
        while done < node.size:
            gap = min(node.size - done, CHUNK)
            yield bytes(gap)
            done += gap

    def listing(self, node):
        """[(name, _Node)] of a folder, sorted by name."""
        data, found = b''.join(self.pieces(node)), []
        for start in range(0, len(data), self.block_size):
            at = start
            while at + 8 <= start + self.block_size:
                number, length, name_length, kind = struct.unpack_from('<IHBB', data, at)
                if length < 8:
                    break
                name = data[at + 8:at + 8 + name_length]
                if number and kind != 0xDE and name not in (b'.', b'..'):
                    found.append((name.decode('utf-8', 'replace'), number))
                at += length
        return [(name, self.node(number)) for name, number in sorted(found)]


# --- scans ---------------------------------------------------------------------------------------
def safe_name(name):
    """A name from the card as Windows and OneDrive accept it (the Raven lets people rename their scans)."""
    name = re.sub(r'["*:<>?/\\|\x00-\x1f]', '_', name).strip().rstrip('.') or '_'
    return '_' + name if re.fullmatch(r'(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?', name) else name


@dataclass
class File:
    path: str                     # inside the scan, with the system's separators
    size: int
    changed: int
    node: _Node

    @property
    def name(self):
        return os.path.basename(self.path)


class Scan:
    """One scan folder on a card."""

    def __init__(self, source, root, folders, name, node, entries, shut_down):
        self.source, self.name, self.shut_down = source, safe_name(name), shut_down
        self.path = os.path.join(root, *map(safe_name, folders), self.name)
        self.files, self.folders = entries
        self.size = sum(file.size for file in self.files)
        recordings = self.bags('LIDAR')
        self.recorded = min((file.node.created or file.changed for file in recordings), default=node.changed)
        #: length of the walk, or None when the card does not tell
        self.seconds = max((file.changed for file in recordings), default=0) - self.recorded \
            if recordings and all(file.node.created for file in recordings) else None

    def bags(self, kind):
        """The recordings LIDAR_*.bag or IMAGE_*.bag."""
        return [file for file in self.files if os.sep not in file.path and file.name.startswith(kind + '_')
                and file.name.endswith('.bag')]

    def problem(self):
        """Why this scan cannot be used, or None. Looks into the recordings."""
        kinds = {'LIDAR_*.bag': self.bags('LIDAR'), 'IMAGE_*.bag': self.bags('IMAGE'),
                 'calibration/calib.json': [f for f in self.files if f.path == os.path.join('calibration', 'calib.json')]}
        missing = [what for what, found in kinds.items() if not found]
        if missing:
            return f'{self.name} is not a complete scan: missing {", ".join(missing)}'
        with _Ext4(self.source) as card:
            for file in self.bags('LIDAR') + self.bags('IMAGE'):
                if not _finished(next(iter(card.pieces(file.node)), b'')[:4096], file.size):
                    return (f'{self.name} is not finished: {file.name} was still being recorded. '
                            + ('' if self.shut_down else NOT_SHUT_DOWN)).strip()
        return None

    def copy(self, folder, progress=None, cancelled=None, check=False):
        """Copy the scan to folder\\NAME and return that path. Files already there are kept, except damaged recordings.

        progress(bytes done, bytes in all) is called often; cancelled() returning True stops with Stopped.
        check: read everything a second time from the card and compare it with the copy.
        A file has its final name only once it is complete.
        """
        target = os.path.join(folder, self.name)
        wanted = [file for file in self.files if not _there(os.path.join(target, file.path), file)]
        total, done = max(1, sum(file.size for file in wanted) * (2 if check else 1)), 0

        def step(count):
            nonlocal done
            done += count
            if progress:
                progress(done, total)
            if cancelled and cancelled():
                raise Stopped()
        for path in ['', *self.folders]:
            os.makedirs(os.path.join(target, path), exist_ok=True)
        with _Ext4(self.source) as card:
            for file in wanted:
                final = os.path.join(target, file.path)
                part = final + '.part'
                try:
                    with open(part, 'wb') as out:
                        for piece in card.pieces(file.node):
                            out.write(piece)
                            step(len(piece))
                    if check:
                        self._compare(card, file, part, step)
                    os.utime(part, (file.changed, file.changed))
                    os.replace(part, final)
                except BaseException:
                    if os.path.exists(part):
                        os.remove(part)
                    raise
        return target

    @staticmethod
    def _compare(card, file, path, step):
        on_card, on_disk = hashlib.sha256(), hashlib.sha256()
        with open(path, 'rb') as copy:
            for piece in card.pieces(file.node):
                on_card.update(piece)
                on_disk.update(copy.read(len(piece)))
                step(len(piece))
            on_disk.update(copy.read())
        if on_card.digest() != on_disk.digest():
            raise CardError(f'The copy of {file.name} differs from the card. Try again, or try another card reader.')

    def copied_to(self, folder):
        """True when folder\\NAME holds the whole scan."""
        return all(_there(os.path.join(folder, self.name, file.path), file) for file in self.files)


def _there(path, file):
    """True when the copy of a file exists. Other programs may change the small files of a copy, never its recordings."""
    try:
        return os.path.getsize(path) == file.size or not path.endswith('.bag')
    except OSError:
        return False


def _finished(start, size):
    """True for the start of a ROS bag that was closed: only then does its header say where the index is."""
    if not start.startswith(b'#ROSBAG V2.0\n'):
        return False
    at = start.find(b'index_pos=')
    return at > 0 and 0 < struct.unpack_from('<Q', start, at + 10)[0] < size


class Card:
    """A Raven card in a card reader. root is its drive, such as F:\\."""

    def __init__(self, root, source=None):
        self.root = root
        self.source = source or r'\\.\%s' % root.rstrip('\\')
        with _Ext4(self.source) as card:
            self.size, self.shut_down, self.stamp = card.size, card.shut_down, card.stamp

    def scans(self):
        """Every scan on the card, the newest first."""
        with _Ext4(self.source) as card:
            found = list(self._search(card, card.node(2), []))
        return sorted(found, key=lambda scan: (scan.recorded, scan.name), reverse=True)

    def _search(self, card, node, folders):
        for name, child in card.listing(node):
            if not child.is_folder or name == 'lost+found':
                continue
            inside = card.listing(child)
            if any(re.fullmatch(r'(LIDAR|IMAGE)_.*\.bag(\.active)?', entry) for entry, _ in inside):
                yield Scan(self.source, self.root, folders, name, child, self._contents(card, inside), self.shut_down)
            elif len(folders) + 1 < DEEPEST:
                yield from self._search(card, child, [*folders, name])

    def _contents(self, card, listing, inside=''):
        files, folders = [], []
        for name, node in listing:
            path = os.path.join(inside, safe_name(name))
            if node.is_folder:
                more = self._contents(card, card.listing(node), path)
                files, folders = files + more[0], [*folders, path, *more[1]]
            elif node.is_file:
                files.append(File(path, node.size, node.changed, node))
        return files, folders


# --- finding cards -------------------------------------------------------------------------------
def _card_in(root):
    """The Raven card in drive root (such as F:\\), or None."""
    if sys.platform != 'win32':
        return None
    import ctypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    before = kernel.SetErrorMode(1)  # no "there is no disk in the drive" box for an empty reader
    try:
        if kernel.GetDriveTypeW(root) not in (2, 3):  # removable; some built-in readers say fixed
            return None
        if kernel.GetVolumeInformationW(root, None, 0, None, None, None, None, 0) or ctypes.get_last_error() != 1005:
            return None  # Windows can read it, or the reader is empty; 1005 is "no recognized file system"
        return Card(root)
    except CardError:
        return None
    finally:
        kernel.SetErrorMode(before)


def cards():
    """The Raven cards in the card readers now."""
    if sys.platform != 'win32':
        return []
    import ctypes
    present = ctypes.WinDLL('kernel32').GetLogicalDrives()
    found = (_card_in(letter + ':\\') for at, letter in enumerate(string.ascii_uppercase) if present >> at & 1)
    return [card for card in found if card]


def _drive(path):
    drive = os.path.splitdrive(os.fspath(path))[0]
    return drive.upper() + '\\' if re.fullmatch('[A-Za-z]:', drive) else None


def is_card(path):
    """True when path is on a Raven card that is in a reader now."""
    root = _drive(path)
    return bool(root and _card_in(root))


def scans_under(path):
    """The scans at path or below it on a card, newest first; CardError when the card is not there."""
    root = _drive(path)
    card = _card_in(root) if root else None
    if card is None:
        raise CardError(f'No Raven card in {root or path}')
    wanted = os.path.normcase(os.path.normpath(path)).rstrip('\\')
    return [scan for scan in card.scans() if (os.path.normcase(scan.path) + '\\').startswith(wanted + '\\')]


def find_scan(path):
    """The scan at exactly this path."""
    for scan in scans_under(path):
        if os.path.normcase(scan.path) == os.path.normcase(os.path.normpath(path)):
            return scan
    raise CardError(f'{os.path.basename(os.path.normpath(path))} is not on the card')
