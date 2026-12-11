#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Read-only PS4 package (.pkg) reader: header, entry table, param.sfo and the PFS file tree.

Pure Python 3 (struct, zlib): it runs wherever the port's Python runs, the ARM64 rootfs of
nixport included, and needs no third-party module, no key and no decryption code. Written
from the publicly documented layouts (PS4 developer wiki: "PKG files", "PFS"); every offset and
size is 64-bit and checked against the file before it is used.

What it reads:
  * the package header (magic 7F 43 4E 54, big-endian), content id, DRM and content type;
  * the entry table and the plaintext entries of sce_sys (param.sfo, icon0.png, pic1.png,
    trophy/trophyNN.trp, ...); encrypted entries (license data, keys) are listed, never read;
  * the PFS image: unsigned or signed, 32- or 64-bit block pointers, direct, single, double and
    triple indirect blocks; a pfs_image.dat in PFSC form (the inner image) is read through its
    block table (stored or zlib-compressed blocks), never unpacked whole.

What it refuses, with a reason (PkgError.stage = 'read'):
  * a PS3 package (magic 7F 50 4B 47) and anything that is not a PS4 package;
  * a PFS image whose mode says encrypted: reading it needs keys this project does not ship.

Command line (diagnostics): ps4_pkg.py info FILE.pkg | ps4_pkg.py list FILE.pkg
"""
import bisect
import json
import os
from pathlib import PurePosixPath
import struct
import sys
import zlib

PS4_MAGIC = 0x7F434E54   # "\x7fCNT"
PS3_MAGIC = 0x7F504B47   # "\x7fPKG"
PFS_MAGIC = 20130315
PFSC_MAGIC = b'PFSC'

# Content types (pkg header 0x74).
CONTENT_TYPES = {0x1A: 'GD', 0x1B: 'AC', 0x1C: 'AL', 0x1E: 'DP'}
# Content flags (pkg header 0x78) that mark a patch package.
FLAG_FIRST_PATCH = 0x00100000
FLAG_SUBSEQUENT_PATCH = 0x40000000
FLAG_DELTA_PATCH = 0x41000000
FLAG_CUMULATIVE_PATCH = 0x60000000

ENTRY_ENCRYPTED = 0x80000000
ENTRY_PARAM_SFO = 0x1000

# PFS header mode bits.
PFS_SIGNED = 0x1
PFS_64BIT = 0x2
PFS_ENCRYPTED = 0x4

# Directory entry types.
DIRENT_FILE, DIRENT_DIR, DIRENT_DOT, DIRENT_DOTDOT = 2, 3, 4, 5
INODE_COMPRESSED = 0x1

READ_CHUNK = 4 * 1024 * 1024


def _entry_names():
    """Entry id -> sce_sys file name for the plaintext system files a package carries."""
    names = {
        0x0400: 'license.dat', 0x0401: 'license.info', 0x0402: 'nptitle.dat', 0x0403: 'npbind.dat',
        0x0404: 'selfinfo.dat', 0x0406: 'imageinfo.dat', 0x0407: 'target-deltainfo.dat',
        0x0408: 'origin-deltainfo.dat', 0x0409: 'psreserved.dat',
        0x1000: 'param.sfo', 0x1001: 'playgo-chunk.dat', 0x1002: 'playgo-chunk.sha',
        0x1003: 'playgo-manifest.xml', 0x1004: 'pronunciation.xml', 0x1005: 'pronunciation.sig',
        0x1006: 'pic1.png', 0x1007: 'pubtoolinfo.dat', 0x1008: 'app/playgo-chunk.dat',
        0x1009: 'app/playgo-chunk.sha', 0x100A: 'app/playgo-manifest.xml', 0x100B: 'shareparam.json',
        0x100C: 'shareoverlayimage.png', 0x100D: 'save_data.png', 0x100E: 'shareprivacyguardimage.png',
        0x1200: 'icon0.png', 0x1220: 'pic0.png', 0x1240: 'snd0.at9', 0x1260: 'changeinfo/changeinfo.xml',
        0x1280: 'icon0.dds', 0x12A0: 'pic0.dds', 0x12C0: 'pic1.dds',
    }
    for i in range(31):
        names[0x1201 + i] = f'icon0_{i:02d}.png'
        names[0x1241 + i] = f'pic1_{i:02d}.png'
        names[0x1261 + i] = f'changeinfo/changeinfo_{i:02d}.xml'
        names[0x1281 + i] = f'icon0_{i:02d}.dds'
        names[0x12C1 + i] = f'pic1_{i:02d}.dds'
    for i in range(128):
        names[0x1400 + i] = f'trophy/trophy{i:02d}.trp'
    for i in range(10):
        names[0x1600 + i] = f'keymap_rp/{i + 1:03d}.png'
    return names


ENTRY_NAMES = _entry_names()


class PkgError(Exception):
    """A package this reader cannot use. `stage` names the step ('read' here); `code` is a stable
    identifier the launcher maps to a message."""

    def __init__(self, code, message, stage='read'):
        super().__init__(message)
        self.code = code
        self.stage = stage


def _check_range(offset, size, limit, what):
    if offset < 0 or size < 0 or offset + size > limit:
        raise PkgError('truncated', f'{what} at {offset:#x}+{size:#x} is outside the file ({limit:#x} bytes): '
                                    'the package is truncated or corrupt')


class Source:
    """Random access to a byte range of an open file (64-bit offsets)."""

    def __init__(self, stream, base, size):
        self.stream, self.base, self.size = stream, base, size

    def read(self, offset, size):
        _check_range(offset, size, self.size, 'data')
        self.stream.seek(self.base + offset)
        data = self.stream.read(size)
        if len(data) != size:
            raise PkgError('truncated', 'unexpected end of file: the package is truncated')
        return data


def parse_sfo(data):
    """param.sfo bytes -> {key: str|int}. Same format as prepare.sfo (kept separate so the
    reader does not depend on the preparation scripts)."""
    if len(data) < 20:
        raise PkgError('bad-sfo', 'param.sfo is too short')
    magic, _version, key_table, data_table, count = struct.unpack_from('<4sIIII', data, 0)
    if magic != b'\0PSF':
        raise PkgError('bad-sfo', 'param.sfo has no PSF signature')
    if 20 + count * 16 > len(data):
        raise PkgError('bad-sfo', 'param.sfo index is truncated')
    values = {}
    for i in range(count):
        key_off, fmt, length, _maximum, data_off = struct.unpack_from('<HHIII', data, 20 + i * 16)
        start = key_table + key_off
        end = data.find(b'\0', start)
        if start >= len(data) or end < 0:
            raise PkgError('bad-sfo', 'param.sfo key is out of range')
        key = data[start:end].decode('utf-8', 'replace')
        raw = data[data_table + data_off:data_table + data_off + length]
        if len(raw) != length:
            raise PkgError('bad-sfo', 'param.sfo value is out of range')
        if fmt == 0x0404 and length == 4:
            values[key] = struct.unpack('<I', raw)[0]
        else:
            values[key] = raw.split(b'\0', 1)[0].decode('utf-8', 'replace')
    return values


# ---- PFS -------------------------------------------------------------------------------------

class Inode:
    __slots__ = ('number', 'mode', 'flags', 'size', 'size_compressed', 'blocks', 'direct', 'indirect')


class Pfs:
    """A PFS image read through `source` (an object with read(offset, size) and size)."""

    def __init__(self, source, what='PFS image'):
        self.source = source
        self.what = what
        if source.size < 0x380:
            raise PkgError('truncated', f'{what} is too short')
        header = source.read(0, 0x380)
        version, magic = struct.unpack_from('<QQ', header, 0)
        if magic != PFS_MAGIC:
            raise PkgError('bad-pfs', f'{what}: no PFS signature (version {version}, magic {magic})')
        self.mode, = struct.unpack_from('<H', header, 0x1C)
        (self.block_size, _backups, self.block_count, self.inode_count, _data_blocks,
         self.inode_block_count, self.superroot) = struct.unpack_from('<IIQQQQQ', header, 0x20)
        if self.mode & PFS_ENCRYPTED:
            raise PkgError('encrypted', f'{what} is encrypted (PFS mode {self.mode:#x}): reading it needs '
                                        'keys that this port does not include')
        if self.block_size < 0x1000 or self.block_size & (self.block_size - 1) or self.block_size > 0x100000:
            raise PkgError('bad-pfs', f'{what}: unsupported block size {self.block_size:#x}')
        signed = bool(self.mode & PFS_SIGNED)
        wide = bool(self.mode & PFS_64BIT)
        self.pointer_size = 8 if wide else 4
        self.pointer_stride = self.pointer_size + (32 if signed else 0)  # signature first
        self.inode_size = 0x64 + 17 * self.pointer_stride
        self.inodes_per_block = self.block_size // self.inode_size
        if not 0 < self.inode_count <= self.inode_block_count * self.inodes_per_block:
            raise PkgError('bad-pfs', f'{what}: inode table does not match its size')
        if self.superroot >= self.inode_count:
            raise PkgError('bad-pfs', f'{what}: super-root inode out of range')

    def _pointer(self, data, index):
        offset = index * self.pointer_stride + (self.pointer_stride - self.pointer_size)
        return struct.unpack_from('<Q' if self.pointer_size == 8 else '<I', data, offset)[0]

    def inode(self, number):
        if not 0 <= number < self.inode_count:
            raise PkgError('bad-pfs', f'{self.what}: inode {number} out of range')
        block = 1 + number // self.inodes_per_block
        offset = block * self.block_size + (number % self.inodes_per_block) * self.inode_size
        raw = self.source.read(offset, self.inode_size)
        node = Inode()
        node.number = number
        node.mode, _links, node.flags, node.size, node.size_compressed = struct.unpack_from('<HHIqq', raw, 0)
        node.blocks, = struct.unpack_from('<I', raw, 0x60)
        pointers = raw[0x64:]
        node.direct = [self._pointer(pointers, i) for i in range(12)]
        node.indirect = [self._pointer(pointers, 12 + i) for i in range(5)]
        if node.size < 0 or node.size_compressed < 0:
            raise PkgError('bad-pfs', f'{self.what}: inode {number} has a negative size')
        return node

    def block_runs(self, node, stored_size):
        """[(first block, count)] of the blocks holding `stored_size` bytes of `node`."""
        needed = -(-stored_size // self.block_size)
        blocks = []
        per_block = self.block_size // self.pointer_stride

        def take(pointer, depth):
            if len(blocks) >= needed:
                return
            if depth == 0:
                blocks.append(pointer)
                return
            table = self.source.read(self._block_offset(pointer), self.block_size)
            for i in range(per_block):
                if len(blocks) >= needed:
                    return
                take(self._pointer(table, i), depth - 1)

        for pointer in node.direct:
            take(pointer, 0)
        for depth, pointer in zip((1, 2, 3), node.indirect):
            if len(blocks) >= needed:
                break
            take(pointer, depth)
        if len(blocks) < needed:
            raise PkgError('bad-pfs', f'{self.what}: inode {node.number} maps fewer blocks than its size')
        runs = []
        for block in blocks:
            if runs and runs[-1][0] + runs[-1][1] == block:
                runs[-1][1] += 1
            else:
                runs.append([block, 1])
        return [(first, count) for first, count in runs]

    def _block_offset(self, block):
        offset = block * self.block_size
        _check_range(offset, self.block_size, self.source.size, f'{self.what} block {block}')
        return offset

    def open(self, node):
        """A Source-like reader of a file's bytes (decompressed when the inode says so)."""
        stored = node.size_compressed if node.flags & INODE_COMPRESSED and node.size_compressed else node.size
        stream = PfsFile(self, node, stored)
        if node.flags & INODE_COMPRESSED and stored and stream.read(0, 4) == PFSC_MAGIC:
            return Pfsc(stream, node.size, f'{self.what} inode {node.number}')
        return stream

    def directory(self, node):
        """[(name, type, inode number)] of a directory inode, '.' and '..' left out."""
        data_size = node.size
        if data_size > 64 * 1024 * 1024:
            raise PkgError('bad-pfs', f'{self.what}: directory inode {node.number} is implausibly large')
        reader = PfsFile(self, node, data_size)
        entries = []
        for start in range(0, data_size, self.block_size):
            block = reader.read(start, min(self.block_size, data_size - start))
            pos = 0
            while pos + 16 <= len(block):
                number, kind, name_length, entry_size = struct.unpack_from('<IIII', block, pos)
                if entry_size == 0:
                    break
                if entry_size < 16 + name_length or pos + entry_size > len(block):
                    raise PkgError('bad-pfs', f'{self.what}: corrupt directory entry in inode {node.number}')
                name = block[pos + 16:pos + 16 + name_length].decode('utf-8', 'replace')
                if kind not in (DIRENT_DOT, DIRENT_DOTDOT):
                    entries.append((name, kind, number))
                pos += entry_size
        return entries


