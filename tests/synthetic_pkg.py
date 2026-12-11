# SPDX-License-Identifier: GPL-2.0-or-later
"""Synthetic PS4 packages for the tests: built here from nothing, no game data, no keys.

build_pkg() writes a package laid out as the reader expects a real one: big-endian header,
entry table (param.sfo, icon0.png, pic1.png, a trophy file and an "encrypted" license entry whose
bytes are random), and a PFS image (any of the four inode layouts) whose uroot holds either the
game files directly or a PFSC-compressed pfs_image.dat with an inner PFS. The game files are the
upstream test fixtures for SELF images (tests/test_link_libc.self_fixture), so the same
preparation chain as run.py (prepare, link_libc, link_modules) accepts them.
"""
import os
import struct
import zlib

from test_link_libc import self_fixture

PFS_MAGIC = 20130315


def sfo(entries):
    """A param.sfo from [(key, str|int)], keys sorted as the format requires."""
    entries = sorted(entries)
    keys, data, index = b'', b'', []
    for key, value in entries:
        key_offset = len(keys)
        keys += key.encode() + b'\0'
        if isinstance(value, int):
            raw, fmt, length, maximum = struct.pack('<I', value), 0x0404, 4, 4
        else:
            raw = value.encode() + b'\0'
            fmt, length = 0x0204, len(raw)
            maximum = (length + 3) & ~3
            raw = raw.ljust(maximum, b'\0')
        index.append((key_offset, fmt, length, maximum, len(data)))
        data += raw
    keys = keys.ljust((len(keys) + 3) & ~3, b'\0')
    key_table = 20 + 16 * len(index)
    out = struct.pack('<4sIIII', b'\0PSF', 0x101, key_table, key_table + len(keys), len(index))
    for item in index:
        out += struct.pack('<HHIII', *item)
    return out + keys + data


def game_sfo(title_id='CUSA01623', category='gd', app_ver='01.00', version='01.00', title='Synthetic Title'):
    return sfo([('APP_VER', app_ver), ('CATEGORY', category), ('CONTENT_ID', f'UP9000-{title_id}_00-SYNTHETIC0000000'),
                ('TITLE', title), ('TITLE_ID', title_id), ('VERSION', version)])


def _with_header(data, header):
    """`data` (a self_fixture SELF) with one more program header (its table has room)."""
    data = bytearray(data)
    count = struct.unpack_from('<H', data, 96 + 56)[0]
    struct.pack_into('<H', data, 96 + 56, count + 1)
    struct.pack_into('<IIQQQQQQ', data, 160 + count * 56, *header)
    return data


def eboot():
    """self_fixture with a SCE_PROCPARAM header: what link_libc needs of an eboot.bin."""
    return bytes(_with_header(self_fixture(), (0x61000001, 4, 0x1000, 8, 0, 0, 8, 8)))


def tls_module(nid=b'bzQExy189ZI'):
    """self_fixture with a PT_TLS header and a DT_INIT tag: what link_libc needs of a libc.prx.
    `nid` (11 characters) names its one export; each module needs its own."""
    data = _with_header(self_fixture(), (7, 4, 0x1000, 0, 0, 0, 16, 16))
    data[0x220:0x22b] = nid
    # One more dynamic tag (DT_INIT = 12) before the terminator: the dynlibdata segment grows by 16.
    struct.pack_into('<QQQQ', data, 64, 0x100800, 0x220, 0x170, 0x170)       # SELF segment 1
    struct.pack_into('<Q', data, 216 + 32, 0x170)                               # dynlibdata filesz
    struct.pack_into('<QQ', data, 272 + 32, 192, 192)                           # dynamic filesz/memsz
    struct.pack_into('<QQQQ', data, 0x2d0 + 16 * 10, 12, 0, 0, 0)               # DT_INIT 0, then DT_NULL
    return bytes(data)


def game_tree(title_id='CUSA01623', category='gd', app_ver='01.00', extra=None, big=0):
    """{relative path: bytes} of a synthetic dump the port's checks and preparation accept."""
    tree = {
        'eboot.bin': eboot(),
        'sce_module/libc.prx': tls_module(),
        'sce_module/libSceFios2.prx': tls_module(b'SyntheticF2'),
        'dvdroot_ps4/data/readme.txt': b'synthetic test data, not from any game\n',
        'dvdroot_ps4/data/zeros.bin': bytes(70000),
    }
    if big:
        tree['dvdroot_ps4/data/large.bin'] = os.urandom(big)
    if category == 'gp':
        tree = {'eboot.bin': eboot()}
    tree.update(extra or {})
    return tree


# ---- PFS writer ------------------------------------------------------------------------------

