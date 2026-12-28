#!/usr/bin/env python3
"""Mirror ComfyUI custom_nodes against a XLSX manifest with optional commit pins."""
import argparse
from base64 import b64encode
from contextvars import ContextVar
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from catalog_compile import compile_catalog, read_header
from pathlib import Path
from urllib.parse import urlsplit
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

FIELDS = ('Name', 'Link', 'Commit')
GITHUB_TOKEN = ContextVar('github_token', default=None)
GIT_IDLE_TIMEOUT = 15
# Built-in ComfyUI entries are excluded from catalog management.
RESERVED_ENTRIES = frozenset({
    '__pycache__',
    'example_node.py.example',
    'websocket_image_save.py',
})

@dataclass(frozen=True)
class Extension:
    """Catalog identity, HTTPS origin and optional Git revision."""

    name: str
    url: str
    commit: str


@dataclass
class SyncPlan:
    """Observed discrepancies, selected operations and summary counts."""

    entries: dict[str, Path]
    changes: list[tuple[Extension, str]]
    extras: list[str]
    installs: list[tuple[Extension, str]]
    deletes: list[str]
    matches: int
    additions: int
    replacements: int
    errors: list[str] = field(default_factory=list)


def load_manifest(path):
    """Read and validate the first worksheet as a nonempty catalog with optional commit pins."""
    from openpyxl import load_workbook
    result, names = {}, set()
    workbook = load_workbook(path, read_only=True, keep_links=False)
    try:
        rows = enumerate(workbook.worksheets[0].iter_rows(), start=1)
        # Accept reordered, case-insensitive headers but reject additional columns.
        _, offset, header = read_header(rows)
        if len(header) != 3 or set(header) != {x.casefold() for x in FIELDS}:
            raise ValueError('XLSX must contain exactly: ' + ', '.join(FIELDS))
        for number, cells in rows:
            values = [str(cell.value if cell.value is not None else '').strip() for cell in cells]
            if not any(values):
                continue
            try:
                if any(cell.data_type in ('f', 'e') for cell in cells) or any(values[:offset]) or any(values[offset + len(header):]):
                    raise ValueError('unexpected cells or formulas')
                row = dict(zip(header, values[offset:]))
                name, url, commit = (row[k] for k in ('name', 'link', 'commit'))
                if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*', name) or name == '__pycache__':
                    raise ValueError('unsafe extension name')
                # Reject case-only collisions even on case-sensitive filesystems.
                if name.casefold() in names:
                    raise ValueError('duplicate extension name')
                parsed = urlsplit(url)
                if (parsed.scheme != 'https' or not parsed.hostname
                        or parsed.username is not None or parsed.password is not None
                        or parsed.query or parsed.fragment):
                    raise ValueError('HTTPS repository URL without credentials required')
                if commit and not re.fullmatch(r'[0-9a-fA-F]{40}', commit):
                    raise ValueError('full Git commit SHA or blank required')
                result[name] = Extension(name, url, commit.lower())
                names.add(name.casefold())
            except ValueError as e:
                raise ValueError(f'XLSX row {number}: {e}') from None
    finally:
        workbook.close()
    # An empty catalog must not authorize deletion of every managed extension.
    if not result:
        raise ValueError('empty manifest refused as a deletion safeguard')
    return result

def communicate_with_idle_timeout(process, operation, timeout, idle_timeout):
    """Drain both pipes concurrently and reset the idle clock on any output."""
    events = queue.Queue()
    streams = (process.stdout, process.stderr)
    chunks = [bytearray(), bytearray()]

    def read_pipe(index, stream):
        try:
            raw = getattr(stream, 'buffer', stream)
            while data := raw.read1(65536):
                events.put((index, data))
        except OSError as error:
            events.put((index, error))
        finally:
            events.put((index, None))

    for index, stream in enumerate(streams):
        threading.Thread(target=read_pipe, args=(index, stream), daemon=True).start()
    started = last_activity = time.monotonic()

    def remaining():
        now = time.monotonic()
        if now - started >= timeout:
            raise subprocess.TimeoutExpired(process.args, timeout)
        if now - last_activity >= idle_timeout:
            raise RuntimeError(f'{operation} stalled: no output for {idle_timeout:g}s')
        return min(timeout - (now - started), idle_timeout - (now - last_activity))

    closed = 0
    while closed < len(streams):
        try:
            index, data = events.get(timeout=remaining())
        except queue.Empty:
            continue
        if data is None:
            closed += 1
        elif isinstance(data, OSError):
            raise data
        else:
            chunks[index].extend(data)
            last_activity = time.monotonic()
    try:
        process.wait(timeout=remaining())
    except subprocess.TimeoutExpired:
        remaining()  # report the actual deadline (idle versus total)
        raise
    outputs = []
    for stream, data in zip(streams, chunks):
        encoding = getattr(stream, 'encoding', None)
        value = bytes(data)
        if encoding:
            value = value.decode(encoding, errors=stream.errors)
            value = value.replace('\r\n', '\n').replace('\r', '\n')
        outputs.append(value)
    return tuple(outputs)


