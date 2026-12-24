import contextlib
import io
import json
import os
import stat
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import backup


def _build_tar_gz(path, entries):
    """Create a .tar.gz archive from (TarInfo, bytes | None) pairs."""
    with tarfile.open(path, 'w:gz') as archive:
        for info, payload in entries:
            stream = io.BytesIO(payload) if payload is not None else None
            archive.addfile(info, stream)


def _file_info(name, data):
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = 0o600
    return info, data


def _dir_info(name, size=0):
    info = tarfile.TarInfo(name)
    info.type = tarfile.DIRTYPE
    info.mode = 0o700
    info.size = size
    return info, None


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / 'source'
        self.source.mkdir()
        (self.source / 'nested').mkdir()
        (self.source / 'empty').mkdir()
        (self.source / 'café').mkdir()
        (self.source / 'nested' / 'hello.txt').write_text('important data\n', encoding='utf-8')
        (self.source / 'café' / 'résumé.txt').write_text('unicode ok\n', encoding='utf-8')
        (self.source / 'empty.txt').write_bytes(b'')
        (self.source / 'binary.bin').write_bytes(bytes(range(256)))

    def tearDown(self):
        self.temp.cleanup()

    def test_round_trip_including_empty_dir_empty_file_binary_and_unicode(self):
        archive = backup.create(self.source, self.root / 'archives')
        manifest = backup.verify(archive)
        self.assertEqual(len(manifest['files']), 4)

        listing = backup.list_contents(archive)
        self.assertEqual(
            [item['path'] for item in listing['files']],
            ['binary.bin', 'café/résumé.txt', 'empty.txt', 'nested/hello.txt'],
        )
        self.assertIn('empty', listing['directories'])

        restored = backup.restore(archive, self.root / 'restored')
        self.assertEqual((restored / 'binary.bin').read_bytes(), bytes(range(256)))
        self.assertEqual((restored / 'empty.txt').read_bytes(), b'')
        self.assertEqual(
            (restored / 'nested' / 'hello.txt').read_text(encoding='utf-8'),
            'important data\n',
        )
        self.assertEqual(
            (restored / 'café' / 'résumé.txt').read_text(encoding='utf-8'),
            'unicode ok\n',
        )
        self.assertTrue((restored / 'empty').is_dir())

    def test_private_permissions_enforced_under_permissive_umask(self):
        previous_umask = os.umask(0o022)
        try:
            dest = self.root / 'private_archives'
            archive = backup.create(self.source, dest)
            self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)

            restored = backup.restore(archive, self.root / 'restored_parent' / 'tree')
            self.assertEqual(stat.S_IMODE(restored.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((restored / 'nested').stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((restored / 'empty').stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((restored / 'binary.bin').stat().st_mode), 0o600)
            self.assertEqual(
                stat.S_IMODE((restored / 'nested' / 'hello.txt').stat().st_mode),
                0o600,
            )
        finally:
            os.umask(previous_umask)

    def test_refuses_overwrite_recursive_destination_and_invalid_targets(self):
        with self.assertRaises(ValueError):
            backup.create(self.source, self.source)
        with self.assertRaises(ValueError):
            backup.create(self.source, self.source / 'backup')
        with self.assertRaises(ValueError):
            backup.create(self.source / 'binary.bin', self.root / 'archives')

        dangling_dest = self.root / 'dangling_dest'
        dangling_dest.symlink_to(self.root / 'nonexistent_dest')
        with self.assertRaises(ValueError):
            backup.create(self.source, dangling_dest)

        archive = backup.create(self.source, self.root / 'archives')
        with self.assertRaises(ValueError):
            backup.restore(archive, self.source)

        existing_file = self.root / 'existing_file'
        existing_file.write_text('keep me', encoding='utf-8')
        with self.assertRaises(ValueError):
            backup.restore(archive, existing_file)

        dangling_target = self.root / 'dangling_target'
        dangling_target.symlink_to(self.root / 'nonexistent_target')
        with self.assertRaises(ValueError):
            backup.restore(archive, dangling_target)

    def test_symlinks_not_followed_for_files_directories_or_broken_links(self):
        outside_dir = self.root / 'outside'
        outside_dir.mkdir()
        (outside_dir / 'secret.txt').write_text('do not copy', encoding='utf-8')

        (self.source / 'file_link').symlink_to('/etc/passwd')
        (self.source / 'dir_link').symlink_to(outside_dir)
        (self.source / 'broken_link').symlink_to(self.root / 'missing_target')

        with self.assertLogs(backup.LOG, level='WARNING'):
            archive = backup.create(self.source, self.root / 'archives')
        manifest = backup.verify(archive)
        self.assertNotIn('file_link', manifest['files'])
        self.assertNotIn('broken_link', manifest['files'])
        self.assertNotIn('dir_link', manifest['directories'])
        self.assertNotIn('dir_link/secret.txt', manifest['files'])

    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'FIFOs require POSIX mkfifo')
    def test_non_regular_file_rejected(self):
        os.mkfifo(self.source / 'pipe')
        dest = self.root / 'archives'
        with self.assertRaisesRegex(ValueError, 'regular files'):
            backup.create(self.source, dest)
        self.assertEqual(list(dest.glob('.backup-*')), [])

        good = backup.create(self._make_clean_source(), dest)
        self.assertTrue(good.exists())

        fifo_archive = self.root / 'fifo.tar.gz'
        os.mkfifo(fifo_archive)
        with self.assertRaisesRegex(ValueError, 'regular file'):
            backup.verify(fifo_archive)

    def _make_clean_source(self):
        clean = self.root / 'clean_source'
        clean.mkdir()
        (clean / 'ok.txt').write_text('ok\n', encoding='utf-8')
        return clean

    def test_checksum_corruption_rejected_without_leaving_restore_artifacts(self):
        good = backup.create(self.source, self.root / 'archives')
        bad = self.root / 'bad.tar.gz'
        with tarfile.open(good) as src, tarfile.open(bad, 'w:gz') as dst:
            for member in src.getmembers():
                stream = src.extractfile(member) if member.isfile() else None
                if member.name == 'data/binary.bin':
                    stream = io.BytesIO(b'x' * member.size)
                dst.addfile(member, stream)

        restore_parent = self.root / 'fresh_parent'
        for fn in (
            lambda: backup.verify(bad),
            lambda: backup.list_contents(bad),
            lambda: backup.restore(bad, restore_parent / 'restored'),
        ):
            with self.assertRaisesRegex(ValueError, 'Checksum'):
                fn()
        self.assertFalse(restore_parent.exists())

    def test_truncated_gzip_rejected_cleanly(self):
        good = backup.create(self.source, self.root / 'archives')
        raw = good.read_bytes()
        truncated = self.root / 'truncated.tar.gz'
        truncated.write_bytes(raw[: max(1, len(raw) // 3)])
        with self.assertRaises((OSError, EOFError, tarfile.TarError)):
            backup.verify(truncated)

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            exit_code = backup.main(['verify', str(truncated)])
        self.assertEqual(exit_code, 1)
        self.assertIn('verify failed:', stderr.getvalue())

    def test_path_traversal_and_unsafe_archive_entries_rejected(self):
        unsafe_names = [
            '../escape',
            '/etc/passwd',
            './escape',
            'a//b',
            'a\\b',
            '.',
            '',
        ]
        for bad_name in unsafe_names:
            path = self.root / 'evil.tar.gz'
            _build_tar_gz(path, [_file_info(bad_name, b'x')])
            with self.assertRaisesRegex(ValueError, 'Unsafe'):
                backup.restore(path, self.root / 'restored')
            self.assertFalse((self.root / 'escape').exists())

        with self.assertRaisesRegex(ValueError, 'Unsafe'):
            backup.safe_name('a\x00b')
        null_manifest = json.dumps(
            {'version': 1, 'files': {}, 'directories': ['a\x00b']}
        ).encode('utf-8')
        null_path = self.root / 'null-manifest.tar.gz'
        _build_tar_gz(null_path, [_file_info('manifest.json', null_manifest)])
        with self.assertRaisesRegex(ValueError, 'Unsafe'):
            backup.verify(null_path)

        # Symlink, hardlink, and FIFO tar members must be rejected.
        for member_type, linkname in (
            (tarfile.SYMTYPE, '/etc/passwd'),
            (tarfile.LNKTYPE, 'manifest.json'),
            (tarfile.FIFOTYPE, ''),
        ):
            path = self.root / 'special.tar.gz'
            info = tarfile.TarInfo('data/special')
            info.type = member_type
            info.linkname = linkname
            _build_tar_gz(path, [(info, None)])
            with self.assertRaisesRegex(ValueError, 'unsupported'):
                backup.verify(path)

        # Duplicate and unlisted entries must be rejected.
        manifest_bytes = json.dumps({'version': 1, 'files': {}, 'directories': []}).encode()
        dup_path = self.root / 'dup.tar.gz'
        _build_tar_gz(
            dup_path,
            [
                _file_info('manifest.json', manifest_bytes),
                _file_info('manifest.json', manifest_bytes),
            ],
        )
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            backup.verify(dup_path)

        unlisted_path = self.root / 'unlisted.tar.gz'
        _build_tar_gz(
            unlisted_path,
            [_file_info('manifest.json', manifest_bytes), _file_info('data/extra.txt', b'hi')],
        )
        with self.assertRaisesRegex(ValueError, 'unlisted'):
            backup.verify(unlisted_path)

        # Non-zero directory member size must be rejected.
        bad_dir = self.root / 'bad-dir.tar.gz'
        _build_tar_gz(
            bad_dir,
            [_file_info('manifest.json', manifest_bytes), _dir_info('data/sub', size=5)],
        )
        with self.assertRaisesRegex(ValueError, 'Invalid archive entry size'):
            backup.verify(bad_dir)

    def test_malformed_manifests_and_hierarchy_conflicts_rejected(self):
        long_zero = b'0' * 64
        bad_payloads = [
            b'[]',
            b'null',
            b'{"version": true, "files": {}, "directories": []}',
            b'{"version": 2, "files": {}, "directories": []}',
            b'{"version": 1, "files": [], "directories": []}',
            b'{"version": 1, "files": {}, "directories": [123]}',
            b'{"version": 1, "files": {"a": "bad"}, "directories": []}',
            (
                b'{"version": 1, "files": {"a": {"size": true, "sha256": "'
                + long_zero
                + b'"}}, "directories": []}'
            ),
            b'{"version": 1, "files": {"a": {"size": 0, "sha256": "INVALID"}}, "directories": []}',
        ]
        for idx, payload in enumerate(bad_payloads):
            path = self.root / f'bad-manifest-{idx}.tar.gz'
            _build_tar_gz(path, [_file_info('manifest.json', payload)])
            with self.assertRaisesRegex(ValueError, 'Unsupported manifest'):
                backup.verify(path)

        # Missing manifest
        no_manifest = self.root / 'no-manifest.tar.gz'
        _build_tar_gz(no_manifest, [_file_info('data/a.txt', b'hi')])
        with self.assertRaisesRegex(ValueError, 'manifest'):
            backup.verify(no_manifest)

        # Conflicting hierarchy: "a" as a file and "a/b" as a file inside it.
        sha_x = backup.digest(io.BytesIO(b'x'))
        conflict_manifest = json.dumps(
            {
                'version': 1,
                'files': {
                    'a': {'size': 1, 'sha256': sha_x},
                    'a/b': {'size': 1, 'sha256': sha_x},
                },
                'directories': [],
            }
        ).encode('utf-8')
        conflict_path = self.root / 'conflict.tar.gz'
        _build_tar_gz(
            conflict_path,
            [
                _file_info('manifest.json', conflict_manifest),
                _file_info('data/a', b'x'),
                _file_info('data/a/b', b'x'),
            ],
        )
        with self.assertRaisesRegex(ValueError, 'Conflicting'):
            backup.restore(conflict_path, self.root / 'restored_conflict')

    def test_expansion_and_entry_limits_and_invalid_bounds(self):
        dest = self.root / 'archives'
        with self.assertRaisesRegex(ValueError, 'limit'):
            backup.create(self.source, dest, max_bytes=10)
        self.assertEqual(list(dest.glob('.backup-*')), [])

        archive = backup.create(self.source, dest)
        with self.assertRaisesRegex(ValueError, 'limit'):
            backup.verify(archive, max_bytes=1)

        for bad_limit in (0, -1, True, float('nan'), float('inf')):
            with self.assertRaises(ValueError):
                backup.verify(archive, max_bytes=bad_limit)

        with mock.patch.object(backup, 'MAX_ENTRIES', 2):
            with self.assertRaisesRegex(ValueError, 'limit'):
                backup.create(self.source, dest)
            with self.assertRaisesRegex(ValueError, 'limit'):
                backup.verify(archive)

    def test_unsafe_directory_name_rejected_during_create(self):
        (self.source / 'bad\\dir').mkdir()
        dest = self.root / 'archives'
        with self.assertRaisesRegex(ValueError, 'Unsafe'):
            backup.create(self.source, dest)
        self.assertEqual(list(dest.glob('.backup-*')), [])

    def test_source_mutated_during_backup_detected(self):
        clean = self._make_clean_source()
        target_file = clean / 'ok.txt'
        dest = self.root / 'archives'
        real_digest = backup.digest

        def mutating_digest(stream):
            value = real_digest(stream)
            target_file.write_text('modified mid-backup\n', encoding='utf-8')
            return value

        with (
            mock.patch.object(backup, 'digest', side_effect=mutating_digest),
            self.assertRaisesRegex(ValueError, 'changed during backup'),
        ):
            backup.create(clean, dest)
        self.assertEqual(list(dest.glob('.backup-*')), [])
        self.assertEqual(list(dest.glob('backup-*.tar.gz')), [])

    def test_cli_end_to_end_log_file_and_exit_codes(self):
        dest = self.root / 'cli_archives'
        log_file = self.root / 'backup.log'
        stdout = io.StringIO()
        stderr = io.StringIO()

        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = backup.main(
                ['--log-file', str(log_file), 'create', str(self.source), str(dest)]
            )
        self.assertEqual(code, 0)
        archive_path = Path(stdout.getvalue().strip())
        self.assertTrue(archive_path.is_file())
        self.assertEqual(stat.S_IMODE(log_file.stat().st_mode), 0o600)

        list_out = io.StringIO()
        with contextlib.redirect_stdout(list_out), contextlib.redirect_stderr(stderr):
            code = backup.main(['--log-file', str(log_file), 'list', str(archive_path)])
        self.assertEqual(code, 0)
        parsed_listing = json.loads(list_out.getvalue())
        self.assertEqual(len(parsed_listing['files']), 4)

        log_text = log_file.read_text(encoding='utf-8')
        self.assertIn('Backup created:', log_text)
        self.assertIn('Verified:', log_text)

        restored_dir = self.root / 'cli_restored'
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(
                backup.main(['restore', str(archive_path), str(restored_dir)]),
                0,
            )
        self.assertTrue((restored_dir / 'binary.bin').is_file())

        # Symlink log file must be rejected cleanly.
        symlink_log = self.root / 'evil.log'
        symlink_log.symlink_to(self.root / 'real.log')
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(
                backup.main(['--log-file', str(symlink_log), 'verify', str(archive_path)]),
                1,
            )

        # Invalid --max-gib returns exit code 2.
        for bad_gib in ('0', '-2', 'nan', 'inf', 'abc'):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
                backup.main(['verify', str(archive_path), '--max-gib', bad_gib])
            self.assertEqual(ctx.exception.code, 2)

        # In-process smoke check for --help and --version exit codes.
        for args in (
            ['--help'],
            ['--version'],
            ['create', '--help'],
            ['verify', '--help'],
            ['list', '--help'],
            ['restore', '--help'],
        ):
            help_out = io.StringIO()
            with contextlib.redirect_stdout(help_out), self.assertRaises(SystemExit) as ctx:
                backup.main(args)
            self.assertEqual(ctx.exception.code, 0)
            self.assertTrue(help_out.getvalue().strip())

    def test_restore_detects_archive_tampering_during_extraction(self):
        archive = backup.create(self.source, self.root / 'archives')
        target = self.root / 'tampered_restore'
        with (
            mock.patch.object(backup, '_copy_and_digest', return_value=('0' * 64, 1)),
            self.assertRaisesRegex(ValueError, 'changed during restore'),
        ):
            backup.restore(archive, target)
        self.assertFalse(target.exists())
        self.assertEqual(list(self.root.glob('.restore-*')), [])

    def test_restore_enforces_private_mode_when_manifest_omits_parent_dirs(self):
        payload = b'deep file'
        sha_payload = backup.digest(io.BytesIO(payload))
        manifest = json.dumps(
            {
                'version': 1,
                'files': {'deep/sub/file.txt': {'size': len(payload), 'sha256': sha_payload}},
                'directories': [],
            }
        ).encode('utf-8')
        archive = self.root / 'no-dirs.tar.gz'
        _build_tar_gz(
            archive,
            [_file_info('manifest.json', manifest), _file_info('data/deep/sub/file.txt', payload)],
        )
        previous_umask = os.umask(0o022)
        try:
            restored = backup.restore(archive, self.root / 'restored_deep')
            self.assertEqual(stat.S_IMODE((restored / 'deep').stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((restored / 'deep' / 'sub').stat().st_mode), 0o700)
            self.assertEqual(
                stat.S_IMODE((restored / 'deep' / 'sub' / 'file.txt').stat().st_mode), 0o600
            )
        finally:
            os.umask(previous_umask)

    def test_signal_cleanup_on_keyboard_interrupt_and_sigterm(self):
        dest = self.root / 'sig_archives'
        stderr = io.StringIO()

        with (
            mock.patch.object(backup, 'digest', side_effect=KeyboardInterrupt),
            contextlib.redirect_stderr(stderr),
        ):
            code = backup.main(['create', str(self.source), str(dest)])
        self.assertEqual(code, 130)
        self.assertEqual(list(dest.glob('.backup-*')), [])

        archive = backup.create(self.source, dest)
        restore_target = self.root / 'sig_restored'
        with (
            mock.patch.object(
                backup, '_copy_and_digest', side_effect=backup._TerminationSignal(15)
            ),
            contextlib.redirect_stderr(stderr),
        ):
            code = backup.main(['restore', str(archive), str(restore_target)])
        self.assertEqual(code, 143)
        self.assertFalse(restore_target.exists())
        self.assertEqual(list(self.root.glob('.restore-*')), [])


if __name__ == '__main__':
    unittest.main()
