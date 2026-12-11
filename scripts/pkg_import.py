#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Installs a PS4 package (.pkg) of the game, or of its update, into the port's own storage.

The launcher's "Import PS4 PKG" button runs plan() and install(); so does the command line below
(and the tests). Stages, in order; a failure names the one it stopped at:

  read      header, entry table, param.sfo, PFS (ps4_pkg): PS3 package, other title, encrypted
            or truncated package, a DLC, an update without a compatible base game
  space     the files' total against the free space of the destination
  extract   the files, in 4 MiB pieces, into <data>/games/.staging-*: 64-bit sizes and offsets,
            every path kept inside the staging folder, cancellable between pieces
  verify    the same dump checks as the Play button (eboot.bin, sce_sys/param.sfo,
            sce_module/libc.prx, sce_module/libSceFios2.prx; an update: eboot.bin, param.sfo),
            and the extracted param.sfo against the package's
  prepare   the same executable preparation run.py does before every start (prepare.py,
            link_libc.py, link_modules.py), into a scratch folder; an update on the overlay view
            of game_update.py over the installed base game
  activate  the staging folder takes the place of <data>/games/<TITLE_ID>/<base|update> and the
            caller's activate(path) records it (settings.json game_dir/update_dir, ini game_dir);
            the previous folder is removed only after that, and comes back if it fails

Saves (<data>/user), settings and the previous installation are never touched before activate;
an error, a cancel or an interrupted run leaves them as they were. A later run removes what an
interrupted one left (.staging-*, .prepare-*) and puts back a folder an interrupted activation
had moved aside (.previous-*).

Command line:  pkg_import.py inspect FILE.pkg
               pkg_import.py install FILE.pkg --data DIR [--base DIR]
"""
import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import threading
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))  # ps4_pkg, prepare, ... (also with python -I)
import ps4_pkg  # noqa: E402

STAGES = ('read', 'space', 'extract', 'verify', 'prepare', 'activate')
SPACE_MARGIN = 256 * 1024 * 1024
CHUNK = 4 * 1024 * 1024
REFERENCE_TITLES = ('CUSA01623', 'CUSA01715')   # documented references (README)
BASE_FILES = ('eboot.bin', 'sce_sys/param.sfo', 'sce_module/libc.prx', 'sce_module/libSceFios2.prx')
UPDATE_FILES = ('eboot.bin', 'sce_sys/param.sfo')


class ImportFailed(Exception):
    """An import that stopped: `stage` is one of STAGES, `code` a stable identifier."""

    def __init__(self, stage, code, message):
        super().__init__(message)
        self.stage, self.code = stage, code


class Cancelled(ImportFailed):
    def __init__(self, stage):
        super().__init__(stage, 'cancelled', 'cancelled by the player')


def games_dir(data_dir):
    return Path(data_dir) / 'games'


def known_title(title_id):
    """The port's profile for this title id (patches/*.xml declare them), or None."""
    from patches import game_profile
    return game_profile(title_id)


def sfo_values(folder):
    try:
        from prepare import read_sfo
        return read_sfo(Path(folder) / 'sce_sys/param.sfo') or {}
    except Exception:  # noqa: BLE001 (an unreadable folder has no identity)
        return {}


class Plan:
    """What a package holds and whether it may be installed (plan())."""

    def __init__(self, path, info, kind, accepted, code, reason, base_dir=None):
        self.path, self.info, self.kind = path, info, kind
        self.accepted, self.code, self.reason, self.base_dir = accepted, code, reason, base_dir

    @property
    def title_id(self):
        return self.info.get('title_id', '')