def _dirent(number, kind, name):
    encoded = name.encode()
    size = (16 + len(encoded) + 1 + 7) & ~7
    return struct.pack('<IIII', number, kind, len(encoded), size) + encoded.ljust(size - 16, b'\0')


def pfs_image(tree, block_size=0x1000, signed=False, wide=False, encrypted=False):
    """A PFS image (bytes) holding `tree` ({path: bytes}) under uroot."""
    stride = (8 if wide else 4) + (32 if signed else 0)
    inode_size = 0x64 + 17 * stride
    per_block = block_size // inode_size
    pointers_per_block = block_size // stride
    # Directory tree: inode numbers 0 super-root, 1 flat_path_table, 2 uroot, then the rest.
    dirs = {'': 2}
    files = {}
    order = [('', 'dir')]
    for path in sorted(tree):
        parts = path.split('/')
        for i in range(1, len(parts)):
            folder = '/'.join(parts[:i])
            if folder not in dirs:
                dirs[folder] = None
                order.append((folder, 'dir'))
        order.append((path, 'file'))
    number = 3
    for path, kind in order:
        if kind == 'dir' and dirs[path] is None:
            dirs[path] = number
            number += 1
        elif kind == 'file':
            files[path] = number
            number += 1
    inode_count = number
    inode_blocks = -(-inode_count // per_block)
    next_block = [1 + inode_blocks]
    blocks = {}   # block number -> bytes
    inodes = {}

    def store(data):
        """Blocks for data, plus pointer blocks; returns (direct[12], indirect[5], count)."""
        count = -(-len(data) // block_size)
        numbers = []
        for i in range(count):
            numbers.append(next_block[0])
            blocks[next_block[0]] = data[i * block_size:(i + 1) * block_size]
            next_block[0] += 1
        direct = numbers[:12] + [0] * (12 - len(numbers[:12]))
        rest = numbers[12:]
        indirect = [0] * 5

        def pointer_block(values):
            number = next_block[0]
            next_block[0] += 1
            raw = b''.join((b'\xaa' * (stride - (8 if wide else 4))) + struct.pack('<Q' if wide else '<I', v)
                           for v in values)
            blocks[number] = raw
            return number
        if rest:
            single, rest = rest[:pointers_per_block], rest[pointers_per_block:]
            indirect[0] = pointer_block(single)
        if rest:
            tables = []
            while rest:
                chunk, rest = rest[:pointers_per_block], rest[pointers_per_block:]
                tables.append(pointer_block(chunk))
            if len(tables) > pointers_per_block:
                raise ValueError('synthetic file too large for double indirect blocks')
            indirect[1] = pointer_block(tables)
        return direct, indirect, count

    def directory(entries, self_number, parent):
        raw = bytearray()
        for item in [_dirent(self_number, 4, '.'), _dirent(parent, 5, '..')] + entries:
            used = len(raw) % block_size
            if used + len(item) > block_size:
                raw += bytes(block_size - used)
            raw += item
        raw += bytes(-len(raw) % block_size)
        return bytes(raw)

    def add_inode(number, data, mode, size=None):
        direct, indirect, count = store(data)
        inodes[number] = (mode, len(data) if size is None else size, count, direct, indirect)

    add_inode(1, b'synthetic flat path table', 0x8000 | 0o444)
    for path in sorted(dirs, key=lambda p: -p.count('/') if p else 1):
        pass
    for folder, number in sorted(dirs.items(), key=lambda item: item[1]):
        children = []
        for path, child in sorted(dirs.items()):
            if path and path.rsplit('/', 1)[0] == folder if '/' in path else (path and folder == ''):
                children.append(_dirent(child, 3, path.rsplit('/', 1)[-1]))
        for path, child in sorted(files.items()):
            parent = path.rsplit('/', 1)[0] if '/' in path else ''
            if parent == folder:
                children.append(_dirent(child, 2, path.rsplit('/', 1)[-1]))
        parent_number = 0 if folder == '' else dirs[folder.rsplit('/', 1)[0] if '/' in folder else '']
        data = directory(children, number, parent_number)
        add_inode(number, data, 0x4000 | 0o555)
    for path, number in files.items():
        add_inode(number, tree[path], 0x8000 | 0o444)
    root = directory([_dirent(1, 2, 'flat_path_table'), _dirent(2, 3, 'uroot')], 0, 0)
    add_inode(0, root, 0x4000 | 0o555)

    total = next_block[0]
    image = bytearray(total * block_size)
    mode = (1 if signed else 0) | (2 if wide else 0) | (4 if encrypted else 0)
    struct.pack_into('<QQQBBBBHH', image, 0, 1, PFS_MAGIC, 0, 0, 1, 1, 0, mode, 0)
    struct.pack_into('<IIQQQQQ', image, 0x20, block_size, 0, total, inode_count, total - 1 - inode_blocks,
                     inode_blocks, 0)
    for number, (inode_mode, size, count, direct, indirect) in inodes.items():
        raw = bytearray(inode_size)
        struct.pack_into('<HHIqq', raw, 0, inode_mode, 1, 0, size, size)
        struct.pack_into('<I', raw, 0x60, count)
        for i, pointer in enumerate(direct + indirect):
            offset = 0x64 + i * stride
            raw[offset:offset + stride - (8 if wide else 4)] = b'\x55' * (stride - (8 if wide else 4))
            struct.pack_into('<Q' if wide else '<I', raw, offset + stride - (8 if wide else 4), pointer)
        block = 1 + number // per_block
        offset = block * block_size + (number % per_block) * inode_size
        image[offset:offset + inode_size] = raw
    for number, data in blocks.items():
        image[number * block_size:number * block_size + len(data)] = data
    return bytes(image)


def pfsc(data, block_size=0x10000):
    """`data` (a whole inner image) in PFSC form: stored or zlib blocks behind an offset table."""
    count = -(-len(data) // block_size)
    table = 0x30
    data_start = table + (count + 1) * 8
    payload, offsets = bytearray(), []
    for i in range(count):
        chunk = data[i * block_size:(i + 1) * block_size]
        packed = zlib.compress(chunk, 6)
        offsets.append(data_start + len(payload))
        payload += packed if len(packed) < block_size else chunk.ljust(block_size, b'\0')
    offsets.append(data_start + len(payload))
    header = struct.pack('<4sIIIQQQQ', b'PFSC', 0, 6, block_size, block_size, table, data_start, len(data))
    return header + struct.pack(f'<{count + 1}Q', *offsets) + payload


# ---- package writer ----------------------------------------------------------------------------

def build_pkg(path, tree=None, *, title_id='CUSA01623', category='gd', app_ver='01.00', inner=True,
              signed=False, wide=False, encrypted=False, block_size=0x1000, magic=0x7F434E54,
              content_type=0x1A, content_flags=0x0A000000, sfo_bytes=None):
    """Writes a synthetic PS4 package to `path` and returns its size."""
    tree = game_tree(title_id, category, app_ver) if tree is None else tree
    if inner:
        inner_image = pfs_image(tree, block_size=block_size)
        outer = pfs_image({'pfs_image.dat': pfsc(inner_image, max(block_size, 0x4000))}, block_size=block_size,
                          signed=signed, wide=wide, encrypted=encrypted)
    else:
        outer = pfs_image(tree, block_size=block_size, signed=signed, wide=wide, encrypted=encrypted)
    sfo_data = sfo_bytes if sfo_bytes is not None else game_sfo(title_id, category, app_ver)
    entries = [(0x1000, 0, sfo_data), (0x1200, 0, b'\x89PNG synthetic icon'), (0x1006, 0, b'\x89PNG synthetic pic1'),
               (0x1400, 0, b'synthetic trophy'), (0x0400, 0x80000000, os.urandom(1024))]
    table_offset = 0x2000
    data_offset = table_offset + len(entries) * 32
    table, blobs = bytearray(), bytearray()
    for entry_id, flags, blob in entries:
        table += struct.pack('>IIIIIIQ', entry_id, 0, flags, 0, data_offset + len(blobs), len(blob), 0)
        blobs += blob + bytes(-len(blob) % 16)
    pfs_offset = (data_offset + len(blobs) + 0xFFFF) & ~0xFFFF
    total = pfs_offset + len(outer)
    header = bytearray(0x1000)
    content_id = f'UP9000-{title_id}_00-SYNTHETIC0000000'.encode()
    struct.pack_into('>IIIIIHHIIQQQQ', header, 0, magic, 0x80000001, 0, len(entries), len(entries), len(entries),
                     len(entries), table_offset, len(blobs), table_offset, total - table_offset, pfs_offset, len(outer))
    header[0x40:0x40 + len(content_id)] = content_id
    struct.pack_into('>III', header, 0x70, 0xF, content_type, content_flags)
    struct.pack_into('>IQQQQQQ', header, 0x404, 1, 0, pfs_offset, len(outer), 0, 0, total)
    with open(path, 'wb') as stream:
        stream.write(header)
        stream.write(bytes(table_offset - len(header)))
        stream.write(table)
        stream.write(blobs)
        stream.write(bytes(pfs_offset - data_offset - len(blobs)))
        stream.write(outer)
    return total