def run_bounded(command, *, operation, timeout, capture=False, idle_timeout=None, **kwargs):
    """Stop the command and its subprocesses on timeout or interruption."""
    pipe = subprocess.PIPE if capture else None
    with subprocess.Popen(command, start_new_session=True, stdin=subprocess.DEVNULL,
                          stdout=pipe, stderr=pipe, **kwargs) as process:
        try:
            if idle_timeout is None:
                stdout, stderr = process.communicate(timeout=timeout)
            else:
                stdout, stderr = communicate_with_idle_timeout(process, operation, timeout, idle_timeout)
        except BaseException as error:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except (AttributeError, OSError):
                process.kill()
            process.wait()
            if isinstance(error, subprocess.TimeoutExpired):
                raise RuntimeError(f'{operation} timed out after {timeout}s') from None
            raise
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def git(path, *args):
    """Run Git without interactive prompts, repository hooks or local file transport."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT='0')
    token = GITHUB_TOKEN.get()
    if token and args[0] in ('ls-remote', 'clone', 'fetch'):
        credentials = b64encode(f'x-access-token:{token}'.encode()).decode('ascii')
        config = (
            ('http.https://github.com/.extraHeader', f'Authorization: Basic {credentials}'),
            ('http.https://github.com/.followRedirects', 'false'),
        )
        count = int(env.get('GIT_CONFIG_COUNT', '0'))
        for index, (key, value) in enumerate(config, count):
            env[f'GIT_CONFIG_KEY_{index}'] = key
            env[f'GIT_CONFIG_VALUE_{index}'] = value
        env['GIT_CONFIG_COUNT'] = str(count + len(config))
    nul = '-z' in args
    action = args[0]
    operation = f'git {action} in {path.name}'
    network = action in ('ls-remote', 'clone', 'fetch')
    # Force progress on captured pipes so a slow but active transfer can continue.
    if action in ('clone', 'fetch'):
        args = (action, '--progress', *args[1:])
    completed = run_bounded(
        ['git', '-c', 'core.hooksPath=/dev/null', '-c', 'protocol.file.allow=never',
         '-C', str(path), *args],
        operation=operation, timeout=300 if action in ('clone', 'fetch') else 60,
        capture=True, env=env, text=not nul,
        idle_timeout=GIT_IDLE_TIMEOUT if network else None,
    )
    if completed.returncode:
        # Classify common errors without displaying remote output or credentials.
        stderr = os.fsdecode(completed.stderr).lower()
        reason = ''
        if any(message in stderr for message in (
            'authentication failed', 'could not read username', 'repository not found',
            'returned error: 401', 'returned error: 403',
        )):
            reason = ': check repository access and credentials'
        elif any(message in stderr for message in (
            'could not resolve', 'failed to connect', 'certificate problem',
        )):
            reason = ': check network, DNS or TLS'
        raise RuntimeError(f'{operation} failed (exit {completed.returncode}){reason}')
    return os.fsdecode(completed.stdout) if nul else completed.stdout.strip()

def resolve_commit(ext, root):
    """Resolve an unpinned extension to the remote default branch HEAD."""
    if ext.commit:
        return ext
    print(f'RESOLVE {ext.name} (git ls-remote)', flush=True)
    output = git(root, 'ls-remote', '--exit-code', '--', ext.url, 'HEAD')
    match = re.fullmatch(r'([0-9a-fA-F]{40})\s+HEAD', output)
    if not match:
        raise ValueError(f'cannot resolve remote HEAD for {ext.name}')
    return Extension(ext.name, ext.url, match.group(1).lower())


def repository(path):
    """Recognize standalone repositories with a real .git directory."""
    return (path / '.git').is_dir() and not (path / '.git').is_symlink()

def ignored_paths(path):
    """List ignored, untracked paths losslessly, without following symlinks."""
    return [
        name for name in git(path, 'ls-files', '--others', '--ignored',
                             '--exclude-standard', '-z').split('\0') if name
    ]


def is_python_cache(name):
    """Recognize untracked files inside Python bytecode cache directories."""
    return '__pycache__' in Path(name).parts[:-1]


def local_changes(path):
    """Keep tracked changes and untracked files outside Python caches."""
    records = iter(git(path, 'status', '--porcelain', '-z',
                       '--untracked-files=all').split('\0'))
    changes = []
    for record in records:
        if not record:
            continue
        status = record[:2]
        if status == '??' and is_python_cache(record[3:]):
            continue
        if 'R' in status or 'C' in status:
            # Porcelain -z emits the old name as a separate field.
            record += ' <- ' + next(records, '')
        changes.append(record)
    return changes


def clean(path, *, allow_ignored=False):
    """Reject real local changes; removal additionally protects ignored data."""
    if not repository(path):
        raise ValueError(f'not a standalone Git repository: {path.name}')
    changes = local_changes(path)
    if changes:
        raise ValueError(f'local changes in {path.name}; refusing replacement/removal: '
                         + '; '.join(changes[:5]))
    if not allow_ignored and any(not is_python_cache(name) for name in ignored_paths(path)):
        raise ValueError(f'ignored local files in {path.name}; refusing removal to preserve data')


def preserve_ignored(source, stage):
    """Copy ignored files into a staged checkout without overwriting new content."""
    names = ignored_paths(source)
    for name in names:
        relative = Path(name)
        if (relative.is_absolute() or not relative.parts
                or any(part in ('..', '.') or part.casefold() == '.git'
                       for part in relative.parts)):
            raise ValueError(f'unsafe ignored path in {source.name}: {name!r}')
        original, destination = source / relative, stage / relative
        # A symlink in a parent directory could escape either checkout.
        for parent in relative.parents:
            if parent == Path('.'):
                continue
            if (source / parent).is_symlink() or (stage / parent).is_symlink():
                raise ValueError(f'ignored path conflicts with symlink in {source.name}: {name!r}')
            if (stage / parent).exists() and not (stage / parent).is_dir():
                raise ValueError(f'ignored path conflicts with new checkout in {source.name}: {name!r}')
        if destination.exists() or destination.is_symlink():
            raise ValueError(f'ignored path conflicts with new checkout in {source.name}: {name!r}')
        if not original.is_symlink() and not original.is_file():
            raise ValueError(f'unsupported ignored entry in {source.name}: {name!r}')
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(original, destination, follow_symlinks=False)
    if names:
        print(f'PRESERVED {len(names)} ignored files in {source.name}', flush=True)

def origin(url):
    """Normalize trailing slashes and the conventional .git suffix for URL comparison."""
    return url.rstrip('/').removesuffix('.git')

def problem(ext, path):
    """Return the first catalog mismatch, or None for a matching checkout."""
    if not path.exists():
        return 'missing'
    if not repository(path):
        return 'not a Git repository'
    if origin(git(path, 'remote', 'get-url', 'origin')) != origin(ext.url):
        return 'origin mismatch'
    if git(path, 'rev-parse', 'HEAD') != ext.commit:
        return 'commit mismatch'
    # Ignored files do not count as local modifications.
    if local_changes(path):
        return 'local changes'
    return None

def install(ext, root):
    """Stage a pinned checkout and replace the target with rollback on rename failure."""
    target = root / ext.name
    with tempfile.TemporaryDirectory(prefix='.ext-sync-', dir=root) as tmp:
        stage = Path(tmp) / 'repo'
        print(f'CLONE {ext.name}', flush=True)
        git(Path(tmp), 'clone', '--depth', '1', '--no-checkout', '--', ext.url, str(stage))
        print(f'FETCH {ext.name} {ext.commit[:12]}', flush=True)
        git(stage, 'fetch', '--depth', '1', '--no-tags', 'origin', ext.commit)
        print(f'CHECKOUT {ext.name} {ext.commit[:12]}', flush=True)
        git(stage, 'checkout', '--detach', ext.commit)
        if git(stage, 'rev-parse', 'HEAD') != ext.commit:
            raise ValueError('checkout commit mismatch')
        # Keep the old checkout until the replacement has been fetched and verified.
        backup = Path(tmp) / 'backup'
        if target.exists():
            clean(target, allow_ignored=True)
            preserve_ignored(target, stage)
            # Do not publish a staged checkout if real local changes appeared.
            clean(target, allow_ignored=True)
            target.rename(backup)
        try:
            stage.rename(target)
        # Restore the previous checkout if publishing the staged repository fails.
        except BaseException:
            if backup.exists():
                backup.rename(target)
            raise

def install_requirements(ext, root, python):
    """Install an extension's declared dependencies using the selected interpreter."""
    requirements = root / ext.name / 'requirements.txt'
    if requirements.is_file():
        print(f'REQUIREMENTS {ext.name}', flush=True)
        env = dict(os.environ, PIP_CACHE_DIR=str(
            Path(__file__).resolve().parents[2] / 'comfy-cache/pip'
        ))
        env.pop('GITHUB_TOKEN', None)
        completed = run_bounded(
            [str(python), '-m', 'pip', '--no-input', 'install', '-r', str(requirements)],
            operation=f'pip install for {ext.name}', timeout=900,
            cwd=requirements.parent, env=env,
        )
        if completed.returncode:
            raise RuntimeError(f'pip install for {ext.name} failed (exit {completed.returncode})')