def plan(path, base_dir=None):
    """Reads the package (header, param.sfo, PFS tree) without writing anything. `base_dir` is the
    installed base game an update would go over. Raises ImportFailed('read', ...) for a file that
    is not a usable PS4 package; returns a Plan whose `accepted` is False, with the reason, for a
    package of another kind or title."""
    path = os.fspath(path)
    if not os.path.isfile(path):
        raise ImportFailed('read', 'missing', f'{path} is not a file')
    if not os.access(path, os.R_OK):
        raise ImportFailed('read', 'unreadable', f'{path} cannot be read in this session (storage permission)')
    try:
        with ps4_pkg.Package(path) as package:
            info = package.info()
            if package.pfs_error is None:
                files, _folders = package.game_files()
                system = package.system_files()
                info['file_count'] = len(files) + len(system)
                info['total_bytes'] = sum(f.size for f in files) + sum(f.size for f in system)
    except ps4_pkg.PkgError as error:
        raise ImportFailed('read', error.code, str(error)) from error
    except OSError as error:
        raise ImportFailed('read', 'unreadable', f'{path}: {error}') from error
    kind, title_id = info['kind'], info['title_id']
    if not known_title(title_id):
        return Plan(path, info, kind, False, 'other-title',
                    f'{title_id} ({info.get("title") or "?"}) is not a title this port runs')
    if info['pfs_error']:
        return Plan(path, info, kind, False, info['pfs_error']['code'], info['pfs_error']['message'])
    if kind == 'dlc':
        return Plan(path, info, kind, False, 'dlc', 'additional content (DLC) is not installed by the port')
    if kind == 'other':
        return Plan(path, info, kind, False, 'other-kind',
                    f'unsupported package category {info.get("category")!r}')
    if kind == 'update':
        base_id = sfo_values(base_dir).get('TITLE_ID') if base_dir else None
        if not base_dir or not (Path(base_dir) / 'eboot.bin').is_file():
            return Plan(path, info, kind, False, 'no-base', 'an update needs its base game installed first')
        if base_id != title_id:
            return Plan(path, info, kind, False, 'base-mismatch',
                        f'the update is for {title_id}, the installed base game is {base_id or "unknown"}')
    return Plan(path, info, kind, True, 'ok', '', base_dir if kind == 'update' else None)


# ---- install -------------------------------------------------------------------------------------

class Log:
    """Appends to <data>/logs/pkg_import.log (and keeps the lines for the caller)."""

    def __init__(self, data_dir):
        self.path = Path(data_dir) / 'logs' / 'pkg_import.log'
        self.lines = []
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    def __call__(self, text):
        line = f'{time.strftime("%Y-%m-%d %H:%M:%S")} {text}'
        self.lines.append(line)
        try:
            with self.path.open('a', encoding='utf-8') as stream:
                stream.write(line + '\n')
        except OSError:
            pass


@contextlib.contextmanager
def import_lock(root):
    """One import at a time per data folder (a second launcher, a double tap)."""
    root.mkdir(parents=True, exist_ok=True)
    lock = root / '.import.lock'
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        try:
            pid = int(lock.read_text().strip() or 0)
        except (OSError, ValueError):
            pid = 0
        if pid and pid != os.getpid() and _alive(pid):
            raise ImportFailed('read', 'busy', 'another import is running')
        lock.unlink(missing_ok=True)
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    try:
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        yield
    finally:
        lock.unlink(missing_ok=True)


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def recover(root, log=None):
    """Cleans what an interrupted import left in <data>/games: staging and scratch folders go,
    a folder moved aside by an activation that never finished comes back."""
    if not root.is_dir():
        return
    for entry in root.iterdir():
        name = entry.name
        if name.startswith('.previous-'):
            # .previous-<TITLE_ID>-<slot>-<uuid> of <TITLE_ID>/<slot>
            parts = name[len('.previous-'):].split('-')
            if len(parts) >= 3:
                final = root / parts[0] / parts[1]
                if not final.exists():
                    final.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(entry, final)
                    log and log(f'recover: restored {final} from {name}')
                    continue
            shutil.rmtree(entry, ignore_errors=True)
            log and log(f'recover: removed {name}')
        elif name.startswith(('.staging-', '.prepare-')):
            shutil.rmtree(entry, ignore_errors=True)
            log and log(f'recover: removed {name}')


def _inside(base, target):
    base, target = os.path.realpath(base), os.path.realpath(target)
    return os.path.commonpath([base, target]) == base and target != base


def _check(cancel, stage):
    if cancel is not None and cancel.is_set():
        raise Cancelled(stage)


def extract(package, staging, progress=None, cancel=None, log=None):
    """Writes the package's system and game files under `staging`; returns the bytes written."""
    files, folders = package.game_files()
    files = package.system_files() + files
    total = sum(f.size for f in files)
    done = 0
    for folder in sorted(folders):
        target = staging / folder
        if not _inside(staging, target):
            raise ImportFailed('extract', 'unsafe-path', f'path outside the destination: {folder}')
        target.mkdir(parents=True, exist_ok=True)
    for item in files:
        _check(cancel, 'extract')
        target = staging / item.path
        target.parent.mkdir(parents=True, exist_ok=True)
        if not _inside(staging, target) or target.is_symlink():
            raise ImportFailed('extract', 'unsafe-path', f'path outside the destination: {item.path}')
        with open(target, 'xb') as stream:
            offset = 0
            while offset < item.size:
                _check(cancel, 'extract')
                piece = min(CHUNK, item.size - offset)
                data = item.reader.read(offset, piece)
                stream.write(data)
                offset += piece
                done += piece
                if progress:
                    progress('extract', done, total, item.path)
            stream.flush()
            os.fsync(stream.fileno())
        if target.stat().st_size != item.size:
            raise ImportFailed('extract', 'short-write', f'{item.path}: wrote {target.stat().st_size} of {item.size} bytes')
        if progress:
            progress('extract', done, total, item.path)
    log and log(f'extract: {len(files)} files, {done} bytes')
    return done