class PfsFile:
    """Bytes of one PFS file: its block runs, read in pieces."""

    def __init__(self, pfs, node, stored_size):
        self.pfs, self.size = pfs, stored_size
        self.runs = pfs.block_runs(node, stored_size) if stored_size else []
        self.starts = []
        position = 0
        for _first, count in self.runs:
            self.starts.append(position)
            position += count * pfs.block_size

    def read(self, offset, size):
        _check_range(offset, size, self.size, 'file data')
        parts, block_size = [], self.pfs.block_size
        index = bisect.bisect_right(self.starts, offset) - 1
        while size > 0:
            first, count = self.runs[index]
            inside = offset - self.starts[index]
            length = min(size, count * block_size - inside)
            parts.append(self.pfs.source.read(first * block_size + inside, length))
            offset += length
            size -= length
            index += 1
        return b''.join(parts)


class Pfsc:
    """A PFSC-compressed image (the inner pfs_image.dat): random access through its block table."""

    def __init__(self, source, expected_size=None, what='PFSC image'):
        self.source, self.what = source, what
        header = source.read(0, 0x30)
        magic, _unk4, _unk8, self.block_size, _block_size2, table, _data_start, self.size = \
            struct.unpack_from('<4sIIIQQQQ', header, 0)
        if magic != PFSC_MAGIC:
            raise PkgError('bad-pfsc', f'{what}: no PFSC signature')
        if not self.block_size or self.block_size & (self.block_size - 1) or self.block_size > 0x1000000:
            raise PkgError('bad-pfsc', f'{what}: unsupported block size {self.block_size:#x}')
        if expected_size is not None and expected_size and self.size != expected_size:
            raise PkgError('bad-pfsc', f'{what}: size {self.size} does not match {expected_size}')
        self.count = -(-self.size // self.block_size)
        raw = source.read(table, (self.count + 1) * 8)
        self.offsets = struct.unpack(f'<{self.count + 1}Q', raw)
        for a, b in zip(self.offsets, self.offsets[1:]):
            if b < a or b > source.size:
                raise PkgError('bad-pfsc', f'{what}: corrupt block table')
        self.cache = {}

    def block(self, index):
        if index in self.cache:
            return self.cache[index]
        start, end = self.offsets[index], self.offsets[index + 1]
        expected = min(self.block_size, self.size - index * self.block_size)
        stored = end - start
        if stored == 0:
            data = bytes(expected)
        elif stored >= self.block_size:
            data = self.source.read(start, expected)
        else:
            raw = self.source.read(start, stored)
            try:
                data = zlib.decompress(raw)
            except zlib.error:
                try:
                    data = zlib.decompress(raw, -15)
                except zlib.error as error:
                    raise PkgError('bad-pfsc', f'{self.what}: block {index} does not decompress ({error})')
            data = data[:expected]
        if len(data) != expected:
            raise PkgError('bad-pfsc', f'{self.what}: block {index} has {len(data)} bytes, expected {expected}')
        if len(self.cache) >= 8:
            self.cache.pop(next(iter(self.cache)))
        self.cache[index] = data
        return data

    def read(self, offset, size):
        _check_range(offset, size, self.size, f'{self.what} data')
        parts = []
        while size > 0:
            index, inside = divmod(offset, self.block_size)
            data = self.block(index)
            piece = data[inside:inside + size]
            parts.append(piece)
            offset += len(piece)
            size -= len(piece)
        return b''.join(parts)


# ---- package ---------------------------------------------------------------------------------

class PkgFile:
    """One file to extract: its relative path, size and a reader (read(offset, size))."""
    __slots__ = ('path', 'size', 'reader')

    def __init__(self, path, size, reader):
        self.path, self.size, self.reader = path, size, reader


class Package:
    """An opened PS4 package. Use as a context manager, or call close()."""

    def __init__(self, path):
        self.path = os.fspath(path)
        self.stream = open(self.path, 'rb')
        try:
            self._parse()
        except BaseException:
            self.stream.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self.stream.close()

    def _parse(self):
        self.stream.seek(0, os.SEEK_END)
        self.file_size = self.stream.tell()
        whole = Source(self.stream, 0, self.file_size)
        if self.file_size < 4:
            raise PkgError('not-pkg', 'the file is too short to be a package')
        magic, = struct.unpack('>I', whole.read(0, 4))
        if magic == PS3_MAGIC:
            raise PkgError('ps3', 'this is a PS3 package (magic 7F 50 4B 47), not a PS4 one')
        if magic != PS4_MAGIC:
            raise PkgError('not-pkg', f'not a PS4 package (magic {magic:08X}, expected 7F434E54)')
        if self.file_size < 0x1000:
            raise PkgError('truncated', 'the package header is truncated')
        header = whole.read(0, 0x1000)
        (self.pkg_type, _unk8, self.file_count, self.entry_count, _sc_count, _count2, self.table_offset,
         self.entry_data_size, self.body_offset, self.body_size, self.content_offset,
         self.content_size) = struct.unpack_from('>IIIIHHIIQQQQ', header, 4)
        self.content_id = header[0x40:0x64].split(b'\0', 1)[0].decode('ascii', 'replace')
        self.drm_type, self.content_type, self.content_flags = struct.unpack_from('>III', header, 0x70)
        (_count, self.pfs_flags, self.pfs_offset, self.pfs_size, _mount_offset, _mount_size,
         self.declared_size) = struct.unpack_from('>IQQQQQQ', header, 0x404)
        if self.entry_count > 10000:
            raise PkgError('bad-header', f'implausible entry count {self.entry_count}')
        _check_range(self.table_offset, self.entry_count * 32, self.file_size, 'entry table')
        if self.declared_size and self.declared_size > self.file_size:
            raise PkgError('truncated', f'the package is truncated: {self.file_size} of {self.declared_size} bytes')
        table = whole.read(self.table_offset, self.entry_count * 32)
        self.entries = []
        for i in range(self.entry_count):
            entry_id, _name_off, flags1, _flags2, offset, size = struct.unpack_from('>IIIIII', table, i * 32)
            self.entries.append(dict(id=entry_id, flags=flags1, offset=offset, size=size,
                                     encrypted=bool(flags1 & ENTRY_ENCRYPTED)))
        sfo_entry = next((e for e in self.entries if e['id'] == ENTRY_PARAM_SFO), None)
        if sfo_entry is None:
            raise PkgError('no-sfo', 'the package has no param.sfo entry')
        if sfo_entry['encrypted']:
            raise PkgError('encrypted', 'the package\'s param.sfo is encrypted')
        _check_range(sfo_entry['offset'], sfo_entry['size'], self.file_size, 'param.sfo entry')
        self.sfo = parse_sfo(whole.read(sfo_entry['offset'], sfo_entry['size']))
        self.whole = whole
        self._pfs = None
        self.pfs_error = None
        if self.pfs_size:
            try:
                _check_range(self.pfs_offset, self.pfs_size, self.file_size, 'PFS image')
                self._pfs = Pfs(Source(self.stream, self.pfs_offset, self.pfs_size))
            except PkgError as error:
                self.pfs_error = error

    # -- identity --
    @property
    def title_id(self):
        value = self.sfo.get('TITLE_ID')
        return value if isinstance(value, str) and value else self.content_id[7:16]

    @property
    def category(self):
        return str(self.sfo.get('CATEGORY', ''))

    @property
    def kind(self):
        """'base' (gd), 'update' (gp), 'dlc' (ac) or 'other'."""
        category = self.category
        if category == 'gp':
            return 'update'
        if category == 'gd':
            return 'base'
        if category == 'ac' or self.content_type == 0x1B:
            return 'dlc'
        if not category and self.content_flags & 0xF0000000 in (0x40000000, 0x60000000):
            return 'update'
        return 'other'

    def info(self):
        return dict(path=self.path, file_size=self.file_size, content_id=self.content_id,
                    title_id=self.title_id, title=self.sfo.get('TITLE', ''), category=self.category,
                    kind=self.kind, app_ver=self.sfo.get('APP_VER', ''), version=self.sfo.get('VERSION', ''),
                    content_type=CONTENT_TYPES.get(self.content_type, f'{self.content_type:#x}'),
                    content_flags=f'{self.content_flags:#010x}', drm_type=self.drm_type,
                    pfs_size=self.pfs_size,
                    pfs_mode=None if self._pfs is None else f'{self._pfs.mode:#x}',
                    pfs_error=None if self.pfs_error is None else
                    dict(code=self.pfs_error.code, message=str(self.pfs_error)),
                    encrypted_entries=sum(e['encrypted'] for e in self.entries))

    # -- files --
    def system_files(self):
        """[PkgFile] of the plaintext sce_sys entries (relative to the game folder)."""
        files = []
        for entry in self.entries:
            name = ENTRY_NAMES.get(entry['id'])
            if not name or entry['encrypted']:
                continue
            _check_range(entry['offset'], entry['size'], self.file_size, f'entry {name}')
            reader = Source(self.stream, entry['offset'], entry['size'])
            files.append(PkgFile('sce_sys/' + name, entry['size'], reader))
        return files

    def app_tree(self):
        """The PFS that holds the game files and the inode of its root ('uroot', or the super-root),
        reaching through the inner PFSC image when there is one."""
        if self._pfs is None:
            raise self.pfs_error or PkgError('no-pfs', 'the package has no PFS image')
        pfs = self._pfs
        for _depth in range(2):
            root = self._uroot(pfs)
            entries = pfs.directory(root)
            image = next((n for name, kind, n in entries if kind == DIRENT_FILE and name == 'pfs_image.dat'), None)
            if image is None:
                return pfs, root
            node = pfs.inode(image)
            reader = pfs.open(node)
            if reader.read(0, 4) == PFSC_MAGIC:
                reader = Pfsc(reader, None, 'inner pfs_image.dat')
            pfs = Pfs(reader, 'inner PFS image')
        raise PkgError('bad-pfs', 'nested pfs_image.dat more than two levels deep')

    @staticmethod
    def _uroot(pfs):
        root = pfs.inode(pfs.superroot)
        entries = pfs.directory(root)
        uroot = next((n for name, kind, n in entries if kind == DIRENT_DIR and name == 'uroot'), None)
        return pfs.inode(uroot) if uroot is not None else root

    def game_files(self):
        """[PkgFile] and [directories] of the game files in the PFS, paths checked (no absolute
        path, no '..', no separator inside a name)."""
        pfs, root = self.app_tree()
        files, folders = [], []
        seen = {root.number}
        stack = [(root, PurePosixPath())]
        while stack:
            node, prefix = stack.pop()
            for name, kind, number in pfs.directory(node):
                if not safe_name(name):
                    raise PkgError('unsafe-path', f'unsafe file name in the package: {name!r}')
                relative = prefix / name
                if kind == DIRENT_DIR:
                    if number in seen:
                        raise PkgError('bad-pfs', f'directory loop at {relative}')
                    seen.add(number)
                    folders.append(str(relative))
                    stack.append((pfs.inode(number), relative))
                elif kind == DIRENT_FILE:
                    child = pfs.inode(number)
                    files.append(PkgFile(str(relative), child.size, _Lazy(pfs, child)))
        return files, folders


class _Lazy:
    """Opens a PFS file's reader on first use (block maps are built only for files extracted)."""

    def __init__(self, pfs, node):
        self.pfs, self.node, self.reader = pfs, node, None

    def read(self, offset, size):
        if self.reader is None:
            self.reader = self.pfs.open(self.node)
        return self.reader.read(offset, size)


def safe_name(name):
    return bool(name) and name not in ('.', '..') and '/' not in name and '\\' not in name and '\0' not in name


def inspect(path):
    """info() of a package; PkgError when it cannot be read."""
    with Package(path) as package:
        return package.info()


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2 or argv[0] not in ('info', 'list'):
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 2
    try:
        with Package(argv[1]) as package:
            if argv[0] == 'info':
                print(json.dumps(package.info(), indent=2, ensure_ascii=False))
            else:
                for item in package.system_files():
                    print(f'{item.size:>14}  {item.path}')
                files, _folders = package.game_files()
                for item in sorted(files, key=lambda f: f.path):
                    print(f'{item.size:>14}  {item.path}')
    except PkgError as error:
        print(f'{error.code}: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