def record(args):
    """Capture standalone repositories into a staged XLSX catalog."""
    from openpyxl import Workbook
    destination = args.database.resolve()
    root = validate_root(args.extensions_dir, args.database)
    rows = []
    for path in sorted(root.iterdir()):
        if path.is_symlink():
            raise ValueError(f'symlink refused: {path.name}')
        if path.name in RESERVED_ENTRIES:
            continue
        if not path.is_dir():
            continue
        if not repository(path):
            print(f'SKIP {path.name}: not a standalone Git repository', file=sys.stderr)
            continue
        try:
            url = git(path, 'remote', 'get-url', 'origin')
        except RuntimeError:
            print(f'SKIP {path.name}: cannot read Git origin', file=sys.stderr)
            continue
        commit = git(path, 'rev-parse', 'HEAD')
        rows.append((path.name, url, commit))
        print(f'RECORD {path.name}')
    if args.dry_run:
        return 0
    workbook = Workbook()
    try:
        sheet = workbook.active
        sheet.append(FIELDS)
        for row in rows:
            sheet.append(row)
        # Validate nonempty output before atomically replacing the destination.
        with tempfile.TemporaryDirectory(prefix='.ext-record-', dir=destination.parent) as tmp:
            staged = Path(tmp) / 'catalog.xlsx'
            workbook.save(staged)
            if rows:
                load_manifest(staged)
            os.replace(staged, destination)
    finally:
        workbook.close()
    return 0


