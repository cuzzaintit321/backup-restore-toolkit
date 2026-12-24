"""Create, verify, and restore file backups with SHA-256 manifests."""

import argparse
import hashlib
import io
import json
import logging
import math
import os
import re
import shutil
import signal
import stat
import tarfile
import tempfile
import threading
import uuid
import zlib
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

VERSION = '1.1.0'
LOG = logging.getLogger('backup')
CHUNK_SIZE = 1024 * 1024
MAX_MANIFEST = 16 * 1024 * 1024
MAX_ENTRIES = 100_000
DEFAULT_MAX_BYTES = 10 * 1024**3
SHA256_RE = re.compile(r'[0-9a-f]{64}')


class _TerminationSignal(BaseException):
    """Raised when a termination signal requests abort and temporary cleanup."""

    def __init__(self, signum):
        super().__init__(signum)
        self.signum = signum


def _validate_max_bytes(max_bytes):
    if (
        isinstance(max_bytes, bool)
        or not isinstance(max_bytes, (int, float))
        or not math.isfinite(max_bytes)
        or max_bytes <= 0
    ):
        raise ValueError('Archive size limit must be a positive finite byte count')
    return max_bytes


def safe_name(name):
    """Validate an archive-relative POSIX path against traversal and unsafe tokens."""
    if not isinstance(name, str):
        raise ValueError('Archive path must be a string')
    if '\x00' in name or '\\' in name:
        raise ValueError(f'Unsafe archive path: {name!r}')
    path = PurePosixPath(name)
    if (
        not name
        or path.is_absolute()
        or '..' in path.parts
        or str(path) != name
        or name == '.'
    ):
        raise ValueError(f'Unsafe archive path: {name!r}')
    return path


def _digest_stream(stream):
    hasher = hashlib.sha256()
    total = 0
    for block in iter(lambda: stream.read(CHUNK_SIZE), b''):
        hasher.update(block)
        total += len(block)
    return hasher.hexdigest(), total


def digest(stream):
    """Compute the SHA-256 hex digest of a binary stream."""
    return _digest_stream(stream)[0]


def _copy_and_digest(src, dst):
    hasher = hashlib.sha256()
    total = 0
    for block in iter(lambda: src.read(CHUNK_SIZE), b''):
        hasher.update(block)
        dst.write(block)
        total += len(block)
    return hasher.hexdigest(), total


def _fsync_dir(directory):
    if not hasattr(os, 'O_DIRECTORY'):
        return
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _walk_source(source, onerror):
    if hasattr(os, 'fwalk'):
        yield from os.fwalk(source, follow_symlinks=False, onerror=onerror)
        return
    for parent, dirs, files in os.walk(source, followlinks=False, onerror=onerror):
        yield parent, dirs, files, None


def _is_symlink(path, name, dirfd):
    try:
        st = os.lstat(name, dir_fd=dirfd) if dirfd is not None else os.lstat(path)
        return stat.S_ISLNK(st.st_mode)
    except OSError:
        return False


def _open_archive(path):
    archive_path = Path(path)
    st = archive_path.stat()
    if not stat.S_ISREG(st.st_mode):
        raise ValueError('Archive path must be a regular file')
    return tarfile.open(archive_path, 'r:gz')


def _ensure_private_dir(root, rel_dir):
    current = root
    for part in PurePosixPath(rel_dir).parts:
        current = current / part
        if not current.exists():
            current.mkdir(mode=0o700)
            current.chmod(0o700)


