"""PS4 package import (scripts/ps4_pkg.py, scripts/pkg_import.py and the launcher's button code)
with synthetic packages only: no game data, no keys."""
import json
import os
from pathlib import Path
import shutil
import struct
import sys
import tempfile
import threading
import unittest
from unittest import mock

from paths import ROOT
sys.path.insert(0, str(ROOT / 'launcher'))
import pkg_import  # noqa: E402
import ps4_pkg  # noqa: E402
import spartanport_launcher_win as launcher  # noqa: E402
import synthetic_pkg as S  # noqa: E402


def write_tree(folder, tree, sfo=None):
    for name, data in tree.items():
        path = Path(folder) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    if sfo is not None:
        (Path(folder) / 'sce_sys').mkdir(parents=True, exist_ok=True)
        (Path(folder) / 'sce_sys/param.sfo').write_bytes(sfo)


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def read_all(self, path):
        with ps4_pkg.Package(path) as package:
            files, _folders = package.game_files()
            return package, {f.path: f.reader.read(0, f.size) for f in files}

    def test_every_pfs_layout_reads_back_byte_for_byte(self):
        tree = S.game_tree(big=150000)
        for inner in (True, False):
            for signed in (False, True):
                for wide in (False, True):
                    with self.subTest(inner=inner, signed=signed, wide=wide):
                        path = self.tmp / f'{inner}{signed}{wide}.pkg'
                        S.build_pkg(path, tree, inner=inner, signed=signed, wide=wide)
                        package, files = self.read_all(path)
                        self.assertEqual(files, tree)
                        self.assertEqual(package.kind, 'base')
                        self.assertEqual(package.title_id, 'CUSA01623')

    def test_double_indirect_blocks(self):
        # Signed 64-bit pointers: 102 per 4 KiB block, so 600 KB needs the double indirect level.
        tree = {'eboot.bin': S.eboot(), 'big.bin': os.urandom(600000)}
        path = self.tmp / 'double.pkg'
        S.build_pkg(path, tree, inner=False, signed=True, wide=True)
        _package, files = self.read_all(path)
        self.assertEqual(files, tree)

    def test_system_files_come_from_the_entry_table_and_skip_encrypted_entries(self):
        path = self.tmp / 'g.pkg'
        S.build_pkg(path)
        with ps4_pkg.Package(path) as package:
            names = [f.path for f in package.system_files()]
        self.assertIn('sce_sys/param.sfo', names)
        self.assertIn('sce_sys/trophy/trophy00.trp', names)
        self.assertNotIn('sce_sys/license.dat', names)

    def test_header_fields_and_kinds(self):
        for category, kind in (('gd', 'base'), ('gp', 'update'), ('ac', 'dlc')):
            path = self.tmp / f'{category}.pkg'
            S.build_pkg(path, title_id='CUSA01715', category=category, app_ver='01.02')
            info = ps4_pkg.inspect(path)
            self.assertEqual((info['kind'], info['title_id'], info['app_ver']), (kind, 'CUSA01715', '01.02'))
            self.assertEqual(info['content_id'], 'UP9000-CUSA01715_00-SYNTHETIC0000000')

    def test_ps3_package_is_named(self):
        path = self.tmp / 'ps3.pkg'
        S.build_pkg(path, magic=0x7F504B47)
        with self.assertRaises(ps4_pkg.PkgError) as caught:
            ps4_pkg.inspect(path)
        self.assertEqual(caught.exception.code, 'ps3')

    def test_garbage_and_truncated_files(self):
        garbage = self.tmp / 'garbage.pkg'
        garbage.write_bytes(os.urandom(5000))
        with self.assertRaises(ps4_pkg.PkgError) as caught:
            ps4_pkg.inspect(garbage)
        self.assertEqual(caught.exception.code, 'not-pkg')
        path = self.tmp / 'full.pkg'
        size = S.build_pkg(path)
        for cut in (100, 0x1800, size // 2, size - 100):
            with self.subTest(cut=cut):
                truncated = self.tmp / f'cut{cut}.pkg'
                truncated.write_bytes(path.read_bytes()[:cut])
                with self.assertRaises(ps4_pkg.PkgError) as caught:
                    ps4_pkg.inspect(truncated)
                self.assertEqual(caught.exception.code, 'truncated')

    def test_encrypted_pfs_is_identified_but_not_opened(self):
        path = self.tmp / 'enc.pkg'
        S.build_pkg(path, encrypted=True)
        info = ps4_pkg.inspect(path)
        self.assertEqual(info['title_id'], 'CUSA01623')
        self.assertEqual(info['pfs_error']['code'], 'encrypted')

    def test_unsafe_names_are_refused(self):
        path = self.tmp / 'evil.pkg'
        S.build_pkg(path, {'eboot.bin': S.eboot(), 'evil': b'x'}, inner=False)
        data = path.read_bytes()
        self.assertEqual(data.count(b'evil'), 1)
        path.write_bytes(data.replace(b'evil', b'a/..'))
        with ps4_pkg.Package(path) as package, self.assertRaises(ps4_pkg.PkgError) as caught:
            package.game_files()
        self.assertEqual(caught.exception.code, 'unsafe-path')


class ImportTests(unittest.TestCase):
    """The launcher's import_game_package: the code the Import PS4 PKG button runs."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.data = self.tmp / 'home'
        (self.data / 'user/savedata').mkdir(parents=True)
        self.save = self.data / 'user/savedata/SAVEDATA'
        self.save.write_bytes(b'player save')
        self.config = self.data / 'settings.json'
        self.ini = self.data / 'spartanport.ini'
        self.ini.write_text('render_resolution=1920x1080\n', encoding='utf-8')
        self.config.write_text(json.dumps({'game_dir': '', 'ui_language': 'pt'}), encoding='utf-8')
        for patcher in (mock.patch.object(launcher, 'DATA_DIR', self.data),
                        mock.patch.object(launcher, 'CONFIG_FILE', self.config),
                        mock.patch.dict(os.environ, {'SPARTAN_CONFIG': str(self.ini)})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def settings(self):
        return launcher.load_app_settings(self.config)

    def import_pkg(self, path, **kwargs):
        return launcher.import_game_package(path, self.settings(), config_file=self.config, **kwargs)

    def assert_unchanged(self, settings_before, ini_before):
        self.assertEqual(self.config.read_text(encoding='utf-8'), settings_before)
        self.assertEqual(self.ini.read_text(encoding='utf-8'), ini_before)
        self.assertEqual(self.save.read_bytes(), b'player save')
        leftovers = [p.name for p in (self.data / 'games').iterdir() if p.name.startswith('.')] \
            if (self.data / 'games').is_dir() else []
        self.assertEqual(leftovers, [])

    def test_successful_import_survives_a_restart(self):
        tree = S.game_tree(big=250000)
        path = self.tmp / 'GOW3.pkg'
        S.build_pkg(path, tree)
        steps = []
        result = self.import_pkg(path, progress=lambda stage, done, total, _d: steps.append(stage))
        game = self.data / 'games/CUSA01623/base'
        self.assertEqual(Path(result['path']), game)
        self.assertEqual([s for s in dict.fromkeys(steps)], ['extract', 'verify', 'prepare', 'done'])
        for name, data in tree.items():
            self.assertEqual((game / name).read_bytes(), data)
        self.assertEqual(launcher.load_sfo(game / 'sce_sys/param.sfo')['TITLE_ID'], 'CUSA01623')
        # A new launcher process reads the same files: no PKG to choose again.
        reopened = self.settings()
        self.assertEqual(reopened['game_dir'], str(game))
        self.assertEqual(reopened['ui_language'], 'pt')
        self.assertIn(f'game_dir={game}', self.ini.read_text(encoding='utf-8').splitlines())
        self.assertIn('render_resolution=1920x1080', self.ini.read_text(encoding='utf-8'))
        self.assertTrue(launcher.ready_to_play(reopened['game_dir'], reopened['update_dir']))
        self.assertEqual(self.save.read_bytes(), b'player save')
        self.assertIn('activate: base CUSA01623', (self.data / 'logs/pkg_import.log').read_text())

    def test_reference_regions(self):
        for title_id in pkg_import.REFERENCE_TITLES + ('CUSA01740',):
            with self.subTest(title_id=title_id):
                path = self.tmp / f'{title_id}.pkg'
                S.build_pkg(path, title_id=title_id)
                result = self.import_pkg(path)
                self.assertEqual(result['title_id'], title_id)

    def test_refused_packages_change_nothing(self):
        S.build_pkg(self.tmp / 'ok.pkg')
        self.import_pkg(self.tmp / 'ok.pkg')
        before = self.config.read_text(encoding='utf-8'), self.ini.read_text(encoding='utf-8')
        installed = sorted(p.relative_to(self.data).as_posix() for p in (self.data / 'games').rglob('*'))
        garbage = self.tmp / 'garbage.pkg'
        garbage.write_bytes(os.urandom(4096))
        truncated = self.tmp / 'truncated.pkg'
        truncated.write_bytes((self.tmp / 'ok.pkg').read_bytes()[:20000])
        cases = {'ps3': dict(magic=0x7F504B47), 'other-title': dict(title_id='CUSA99999'),
                 'encrypted': dict(encrypted=True), 'dlc': dict(category='ac')}
        paths = {code: self.tmp / f'{code}.pkg' for code in cases}
        for code, options in cases.items():
            S.build_pkg(paths[code], **options)
        paths.update({'not-pkg': garbage, 'truncated': truncated})
        for code, path in paths.items():
            with self.subTest(code=code):
                with self.assertRaises(pkg_import.ImportFailed) as caught:
                    self.import_pkg(path)
                self.assertEqual((caught.exception.stage, caught.exception.code), ('read', code))
                self.assert_unchanged(*before)
                self.assertEqual(installed, sorted(p.relative_to(self.data).as_posix()
                                                   for p in (self.data / 'games').rglob('*')))

    def test_executable_the_runtime_cannot_prepare(self):
        """A package that opens but whose eboot.bin has an encrypted SELF segment stops at prepare."""
        S.build_pkg(self.tmp / 'ok.pkg')
        self.import_pkg(self.tmp / 'ok.pkg')
        before = self.config.read_text(encoding='utf-8'), self.ini.read_text(encoding='utf-8')
        eboot = bytearray(S.eboot())
        struct.pack_into('<Q', eboot, 32, 0x800 | 2)      # segment flags: encrypted
        tree = dict(S.game_tree(), **{'eboot.bin': bytes(eboot)})
        S.build_pkg(self.tmp / 'retail.pkg', tree)
        with self.assertRaises(pkg_import.ImportFailed) as caught:
            self.import_pkg(self.tmp / 'retail.pkg')
        self.assertEqual(caught.exception.stage, 'prepare')
        self.assertIn('prepare.py', str(caught.exception))
        self.assert_unchanged(*before)
        self.assertEqual((self.data / 'games/CUSA01623/base/eboot.bin').read_bytes(), S.eboot())

    def test_incomplete_dump_stops_at_verify(self):
        tree = S.game_tree()
        del tree['sce_module/libSceFios2.prx']
        S.build_pkg(self.tmp / 'incomplete.pkg', tree)
        before = self.config.read_text(encoding='utf-8'), self.ini.read_text(encoding='utf-8')
        with self.assertRaises(pkg_import.ImportFailed) as caught:
            self.import_pkg(self.tmp / 'incomplete.pkg')
        self.assertEqual(caught.exception.stage, 'verify')
        self.assertIn('libSceFios2.prx', str(caught.exception))
        self.assert_unchanged(*before)

    def test_not_enough_space(self):
        S.build_pkg(self.tmp / 'g.pkg')
        before = self.config.read_text(encoding='utf-8'), self.ini.read_text(encoding='utf-8')
        with mock.patch.object(pkg_import.shutil, 'disk_usage', return_value=shutil._ntuple_diskusage(1, 1, 1)):
            with self.assertRaises(pkg_import.ImportFailed) as caught:
                self.import_pkg(self.tmp / 'g.pkg')
        self.assertEqual((caught.exception.stage, caught.exception.code), ('space', 'no-space'))
        self.assert_unchanged(*before)

    def test_cancel_then_retry(self):
        path = self.tmp / 'g.pkg'
        S.build_pkg(path, S.game_tree(big=9 * 1024 * 1024))   # several 4 MiB pieces
        before = self.config.read_text(encoding='utf-8'), self.ini.read_text(encoding='utf-8')
        cancel = threading.Event()

        def progress(stage, done, total, _detail):
            if stage == 'extract' and done >= 4 * 1024 * 1024:
                cancel.set()
        with self.assertRaises(pkg_import.Cancelled) as caught:
            self.import_pkg(path, progress=progress, cancel=cancel)
        self.assertEqual(caught.exception.stage, 'extract')
        self.assert_unchanged(*before)
        self.assertFalse((self.data / 'games/CUSA01623/base').exists())
        result = self.import_pkg(path)
        self.assertEqual(self.settings()['game_dir'], result['path'])

    def test_interrupted_run_is_cleaned_and_a_moved_folder_restored(self):
        S.build_pkg(self.tmp / 'g.pkg')
        first = self.import_pkg(self.tmp / 'g.pkg')
        games = self.data / 'games'
        # A run killed mid-activation: the installed folder moved aside, a staging folder left.
        os.replace(first['path'], games / '.previous-CUSA01623-base-deadbeef')
        (games / '.staging-CUSA01623-base-cafebabe/sce_sys').mkdir(parents=True)
        (games / '.import.lock').write_text('999999999')   # a dead process
        pkg_import.recover(games)
        self.assertTrue((games / 'CUSA01623/base/eboot.bin').is_file())
        self.assertEqual([p.name for p in games.iterdir() if p.name.startswith('.') and p.name != '.import.lock'], [])
        self.import_pkg(self.tmp / 'g.pkg')   # the stale lock does not block a new import
        self.assertFalse((games / '.import.lock').exists())

    def test_reimport_replaces_the_folder_only_after_validation(self):
        S.build_pkg(self.tmp / 'v1.pkg', app_ver='01.00')
        self.import_pkg(self.tmp / 'v1.pkg')
        S.build_pkg(self.tmp / 'v2.pkg', S.game_tree(extra={'dvdroot_ps4/new.txt': b'v2'}), app_ver='01.02')
        with mock.patch.object(launcher, 'persist_game_folders', side_effect=OSError('read-only')):
            with self.assertRaises(pkg_import.ImportFailed) as caught:
                self.import_pkg(self.tmp / 'v2.pkg')
        self.assertEqual(caught.exception.stage, 'activate')
        game = self.data / 'games/CUSA01623/base'
        self.assertFalse((game / 'dvdroot_ps4/new.txt').exists())       # the previous folder is back
        self.import_pkg(self.tmp / 'v2.pkg')
        self.assertEqual((game / 'dvdroot_ps4/new.txt').read_bytes(), b'v2')

    def test_update_goes_over_the_installed_base_game(self):
        S.build_pkg(self.tmp / 'update.pkg', category='gp', app_ver='01.02')
        with self.assertRaises(pkg_import.ImportFailed) as caught:
            self.import_pkg(self.tmp / 'update.pkg')
        self.assertEqual(caught.exception.code, 'no-base')
        S.build_pkg(self.tmp / 'base.pkg')
        base = self.import_pkg(self.tmp / 'base.pkg')
        S.build_pkg(self.tmp / 'other-update.pkg', title_id='CUSA01715', category='gp')
        with self.assertRaises(pkg_import.ImportFailed) as caught:
            self.import_pkg(self.tmp / 'other-update.pkg')
        self.assertEqual(caught.exception.code, 'base-mismatch')
        update = self.import_pkg(self.tmp / 'update.pkg')
        settings = self.settings()
        self.assertEqual((settings['game_dir'], settings['update_dir']), (base['path'], update['path']))
        self.assertIn(f'update_dir={update["path"]}', self.ini.read_text(encoding='utf-8'))
        self.assertTrue(launcher.ready_to_play(settings['game_dir'], settings['update_dir']))
        env = launcher.game_environment(settings)
        self.assertEqual(env['SPARTAN_PATCH_DIR'], update['path'])
        # A base game of another title drops the update that no longer matches it.
        S.build_pkg(self.tmp / 'eu.pkg', title_id='CUSA01715')
        self.import_pkg(self.tmp / 'eu.pkg')
        self.assertEqual(self.settings()['update_dir'], '')

    def test_folder_flow_is_unchanged(self):
        """The extracted-folder flow: a dump chosen as the game folder, no package involved."""
        folder = self.tmp / 'CUSA01623'
        write_tree(folder, S.game_tree(), S.game_sfo())
        self.assertTrue(launcher.ready_to_play(str(folder)))
        self.assertEqual(launcher.game_info(folder), ('Synthetic Title', '01.00'))
        missing = launcher.missing_game_files(self.tmp / 'empty')
        self.assertEqual([name for name, _state in missing], [n for n, _c in launcher.REQUIRED_GAME_FILES])
        env = launcher.game_environment(dict(launcher.APP_DEFAULTS, game_dir=str(folder)))
        self.assertEqual(env['SPARTAN_GAME_DIR'], str(folder))
        self.assertNotIn('SPARTAN_PATCH_DIR', env)

    def test_picker_paths(self):
        path = self.tmp / 'x.pkg'
        path.write_bytes(b'data')
        self.assertEqual(launcher.readable_package(str(path)), str(path))
        self.assertIsNone(launcher.readable_package(str(self.tmp / 'missing.pkg')))
        self.assertIsNone(launcher.readable_package(''))


if __name__ == '__main__':
    unittest.main()