def validate_root(directory, database):
    """Refuse dangerous roots and manifests inside the managed directory."""
    if directory.is_symlink():
        raise ValueError('symlink root refused')
    root = directory.resolve(strict=True)
    if not root.is_dir() or root in (
        Path(root.anchor), Path.home().resolve(), Path.cwd().resolve()
    ):
        raise ValueError('unsafe extensions root')
    if database.resolve().is_relative_to(root):
        raise ValueError('manifest must be outside extensions root')
    return root


def scan_entries(root, catalog):
    """Inspect immediate children without following symbolic links."""
    entries = {}
    for path in root.iterdir():
        if path.is_symlink():
            raise ValueError(f'symlink refused: {path.name}')
        if path.name in RESERVED_ENTRIES:
            if path.name in catalog:
                raise ValueError(f'reserved name: {path.name}')
            continue
        entries[path.name] = path
    return entries


def make_plan(root, catalog, command):
    """Compare disk state with the catalog and select operations for the requested mode."""
    entries = scan_entries(root, catalog)
    # Resolve floating revisions before any mutation; remove only needs names.
    changes, errors = [], []
    for extension in catalog.values():
        try:
            if command == 'remove' and not extension.commit:
                reason = None if extension.name in entries else 'missing'
            else:
                extension = resolve_commit(extension, root)
                reason = problem(extension, root / extension.name)
        except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
            if command not in ('update', 'add'):
                raise
            errors.append(f'{extension.name}: {error}')
            continue
        if reason:
            changes.append((extension, reason))
    extras = sorted(set(entries) - set(catalog))
    # Add mode never deletes extras; remove mode never installs or replaces entries.
    installs = changes if command in ('update', 'add') else []
    deletes = extras if command in ('update', 'remove') else []
    additions = sum(reason == 'missing' for _, reason in installs)
    return SyncPlan(
        entries=entries,
        changes=changes,
        extras=extras,
        installs=installs,
        deletes=deletes,
        matches=len(catalog) - len(changes) - len(errors),
        errors=errors,
        additions=additions,
        replacements=len(installs) - additions,
    )