def create(source, destination, max_bytes=DEFAULT_MAX_BYTES):
    """Create and verify a compressed tar archive with a SHA-256 manifest."""
    _validate_max_bytes(max_bytes)
    raw_destination = Path(os.path.abspath(destination))
    if raw_destination.is_symlink() and not Path(destination).exists():
        raise ValueError('Backup destination must not be a broken symlink')
    source, destination = Path(source).resolve(), Path(destination).resolve()
    if not source.is_dir():
        raise ValueError('Source must be a directory')
    if destination == source or source in destination.parents:
        raise ValueError('Backup destination must be outside the source tree')
    created_destination = not destination.exists()
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    if created_destination:
        destination.chmod(0o700)

    timestamp = datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')
    name = f'backup-{timestamp}-{uuid.uuid4().hex[:8]}.tar.gz'
    final = destination / name
    fd, temporary = tempfile.mkstemp(prefix='.backup-', dir=destination)
    os.close(fd)
    manifest = {
        'version': 1,
        'created_at': datetime.now(UTC).isoformat(),
        'files': {},
        'directories': [],
    }

    def walk_error(error):
        raise error

    open_flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    total_bytes = 0
    entry_count = 1  # Reserve one entry slot for manifest.json.

    try:
        with tarfile.open(temporary, 'w:gz') as archive:
            for parent, dirs, files, dirfd in _walk_source(source, walk_error):
                dirs.sort()
                files.sort()
                for directory in list(dirs):
                    path = Path(parent) / directory
                    if _is_symlink(path, directory, dirfd):
                        LOG.warning('Skipped symlink: %s', path.relative_to(source))
                        dirs.remove(directory)
                        continue
                    rel = path.relative_to(source).as_posix()
                    safe_name(rel)
                    entry_count += 1
                    if entry_count > MAX_ENTRIES:
                        raise ValueError('Archive exceeds configured size or entry limit')
                    manifest['directories'].append(rel)
                    info = tarfile.TarInfo('data/' + rel)
                    info.type, info.mode = tarfile.DIRTYPE, 0o700
                    archive.addfile(info)
                for filename in files:
                    path = Path(parent) / filename
                    # O_NOFOLLOW rejects a file replaced with a symlink between walk and open.
                    try:
                        handle = os.open(filename if dirfd is not None else path, open_flags,
                                         dir_fd=dirfd)
                    except OSError:
                        if _is_symlink(path, filename, dirfd):
                            LOG.warning('Skipped symlink: %s', path.relative_to(source))
                            continue
                        raise
                    try:
                        stream = os.fdopen(handle, 'rb')
                    except BaseException:
                        os.close(handle)
                        raise
                    with stream:
                        before = os.fstat(stream.fileno())
                        if not stat.S_ISREG(before.st_mode):
                            raise ValueError('Only regular files and directories are supported')
                        rel = path.relative_to(source).as_posix()
                        safe_name(rel)
                        total_bytes += before.st_size
                        entry_count += 1
                        if total_bytes > max_bytes or entry_count > MAX_ENTRIES:
                            raise ValueError('Archive exceeds configured size or entry limit')
                        checksum = digest(stream)
                        stream.seek(0)
                        info = tarfile.TarInfo('data/' + rel)
                        info.size, info.mode = before.st_size, 0o600
                        archive.addfile(info, stream)
                        after = os.fstat(stream.fileno())
                        before_meta = (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                        after_meta = (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                        if before_meta != after_meta:
                            raise ValueError(f'Source changed during backup: {rel}')
                        manifest['files'][rel] = {'sha256': checksum, 'size': before.st_size}
            data = json.dumps(manifest, indent=2).encode('utf-8')
            if len(data) > MAX_MANIFEST:
                raise ValueError('Missing or oversized manifest')
            if total_bytes + len(data) > max_bytes:
                raise ValueError('Archive exceeds configured size or entry limit')
            info = tarfile.TarInfo('manifest.json')
            info.size, info.mode = len(data), 0o600
            archive.addfile(info, io.BytesIO(data))
        # Verify written bytes before publishing the archive under its final name.
        verify(temporary, max_bytes=max_bytes)
        with open(temporary, 'rb') as stream:
            os.fsync(stream.fileno())
        os.link(temporary, final)
        _fsync_dir(destination)
        LOG.info('Backup created: %s (%d files)', final, len(manifest['files']))
        return final
    finally:
        Path(temporary).unlink(missing_ok=True)


def inspect_archive(archive, max_bytes=DEFAULT_MAX_BYTES):
    """Validate archive structure, bounds, manifest schema, and SHA-256 digests."""
    _validate_max_bytes(max_bytes)
    members = {}
    total = 0
    for member in archive:
        safe_name(member.name)
        if member.size < 0 or (member.isdir() and member.size != 0):
            raise ValueError('Invalid archive entry size')
        if member.name in members or not (member.isfile() or member.isdir()):
            raise ValueError('Duplicate path or unsupported archive entry')
        members[member.name] = member
        total += member.size
        if total > max_bytes or len(members) > MAX_ENTRIES:
            raise ValueError('Archive exceeds configured size or entry limit')
    manifest_member = members.get('manifest.json')
    if (
        manifest_member is None
        or not manifest_member.isfile()
        or manifest_member.size > MAX_MANIFEST
    ):
        raise ValueError('Missing or oversized manifest')
    with archive.extractfile(manifest_member) as stream:
        raw_manifest = stream.read(MAX_MANIFEST + 1)
    if len(raw_manifest) != manifest_member.size:
        raise ValueError('Truncated manifest entry')
    manifest = json.loads(raw_manifest.decode('utf-8'))
    if not isinstance(manifest, dict):
        raise ValueError('Unsupported manifest')
    version = manifest.get('version')
    if isinstance(version, bool) or version != 1:
        raise ValueError('Unsupported manifest')
    if (
        not isinstance(manifest.get('files'), dict)
        or not isinstance(manifest.get('directories'), list)
    ):
        raise ValueError('Unsupported manifest')

    expected = {'manifest.json'}
    dir_paths = set()
    for directory in manifest['directories']:
        if not isinstance(directory, str):
            raise ValueError('Unsupported manifest')
        rel_path = safe_name(directory)
        name = 'data/' + directory
        if name in expected or name not in members or not members[name].isdir():
            raise ValueError('Directory manifest mismatch')
        expected.add(name)
        dir_paths.add(rel_path)

    file_paths = set()
    for name, record in manifest['files'].items():
        if not isinstance(name, str) or not isinstance(record, dict):
            raise ValueError('Unsupported manifest')
        rel_path = safe_name(name)
        size = record.get('size')
        sha256 = record.get('sha256')
        if (
            isinstance(size, bool)
            or not isinstance(size, int)
            or size < 0
            or not isinstance(sha256, str)
            or not SHA256_RE.fullmatch(sha256)
        ):
            raise ValueError('Unsupported manifest')
        key = 'data/' + name
        member = members.get(key)
        if key in expected or member is None or not member.isfile() or member.size != size:
            raise ValueError('File manifest mismatch')
        with archive.extractfile(member) as stream:
            actual_digest, actual_size = _digest_stream(stream)
        if actual_size != size or actual_digest != sha256:
            raise ValueError(f'Checksum mismatch: {name}')
        expected.add(key)
        file_paths.add(rel_path)

    for rel_path in dir_paths | file_paths:
        for parent in rel_path.parents:
            if parent in file_paths:
                raise ValueError(f'Conflicting file and directory hierarchy: {parent}')

    if set(members) != expected:
        raise ValueError('Archive contains unlisted entries')
    return manifest, members


def verify(path, max_bytes=DEFAULT_MAX_BYTES):
    """Verify an archive's structure, limits, and SHA-256 file checksums."""
    with _open_archive(path) as archive:
        manifest, _ = inspect_archive(archive, max_bytes)
    LOG.info('Verified: %s (%d files)', path, len(manifest['files']))
    return manifest


def list_contents(path, max_bytes=DEFAULT_MAX_BYTES):
    """Return a verified manifest without extracting or modifying the archive."""
    manifest = verify(path, max_bytes=max_bytes)
    files = [
        {'path': name, 'bytes': record['size']}
        for name, record in sorted(manifest['files'].items())
    ]
    return {'files': files, 'directories': sorted(manifest['directories'])}


def restore(path, target, max_bytes=DEFAULT_MAX_BYTES):
    """Verify and atomically restore an archive into a brand-new target directory."""
    _validate_max_bytes(max_bytes)
    # Do not resolve the final path: a dangling symlink must count as existing.
    target = Path(os.path.abspath(target))
    if target.exists() or target.is_symlink():
        raise ValueError('Restore target must not already exist')
    with _open_archive(path) as archive:
        manifest, members = inspect_archive(archive, max_bytes)
        created_parent = not target.parent.exists()
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if created_parent:
            target.parent.chmod(0o700)
        stage = Path(tempfile.mkdtemp(prefix='.restore-', dir=target.parent))
        try:
            for directory in sorted(manifest['directories']):
                _ensure_private_dir(stage, directory)
            for name, record in manifest['files'].items():
                rel_parent = PurePosixPath(name).parent
                if rel_parent != PurePosixPath('.'):
                    _ensure_private_dir(stage, rel_parent)
                output = stage / name
                with archive.extractfile(members['data/' + name]) as src, output.open('xb') as dst:
                    actual_digest, actual_size = _copy_and_digest(src, dst)
                if actual_size != record['size'] or actual_digest != record['sha256']:
                    raise ValueError(f'Archive changed during restore: {name}')
                output.chmod(0o600)
            # This tool is intended for directories controlled by the current user.
            if target.exists() or target.is_symlink():
                raise ValueError('Restore target appeared while restoring')
            stage.rename(target)
            _fsync_dir(target.parent)
            LOG.info('Restore complete: %s', target)
            return target
        finally:
            if stage.exists():
                shutil.rmtree(stage)


def _positive_finite_gib(raw):
    try:
        value = float(raw)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f'Invalid GiB limit: {raw!r}') from error
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError('--max-gib must be a positive finite number')
    return value


def build_parser():
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version=f'%(prog)s {VERSION}')
    parser.add_argument('--log-file', help='Append logs to a private local file')
    commands = parser.add_subparsers(dest='action', required=True)

    create_parser = commands.add_parser(
        'create', help='Create and verify a compressed backup archive'
    )
    create_parser.add_argument('source', help='Source directory to back up')
    create_parser.add_argument('destination', help='Directory to receive the backup archive')
    create_parser.add_argument(
        '--max-gib',
        type=_positive_finite_gib,
        default=10.0,
        help='Maximum uncompressed archive payload in GiB (default: 10)',
    )

    for action, help_text in (
        ('verify', 'Verify archive integrity and SHA-256 manifest'),
        ('list', 'List verified archive entries as JSON without extracting'),
        ('restore', 'Verify and restore an archive into a new directory'),
    ):
        subparser = commands.add_parser(action, help=help_text)
        subparser.add_argument('archive', help='Path to a .tar.gz backup archive')
        if action == 'restore':
            subparser.add_argument('target', help='Non-existent directory path to restore into')
        subparser.add_argument(
            '--max-gib',
            type=_positive_finite_gib,
            default=10.0,
            help='Maximum uncompressed archive payload in GiB (default: 10)',
        )
    return parser