def default_verify(folder, kind):
    """[(name, state)] of required files that are missing or empty (the launcher passes its own
    missing_game_files, the Play button's check)."""
    names = BASE_FILES if kind == 'base' else UPDATE_FILES
    missing = []
    for name in names:
        path = Path(folder) / name
        if not path.is_file():
            missing.append((name, 'missing'))
        elif path.stat().st_size == 0:
            missing.append((name, 'empty'))
    return missing


def prepare_game(game, scratch, log=None):
    """run.py's preparation of the executable (prepare, link_libc, link_modules) into `scratch`.
    Returns the step that failed and its message, or None."""
    import prepare
    import link_libc
    import link_modules
    scratch.mkdir(parents=True, exist_ok=True)
    for name, step in (('prepare.py', lambda: prepare.prepare(Path(game), scratch)),
                       ('link_libc.py', lambda: link_libc.link(Path(game), scratch)),
                       ('link_modules.py', lambda: link_modules.link(Path(game), scratch))):
        output = io.StringIO()
        try:
            with contextlib.redirect_stdout(output):
                step()
        except (ValueError, OSError, StopIteration, KeyError, IndexError, struct_error()) as error:
            log and log(f'prepare: {name} failed: {error!r}\n{output.getvalue()}')
            return name, explain_prepare(str(error))
        log and log(f'prepare: {name} ok\n{output.getvalue().strip()}')
    return None


def struct_error():
    import struct
    return struct.error


def explain_prepare(message):
    if 'encrypted' in message or 'expected PS4 SELF' in message:
        return (f'{message}: the eboot.bin is not a plaintext (fake-signed) SELF; '
                'the port cannot run an encrypted retail executable')
    return message