def show_verify(plan, catalog, dry_run):
    """Report discrepancies and return failure unless verification is clean or a dry run."""
    for extension, reason in plan.changes:
        print(f'INVALID {extension.name} ({reason})')
    for name in plan.extras:
        print(f'EXTRA {name}')
    print(
        f'{len(catalog) - len(plan.changes)} valid, '
        f'{len(plan.changes)} invalid, {len(plan.extras)} extra'
    )
    return 0 if dry_run else int(bool(plan.changes or plan.extras))


def show_plan(plan, command, root, dry_run):
    """Print the proposed operations and aggregate counts without modifying disk state."""
    suffix = ' (DRY RUN)' if dry_run else ''
    print(f'{command.upper()}{suffix}: {root}', flush=True)
    print(
        f'{plan.matches} matches, {len(plan.installs)} installations '
        f'({plan.additions} new, {plan.replacements} replacements), '
        f'{len(plan.deletes)} deletions',
        flush=True,
    )
    for extension, reason in plan.installs:
        print(f'INSTALL {extension.name} ({reason})')
    for name in plan.deletes:
        print(f'DELETE {name}')


def apply_plan(plan, root, python, best_effort=False):
    """Preflight affected repositories, then delete, install and pip."""
    errors = list(plan.errors)
    blocked = set()

    def attempt(label, action):
        try:
            action()
            return True
        except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
            if not best_effort:
                raise
            detail = (f'exit code {error.returncode}'
                      if isinstance(error, subprocess.CalledProcessError) else str(error))
            message = f'{label}: {detail}'
            errors.append(message)
            print(f'Error: {message}', file=sys.stderr, flush=True)
            return False

    # Check every affected existing entry before the first destructive operation.
    replacements = {
        extension.name for extension, _ in plan.installs
        if extension.name in plan.entries
    }
    for name in sorted(replacements) + plan.deletes:
        if not attempt(f'preflight {name}', lambda: clean(
            plan.entries[name], allow_ignored=name in replacements
        )):
            blocked.add(name)
    completed = []

    deleted = installed = replaced = requirements_done = requirements_skipped = 0
    try:
        # Keep the existing eager-delete ordering to free storage.
        for name in plan.deletes:
            if name in blocked:
                continue
            def delete():
                clean(plan.entries[name])
                shutil.rmtree(plan.entries[name])
            if not attempt(f'delete {name}', delete):
                continue
            deleted += 1
            print(f'DELETED {name}', flush=True)

        for extension, reason in plan.installs:
            if extension.name in blocked or not attempt(
                f'install {extension.name}', lambda: install(extension, root)
            ):
                continue
            completed.append(extension)
            if reason == 'missing':
                installed += 1
            else:
                replaced += 1
            print(f'COMPLETE {extension.name}', flush=True)

        # Never install dependencies for a failed checkout; continue with successful ones.
        for extension in completed:
            def requirements():
                nonlocal requirements_done, requirements_skipped
                if (root / extension.name / 'requirements.txt').is_file():
                    install_requirements(extension, root, python)
                    requirements_done += 1
                else:
                    requirements_skipped += 1
            attempt(f'requirements {extension.name}', requirements)
    finally:
        # Report completed and pending work even when execution fails partway through.
        print(
            f'{plan.matches} matches, {installed} new installations, '
            f'{replaced} replacements, {deleted} deletions, '
            f'{requirements_done} requirements installed, '
            f'{requirements_skipped} without requirements.txt; '
            f'{len(plan.installs) - installed - replaced} installations pending, '
            f'{len(plan.deletes) - deleted} deletions pending, '
            f'{len(plan.installs) - requirements_done - requirements_skipped} '
            f'requirements checks pending',
            flush=True,
        )
    if best_effort:
        print(f'{len(errors)} errors', flush=True)
    return int(bool(errors))