def main(argv=None):
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(argv)
    os.umask(0o077)

    root_logger = logging.getLogger()
    formatter = logging.Formatter('%(asctime)s %(levelname)s %(message)s')
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    added_handlers = [stream_handler]
    previous_level = root_logger.level
    root_logger.setLevel(logging.INFO)
    root_logger.addHandler(stream_handler)

    previous_sigterm = None
    if hasattr(signal, 'SIGTERM') and threading.current_thread() is threading.main_thread():
        def _handle_sigterm(signum, _frame):
            # Ignore repeated SIGTERM so temporary/staging cleanup completes.
            signal.signal(signum, signal.SIG_IGN)
            raise _TerminationSignal(signum)

        previous_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)

    try:
        if args.log_file:
            log_path = Path(args.log_file)
            if log_path.is_symlink():
                raise ValueError(f'Log file must not be a symlink: {log_path}')
            file_handler = logging.FileHandler(log_path, encoding='utf-8')
            file_handler.setFormatter(formatter)
            root_logger.addHandler(file_handler)
            added_handlers.append(file_handler)

        max_bytes = args.max_gib * 1024**3
        if args.action == 'create':
            print(create(args.source, args.destination, max_bytes=max_bytes))
        elif args.action == 'verify':
            verify(args.archive, max_bytes=max_bytes)
        elif args.action == 'list':
            print(json.dumps(list_contents(args.archive, max_bytes=max_bytes), indent=2))
        else:
            restore(args.archive, args.target, max_bytes=max_bytes)
    except KeyboardInterrupt:
        sigint_num = getattr(signal, 'SIGINT', 2)
        LOG.error('%s interrupted by signal %d', args.action, sigint_num)
        return 128 + sigint_num
    except _TerminationSignal as error:
        LOG.error('%s interrupted by signal %d', args.action, error.signum)
        return 128 + error.signum
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        tarfile.TarError,
        EOFError,
        zlib.error,
    ) as err:
        LOG.error('%s failed: %s', args.action, err)
        return 1
    finally:
        if previous_sigterm is not None and hasattr(signal, 'SIGTERM'):
            signal.signal(signal.SIGTERM, previous_sigterm)
        for handler in added_handlers:
            root_logger.removeHandler(handler)
            handler.close()
        root_logger.setLevel(previous_level)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