def install(path, data_dir, *, base_dir=None, verify=None, activate=None, progress=None, cancel=None,
            log=None):
    """Installs the package at `path`; returns {'kind', 'path', 'title_id', 'app_ver', 'title'}.
    `verify(folder, kind)` lists missing files ([] when complete), `activate(kind, path)` records
    the new folder (raises to refuse it). Raises ImportFailed / Cancelled; nothing is left behind
    then and the previous installation stays."""
    log = log or Log(data_dir)
    verify = verify or default_verify
    root = games_dir(data_dir)
    stage = 'read'
    with import_lock(root):
        recover(root, log)
        log(f'=== import {path}')
        try:
            chosen = plan(path, base_dir)
        except ImportFailed as error:
            log(f'read: {error.code}: {error}')
            raise
        info = chosen.info
        log('read: ' + json.dumps({k: info.get(k) for k in ('title_id', 'title', 'kind', 'category', 'app_ver',
                                                              'content_id', 'content_type', 'content_flags',
                                                              'pfs_mode', 'file_count', 'total_bytes')},
                                  ensure_ascii=False))
        if not chosen.accepted:
            log(f'read: refused: {chosen.code}: {chosen.reason}')
            raise ImportFailed('read', chosen.code, chosen.reason)
        kind, title_id = chosen.kind, chosen.title_id
        token = uuid.uuid4().hex[:8]
        staging = root / f'.staging-{title_id}-{kind}-{token}'
        scratch = root / f'.prepare-{token}'
        final = root / title_id / kind
        try:
            stage = 'space'
            _check(cancel, stage)
            need = info.get('total_bytes', 0) + SPACE_MARGIN
            free = shutil.disk_usage(root).free
            log(f'space: need {need} bytes, free {free}')
            if free < need:
                raise ImportFailed(stage, 'no-space', f'{need - free} more bytes are needed in {root} '
                                                      f'({need} needed, {free} free)')
            stage = 'extract'
            staging.mkdir(parents=True)
            with ps4_pkg.Package(path) as package:
                try:
                    extract(package, staging, progress, cancel, log)
                except ps4_pkg.PkgError as error:
                    raise ImportFailed(stage, error.code, str(error)) from error
            stage = 'verify'
            _check(cancel, stage)
            if progress:
                progress(stage, 0, 1, '')
            missing = verify(staging, kind)
            if missing:
                raise ImportFailed(stage, 'incomplete', 'the package lacks required files: ' +
                                   ', '.join(f'{name} ({state})' for name, state in missing))
            extracted = sfo_values(staging)
            if extracted.get('TITLE_ID') != title_id or extracted.get('CATEGORY') != info.get('category'):
                raise ImportFailed(stage, 'sfo-mismatch', 'the extracted param.sfo does not match the package')
            log('verify: ok')
            stage = 'prepare'
            _check(cancel, stage)
            if progress:
                progress(stage, 0, 1, '')
            view = None
            try:
                game = staging
                if kind == 'update':
                    import game_update
                    view = game_update.create_view(base_dir, staging, scratch)
                    game = view
                failed = prepare_game(game, scratch, log)
            except ValueError as error:
                failed = ('game_update.py', str(error))
            finally:
                if view is not None:
                    import game_update
                    game_update.remove_view(view)
                shutil.rmtree(scratch, ignore_errors=True)
            if failed:
                raise ImportFailed(stage, 'prepare', f'{failed[0]}: {failed[1]}')
            stage = 'activate'
            _check(cancel, stage)
            final.parent.mkdir(parents=True, exist_ok=True)
            previous = None
            if final.exists():
                previous = root / f'.previous-{title_id}-{kind}-{token}'
                os.replace(final, previous)
            os.replace(staging, final)
            try:
                if activate:
                    activate(kind, final)
            except BaseException as error:
                os.replace(final, staging)
                if previous is not None:
                    os.replace(previous, final)
                log(f'activate: refused ({error!r}); previous installation kept')
                if isinstance(error, ImportFailed):
                    raise
                raise ImportFailed(stage, 'activate', f'could not record the new game folder: {error}') from error
            if previous is not None:
                shutil.rmtree(previous, ignore_errors=True)
            log(f'activate: {kind} {title_id} {info.get("app_ver")} -> {final}')
            if progress:
                progress('done', 1, 1, str(final))
            return dict(kind=kind, path=str(final), title_id=title_id, app_ver=info.get('app_ver', ''),
                        title=info.get('title', ''))
        except ImportFailed as error:
            if not isinstance(error, Cancelled):
                log(f'{error.stage}: {error.code}: {error}')
            else:
                log(f'{error.stage}: cancelled')
            raise
        except ps4_pkg.PkgError as error:
            log(f'{stage}: {error.code}: {error}')
            raise ImportFailed(stage, error.code, str(error)) from error
        except OSError as error:
            log(f'{stage}: os error: {error}')
            raise ImportFailed(stage, 'os-error', str(error)) from error
        finally:
            shutil.rmtree(staging, ignore_errors=True)
            shutil.rmtree(scratch, ignore_errors=True)


def run_in_thread(target, *args, **kwargs):
    """A daemon thread running target(*args, **kwargs); its result or error in .result/.error."""
    holder = threading.Thread(daemon=True, target=lambda: _store(holder, target, args, kwargs))
    holder.result = holder.error = None
    holder.start()
    return holder


def _store(holder, target, args, kwargs):
    try:
        holder.result = target(*args, **kwargs)
    except BaseException as error:  # noqa: BLE001 (handed to the caller's thread)
        holder.error = error


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    inspect = sub.add_parser('inspect')
    inspect.add_argument('pkg')
    inspect.add_argument('--base')
    put = sub.add_parser('install')
    put.add_argument('pkg')
    put.add_argument('--data', required=True)
    put.add_argument('--base')
    args = parser.parse_args(argv)
    try:
        if args.command == 'inspect':
            chosen = plan(args.pkg, args.base)
            print(json.dumps(dict(chosen.info, accepted=chosen.accepted, code=chosen.code, reason=chosen.reason),
                             indent=2, ensure_ascii=False))
            return 0 if chosen.accepted else 3

        def show(stage, done, total, detail):
            print(f'\r{stage}: {done * 100 // max(total, 1):3d}% {detail[-60:]:<60}', end='', flush=True)
        result = install(args.pkg, args.data, base_dir=args.base, progress=show)
        print('\n' + json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except ImportFailed as error:
        print(f'\n{error.stage}: {error.code}: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