def compile_extension(url):
    """Derive the repository name and validate its remote default branch."""
    parsed = urlsplit(url)
    if (parsed.scheme != 'https' or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment):
        raise ValueError('HTTPS repository URL without credentials required')
    name = parsed.path.rstrip('/').rsplit('/', 1)[-1].removesuffix('.git')
    if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*', name) or name in RESERVED_ENTRIES:
        raise ValueError('unsafe extension name')
    resolve_commit(Extension(name, url, ''), Path.cwd())
    return {'name': name}


def run(args):
    """Dispatch catalog validation, recording, verification or synchronization."""
    if args.command == 'compile':
        compile_catalog(args, FIELDS, compile_extension, load_manifest)
        return 0
    if args.command == 'record':
        return record(args)

    # Every command consuming the catalog must see completed link-only rows.
    candidates = compile_catalog(args, FIELDS, compile_extension, load_manifest)
    if candidates and args.dry_run:
        print(f'{args.command.capitalize()} plan deferred until link-only rows are compiled.')
        return 0
    catalog = load_manifest(args.database.resolve(strict=True))
    if args.command == 'check':
        print(f'XLSX valid: {len(catalog)} extensions')
        return 0

    root = validate_root(args.extensions_dir, args.database)
    plan = make_plan(root, catalog, args.command)
    if args.command == 'verify':
        return show_verify(plan, catalog, args.dry_run)

    show_plan(plan, args.command, root, args.dry_run)
    for error in plan.errors:
        print(f'Error: {error}', file=sys.stderr, flush=True)
    if not args.dry_run:
        return apply_plan(plan, root, args.python, best_effort=args.command in ('update', 'add'))
    return int(bool(plan.errors))


def resolve_defaults(args):
    """Resolve omitted CLI paths relative to the workspace and validate the catalog suffix."""
    base = Path(__file__).resolve().parent.parent.parent
    if args.database is None:
        databases = sorted(path for path in base.glob('comfy-db*') if path.is_dir())
        if len(databases) != 1:
            raise ValueError(
                f'expected exactly one comfy-db* directory; found {len(databases)}'
            )
        args.database = databases[0] / 'extension-db.xlsx'
    if args.database.suffix.lower() != '.xlsx':
        raise ValueError('manifest must have .xlsx extension')
    if args.extensions_dir is None:
        args.extensions_dir = base / 'comfy-extensions'
    args.python = (
        args.python or base / 'comfy-venv' / 'bin' / 'python'
    ).absolute()
    return args


def main(argv=None):
    """Parse command-line options and translate expected failures into exit status 1."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        'command',
        choices=('update', 'add', 'remove', 'verify', 'check', 'record', 'compile'),
    )
    parser.add_argument(
        '--database', type=Path,
        help='XLSX manifest (default: extension-db.xlsx in unique ../comfy-db* directory relative to script)',
    )
    parser.add_argument('--directory', dest='extensions_dir', type=Path)
    parser.add_argument(
        '--python', type=Path,
        help='Python executable for extension requirements (default: ../comfy-venv/bin/python relative to script)',
    )
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument(
        '--token', metavar='TOKEN',
        help='GitHub HTTPS token (prefer the GITHUB_TOKEN environment variable)',
    )

    args = parser.parse_args(argv)
    # A dry-run catalog check deliberately performs no validation or filesystem access.
    if args.command == 'check' and args.dry_run:
        return 0
    auth = GITHUB_TOKEN.set(args.token or os.environ.get("GITHUB_TOKEN"))
    try:
        return run(resolve_defaults(args))
    except (
        OSError, ValueError, RuntimeError, BadZipFile, ParseError,
        ImportError, subprocess.CalledProcessError,
    ) as error:
        print(f'Error: {error}', file=sys.stderr)
        return 1
    finally:
        GITHUB_TOKEN.reset(auth)


if __name__ == '__main__':
    sys.exit(main())
