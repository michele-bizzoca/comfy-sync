#!/usr/bin/env python3
"""Mirror a ComfyUI models directory against a versioned XLSX manifest.

Folder + Filename is the primary key. Name + Version is a partial descriptive
identifier, may contain ? placeholders, and need not be unique. Link may be ?
when the download URL is unknown; a required download then fails explicitly.
"""
import argparse
import hashlib
import json
import math
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from contextlib import closing
from contextvars import ContextVar, copy_context
from email.message import Message
from urllib.parse import unquote
from catalog_compile import compile_catalog, read_header
from tokens import read_tokens
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from urllib.parse import urljoin, urlsplit
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile, is_zipfile

CLI_TOKENS = ContextVar('model_cli_tokens', default={})

FIELDS = ('Name', 'Version', 'Folder', 'Filename', 'Size', 'Hash', 'Link', 'Enable')
LEGACY_PROMPT_PATTERN = re.compile(r'prompt [1-9][0-9]*|my prompt(?: [1-9][0-9]*)?')
OPTIONAL_FIELDS = ('Strength', 'Prompt 1', 'Prompt 2', 'Prompt 3', 'Prompt 4')
MODEL_EXTENSIONS = frozenset({
    '.safetensors', '.ckpt', '.pt', '.pth', '.bin', '.gguf', '.onnx',
    '.pkl', '.model', '.tflite', '.weights', '.npz', '.sft',
})
# Stream in 1 MiB buffers; schedule independently resumable 16 MiB ranges.
READ_IDLE_TIMEOUT = 30.0
CHUNK = 1024 * 1024
RANGE_BLOCK = 16 * CHUNK

@dataclass(frozen=True)
class Model:
    """Catalog metadata and integrity expectations for one relative file path."""

    name: str
    version: str
    path: PurePosixPath
    size: int
    sha256: str
    url: str
    enabled: bool


def relative_path(directory, filename):
    """Construct a safe portable catalog path from its folder and filename."""
    # Only portable, relative POSIX paths. No implicit normalization.
    parts = directory.split('/') if directory else []
    if '/' in filename or not filename:
        raise ValueError('filename must be a single filename')
    parts.append(filename)
    if any(p in ('', '.', '..') or '\\' in p or ':' in p or '\x00' in p for p in parts):
        raise ValueError('unsafe subdirectory or filename')
    return PurePosixPath(*parts)


def in_folder(directory, folder):
    """Match the first component of a catalog directory."""
    return folder is None or str(directory or '').strip().split('/', 1)[0] == folder


def load_manifest(path, allow_empty=False, folder=None):
    """Validate the first XLSX worksheet and index models by relative path."""
    models = {}
    try:
        from openpyxl import load_workbook
    except ImportError:
        raise RuntimeError('XLSX support requires openpyxl; install with pip install -r requirements.txt') from None

    workbook = load_workbook(path, read_only=True, keep_links=False)
    try:
        if not workbook.worksheets:
            raise ValueError('XLSX has no worksheets')
        sheet = workbook.worksheets[0]
        rows = enumerate(
            sheet.iter_rows(min_col=1, max_col=max(sheet.max_column or 0, len(FIELDS))), start=1,
        )
        _, offset, header = read_header(rows)
        expected = {field.casefold() for field in FIELDS}
        if (len(header) != len(set(header)) or not expected <= set(header)
                or any(f not in expected and f != 'strength' and not LEGACY_PROMPT_PATTERN.fullmatch(f) for f in header)):
            raise ValueError('XLSX requires: ' + ', '.join(FIELDS) + '; optional: Strength, Prompt 1 through Prompt 4')
        folder_column = offset + header.index('folder')
        for number, cells in rows:
            values = ['' if cell.value is None else str(cell.value).strip() for cell in cells]
            if not any(values):
                continue
            if not in_folder(values[folder_column], folder):
                continue
            try:
                if any(cell.data_type in ('f', 'e') for cell in cells):
                    raise ValueError('formulas and Excel errors are unsupported')
                if any(values[:offset]) or any(values[offset + len(header):]):
                    raise ValueError('unexpected values beyond the header')
                row = dict(zip(header, values[offset:]))
                # Descriptive metadata is not the unique catalog key.
                key = (row['name'], row['version'])
                if not row['name'] or not row['filename']:
                    raise ValueError('name and filename are required')
                rel = relative_path(row['folder'], row['filename'])
                if rel in models:
                    raise ValueError('duplicate Folder + Filename')
                if not re.fullmatch(r'[0-9]+', row['size']):
                    raise ValueError('size must be an integer in bytes')
                digest = row['hash'].lower()
                if not re.fullmatch(r'[0-9a-f]{64}', digest):
                    raise ValueError('invalid SHA-256')
                if row['link'] != '?':
                    u = urlsplit(row['link'])
                    if u.scheme != 'https' or not u.hostname or u.username is not None or u.password is not None:
                        raise ValueError('a direct HTTPS download URL without userinfo is required')
                enabled = row['enable'].lower()
                if enabled not in ('x', ''):
                    raise ValueError('enabled must be X (case insensitive) or empty')
                models[rel] = Model(*key, rel, int(row['size']), digest, row['link'], enabled == 'x')
            except ValueError as e:
                raise ValueError(f'XLSX row {number}: {e}') from None
    finally:
        workbook.close()
    if not models and not allow_empty:
        raise ValueError('empty manifest refused as a deletion safeguard')
    # A catalog file cannot also serve as another model's parent directory.
    for rel in models:
        if any(parent in models for parent in rel.parents):
            raise ValueError(f'file/directory conflict in XLSX: {rel}')
    return models


def scan(root, folder=None):
    """Inventory regular files and directories without following symbolic links."""
    files, dirs = {}, set()
    if not root.exists():
        return files, dirs
    if not root.is_dir():
        raise ValueError('models root is not a directory')
    def on_error(e):
        raise e
    start = root / folder if folder is not None else root
    if start.is_symlink() or (start.exists() and not start.is_dir()):
        raise ValueError(f'not a regular model directory: {start}')
    if not start.exists():
        return files, dirs
    for base, names, filenames in os.walk(start, followlinks=False, onerror=on_error):
        for name in names + filenames:
            p = Path(base) / name
            if p.is_symlink():
                raise ValueError(f'symbolic link inside models directory refused: {p}')
            rel = PurePosixPath(p.relative_to(root).as_posix())
            if p.is_dir():
                dirs.add(rel)
            elif p.is_file():
                files[rel] = p
            else:
                raise ValueError(f'unsupported filesystem entry: {p}')
    return files, dirs


def sha256(path):
    """Hash a file incrementally to bound memory usage."""
    h = hashlib.sha256()
    with path.open('rb') as f:
        for data in iter(lambda: f.read(CHUNK), b''):
            h.update(data)
    return h.hexdigest()


def problem(model, path, verify):
    """Return the first file mismatch, optionally checking its SHA-256 digest."""
    if path is None:
        return 'missing'
    if path.stat().st_size != model.size:
        return 'size mismatch'
    # Normal synchronization uses size; explicit verification also hashes existing files.
    if verify and sha256(path) != model.sha256:
        return 'SHA-256 mismatch'
    return None


def token_key(url):
    """Select the credential variable for a recognized download host."""
    host = urlsplit(url).hostname
    if host in ('civitai.com', 'www.civitai.com', 'civitai.red', 'www.civitai.red'):
        return 'TOKEN_CA'
    if host in ('huggingface.co', 'www.huggingface.co'):
        return 'TOKEN_HF'
    return None


def load_token_file(script_dir):
    """Read optional fallback credentials using the shared token parser."""
    path = discover_db(script_dir) / 'token-db.env'
    if not path.exists():
        return {}
    return read_tokens(path)


def parse_cli_tokens(values):
    """Scope explicit credentials to a provider; never echo token values."""
    result = {}
    for value in values:
        if value.startswith('hf:'):
            key, value = 'TOKEN_HF', value[3:]
        elif value.startswith('ca:'):
            key, value = 'TOKEN_CA', value[3:]
        else:
            key = 'TOKEN_HF' if value.startswith('hf_') else 'TOKEN_CA'
        if not value or any(char.isspace() for char in value):
            raise ValueError('invalid --token value')
        result[key] = value
    return result


def auth_token(url):
    """Resolve a provider-specific token: CLI, environment, then token file."""
    key = token_key(url)
    if key is None:
        return None
    return (CLI_TOKENS.get().get(key) or os.environ.get(key)
            or load_token_file(Path(__file__).resolve().parent.parent).get(key) or None)


class DownloadError(RuntimeError):
    """Transfer protocol failure with a diagnostic safe for progress output."""

    pass


def partial_paths(rel):
    """Derive the payload, metadata and scratch paths reserved for a transfer."""
    return tuple(rel.with_name(rel.name + suffix) for suffix in
                 ('.part', '.part.json', '.part.json.tmp'))


def stream(client, url, headers):
    """Open a streaming HTTPS response with explicit, credential-safe redirects."""
    # Explicit redirects: never forward credentials across origins.
    for _ in range(11):
        source = urlsplit(url)
        if (source.scheme != 'https' or not source.hostname
                or source.username is not None or source.password is not None):
            raise DownloadError('unsafe download redirect')

        response = client.send(
            client.build_request('GET', url, headers=headers), stream=True
        )
        if response.status_code not in (301, 302, 303, 307, 308):
            return response

        location = response.headers.get('location')
        response.close()
        if not location:
            raise DownloadError('redirect without location')

        next_url = urljoin(url, location)
        destination = urlsplit(next_url)
        old_origin = source.scheme, source.hostname, source.port or 443
        new_origin = destination.scheme, destination.hostname, destination.port or 443
        if old_origin != new_origin:
            headers = {
                name: value
                for name, value in headers.items()
                if name.lower() != 'authorization'
            }
        url = next_url
    raise DownloadError('too many redirects')


def download_segment(client, model, temp, headers, etag, total, block, index):
    """Retry one exact byte range and flush its bytes before acknowledging it."""
    import httpx

    # Each worker owns a disjoint inclusive byte interval in the shared payload.
    lo, hi = index * block, min(total, (index + 1) * block) - 1
    request_headers = dict(headers, Range=f'bytes={lo}-{hi}')
    if etag:
        request_headers['If-Range'] = etag
    for attempt in range(6):
        try:
            with closing(stream(client, model.url, request_headers)) as response:
                if response.status_code != 206 or response.headers.get('content-range') != f'bytes {lo}-{hi}/{total}':
                    actual = response.headers.get('content-range', '')
                    safe_actual = actual if re.fullmatch(r'bytes (?:[0-9]+-[0-9]+|\*)/(?:[0-9]+|\*)', actual) else 'missing or invalid'
                    raise DownloadError(f'range response mismatch: expected bytes {lo}-{hi}/{total}; HTTP {response.status_code}; received {safe_actual}')
                if etag and response.headers.get('etag') not in (None, etag):
                    raise DownloadError('remote entity changed')
                offset = lo
                with temp.open('r+b', buffering=0) as f:
                    f.seek(lo)
                    for data in response.iter_raw(CHUNK):
                        if offset + len(data) > hi + 1:
                            raise DownloadError('range response too large')
                        f.write(data)
                        offset += len(data)
                    if offset != hi + 1:
                        raise DownloadError('incomplete range')
                    os.fsync(f.fileno())
            return index, hi - lo + 1
        except httpx.ReadTimeout:
            # A stalled connection must not restart its inactivity timer via retries.
            raise DownloadError('download stalled: no data received for 30 seconds') from None
        except (httpx.HTTPError, OSError, DownloadError):
            if attempt == 5:
                raise
            # Bound exponential backoff between attempts.
            time.sleep(min(2 ** attempt, 16))


def save_download_state(scratch, state_path, state):
    """Atomically persist resumable transfer metadata."""
    with scratch.open('w') as handle:
        json.dump(state, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(scratch, state_path)


def load_download_state(state_path, identity, temp):
    """Reuse metadata only when the payload exists and its catalog identity matches."""
    try:
        state = json.loads(state_path.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(state, dict) or state.get('identity') != identity or not temp.is_file():
        return {}
    return state


def probe_range_support(client, url, headers):
    """Detect HTTP range support and ignore weak ETags for resumption."""
    with closing(stream(client, url, dict(headers, Range='bytes=0-0'))) as response:
        match = re.fullmatch(
            r'bytes 0-0/([0-9]+)', response.headers.get('content-range', '')
        )
        etag = response.headers.get('etag')
        if etag and etag.startswith('W/'):
            etag = None
        if response.status_code == 206 and match and int(match[1]) > 0:
            total = int(match[1])
        elif response.status_code in (200, 416):
            total = None
        else:
            raise DownloadError(f'HTTP {response.status_code}')
    return total, etag


def transfer(model, temp, state_path, scratch, connections, progress=None):
    """Fetch a payload using resumable ranges or a sequential fallback."""
    import httpx
    headers = {'User-Agent': 'comfy-model-sync/0.1', 'Accept-Encoding': 'identity'}
    token = auth_token(model.url)
    if token:
        headers['Authorization'] = f'Bearer {token}'
    # Bind resume metadata to the expected content and URL without storing the URL itself.
    identity = {'hash': model.sha256, 'size': model.size,
                'url_hash': hashlib.sha256(model.url.encode()).hexdigest()}
    started = time.monotonic()
    received = 0

    def report(done, total):
        speed = received / max(time.monotonic() - started, .001) / 1048576
        fraction = min(done / total, 1) if total else 0
        bar = '#' * int(fraction * 20) + '-' * (20 - int(fraction * 20))
        bar_text = f'[{bar}] {fraction:.1%} ' if total else ''
        line = f'{model.path}: {bar_text}{done / 1048576:.1f} MiB  {speed:.1f} MiB/s'
        if progress is None:
            print(line, file=sys.stderr, flush=True)
        else:
            progress(model.path, line, fraction, speed)

    with httpx.Client(timeout=httpx.Timeout(connect=10.0, read=READ_IDLE_TIMEOUT, write=10.0, pool=10.0), follow_redirects=False, trust_env=False) as client:
        state = load_download_state(state_path, identity, temp)
        # Completed payloads still undergo size and hash validation in download().
        if state.get('complete'):
            return
        total, etag = probe_range_support(client, model.url, headers)
        if total is None:
            # No ranges: restart this transfer, never append an unverified response.
            save_download_state(scratch, state_path, {'identity': identity})
            with closing(stream(client, model.url, headers)) as response:
                if response.status_code != 200:
                    raise DownloadError(f'HTTP {response.status_code}')
                length = response.headers.get('content-length', '')
                length = int(length) if length.isdecimal() else 0
                last = started
                with temp.open('wb') as f:
                    for data in response.iter_raw(CHUNK):
                        f.write(data)
                        received += len(data)
                        if time.monotonic() - last >= 2:
                            report(received, length)
                            last = time.monotonic()
                    f.flush()
                    os.fsync(f.fileno())
                if length and received != length:
                    raise DownloadError('incomplete response')
                report(received, length)
        else:
            # Fixed chunks allow resumption even when concurrency changes.
            block = RANGE_BLOCK
            count = (total + block - 1) // block
            # Cross-run reuse requires a strong matching ETag and consistent payload length.
            resumable = (
                bool(state) and temp.exists() and bool(etag)
                and state.get('etag') == etag
                and state.get('total') == total
                and temp.stat().st_size == total
            )
            if not resumable:
                state = {}
            completed = {i for i in state.get('completed', []) if isinstance(i, int) and 0 <= i < count}
            # Allocate the full logical length before workers write at their own offsets.
            with temp.open('r+b' if state else 'w+b') as f:
                f.truncate(total)
            state = {'identity': identity, 'etag': etag, 'total': total, 'completed': sorted(completed)}
            save_download_state(scratch, state_path, state)

            failures = []
            done = sum(min(block, total - i * block) for i in completed)
            last = started
            with ThreadPoolExecutor(max_workers=connections) as pool:
                remaining = iter(index for index in range(count) if index not in completed)
                def submit_next():
                    index = next(remaining, None)
                    if index is not None:
                        return pool.submit(
                            download_segment, client, model, temp, headers,
                            etag, total, block, index,
                        )
                    return None

                pending = {future for _ in range(connections)
                           if (future := submit_next()) is not None}
                while pending:
                    ready, pending = wait(pending, return_when=FIRST_COMPLETED)
                    for future in ready:
                        try:
                            i, size = future.result()
                        except Exception as e:
                            failures.append(e)
                            continue
                        # Only the coordinator records ranges after workers have flushed them.
                        completed.add(i)
                        received += size
                        done += size
                        state['completed'] = sorted(completed)
                        save_download_state(scratch, state_path, state)
                        if time.monotonic() - last >= 2:
                            report(done, total)
                            last = time.monotonic()
                    # Drain in-flight ranges, but never schedule new ones after a failure.
                    if not failures:
                        for _ in ready:
                            future = submit_next()
                            if future is not None:
                                pending.add(future)
            report(done, total)
            # Preserve successful ranges even if another range exhausts its retries.
            if failures:
                raise failures[0]
        save_download_state(scratch, state_path, {'identity': identity, 'complete': True})


def download(model, root, connections=4, progress=None):
    """Validate a downloaded file or ZIP member before publishing the model."""
    target = root.joinpath(*model.path.parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp, state_path, scratch = (root.joinpath(*p.parts) for p in partial_paths(model.path))
    extracted = None
    try:
        transfer(model, temp, state_path, scratch, connections, progress)
        # Check the direct payload first: some model formats are themselves ZIP containers.
        candidate = temp
        if not (temp.stat().st_size == model.size and sha256(temp) == model.sha256) and is_zipfile(temp):
            with ZipFile(temp) as archive:
                # Select members by expected size and digest, not by archive filename.
                matches = [entry for entry in archive.infolist()
                           if not entry.is_dir() and entry.file_size == model.size]
                if not matches:
                    raise ValueError('ZIP contains no file of expected size')
                for entry in matches:
                    # Stream into a local temporary file instead of trusting archive paths.
                    with tempfile.NamedTemporaryFile(dir=target.parent, prefix='.model-sync-', suffix='.part', delete=False) as f:
                        extracted = Path(f.name)
                        count = 0
                        with archive.open(entry) as source:
                            while True:
                                data = source.read(CHUNK)
                                if not data:
                                    break
                                count += len(data)
                                if count > model.size:
                                    raise ValueError('extracted model larger than expected')
                                f.write(data)
                    if count == model.size and sha256(extracted) == model.sha256:
                        candidate = extracted
                        break
                    extracted.unlink()
                    extracted = None
                else:
                    raise ValueError('ZIP contains no file with expected SHA-256')
        if candidate.stat().st_size != model.size:
            raise ValueError(f'download size mismatch (expected {model.size} bytes, got {candidate.stat().st_size} bytes)')
        if sha256(candidate) != model.sha256:
            raise ValueError('download SHA-256 mismatch')
        # Publish only verified content; keep temporary files on the target filesystem.
        os.replace(candidate, target)
        temp.unlink(missing_ok=True)
        state_path.unlink(missing_ok=True)
    except (ValueError, BadZipFile):
        # Invalid completed content must not be resumed indefinitely.
        temp.unlink(missing_ok=True)
        state_path.unlink(missing_ok=True)
        raise
    finally:
        for item in (scratch, extracted):
            if item is not None:
                item.unlink(missing_ok=True)


def record(args):
    """Rebuild the catalog from disk while retaining existing rows by relative path."""
    from openpyxl import Workbook, load_workbook
    destination = args.database.resolve()
    root = args.models_dir.resolve(strict=True)
    if not root.is_dir() or root in (Path(root.anchor), Path.home().resolve(), Path.cwd().resolve()):
        raise ValueError('unsafe models root')
    if destination.is_relative_to(root):
        raise ValueError('XLSX must be outside the models directory')
    existing = {}
    scoped_rows = []
    folder = getattr(args, 'folder', None)
    if destination.exists():
        load_manifest(destination, allow_empty=True, folder=folder)
        workbook = load_workbook(destination, read_only=True, keep_links=False)
        try:
            rows = enumerate(workbook.worksheets[0].iter_rows(), start=1)
            _, offset, header = read_header(rows)
            for number, cells in rows:
                values = [cell.value for cell in cells]
                if not any(value is not None and str(value).strip() for value in values):
                    continue
                row = dict(zip(header, values[offset:]))
                if not in_folder(row['folder'], folder):
                    continue
                scoped_rows.append(number)
                rel = relative_path(str(row['folder'] or '').strip(), str(row['filename']).strip())
                existing[rel] = row
        finally:
            workbook.close()
    fields = FIELDS + OPTIONAL_FIELDS
    files, _ = scan(root, folder)
    if folder is not None and destination.exists():
        fields = tuple(header)
    rows = []
    for rel, path in sorted(files.items()):
        # Interrupted transfers are not installed models and must not enter the catalog.
        if rel.name.endswith(('.part', '.part.json', '.part.json.tmp')):
            continue
        directory = rel.parent.as_posix() if rel.parent != PurePosixPath('.') else ''
        relative_path(directory, rel.name)
        # Existing rows retain metadata (including size and hash); new rows are measured.
        if rel in existing:
            saved = existing[rel]
            saved['enable'] = 'X'
            if saved.get('strength') in (None, ''):
                saved.update(model_row_defaults(saved))
            row = [saved.get(name.casefold()) for name in fields]
        else:
            saved = dict(
                name='?', version='?', folder=directory, filename=rel.name,
                size=path.stat().st_size, hash=sha256(path) if not args.dry_run else None,
                link='?', enable='X', **model_row_defaults({'folder': directory}),
            )
            row = [saved.get(name.casefold()) for name in fields]
        rows.append(row)
        print(f'RECORD {rel}')
    for rel in sorted(set(existing) - set(files)):
        if in_folder(rel.parent, folder):
            print(f'OMIT {rel}')
    if args.dry_run:
        return 0
    preserve = folder is not None and destination.exists()
    workbook = load_workbook(destination, keep_links=False) if preserve else Workbook()
    try:
        sheet = workbook.worksheets[0]
        if preserve:
            for number in reversed(scoped_rows):
                sheet.delete_rows(number)
        else:
            sheet.append(fields)
        for row in rows:
            sheet.append([None] * offset + row if preserve else row)
            # Preserve literal text even when a filename starts with "=".
            for cell in sheet[sheet.max_row]:
                if isinstance(cell.value, str):
                    cell.data_type = 's'
        with tempfile.TemporaryDirectory(prefix='.model-record-', dir=destination.parent) as tmp:
            staged = Path(tmp) / 'catalog.xlsx'
            workbook.save(staged)
            load_manifest(staged, allow_empty=True, folder=folder)
            os.replace(staged, destination)
    finally:
        workbook.close()
    return 0


@dataclass
class ModelPlan:
    """Selected downloads, extra files to delete and existing size matches."""

    downloads: list[tuple[Model, str]]
    deletions: list[PurePosixPath]
    matches: int
    errors: list[str] = field(default_factory=list)


def preflight_downloads(downloads):
    """Check optional dependencies and credentials before deletions."""
    if downloads:
        try:
            import httpx
        except ImportError:
            raise RuntimeError('downloads require httpx; install it in the venv') from None
    # Validate fallback credentials before changing files. Never print token values.
    for key in {token_key(model.url) for model, _ in downloads} - {None}:
        if not (CLI_TOKENS.get().get(key) or os.environ.get(key)):
            load_token_file(Path(__file__).resolve().parent.parent)
            break


def validate_disk_layout(catalog, enabled_models, files, directories):
    """Guard against partial-file, directory and filename collisions."""
    reserved = {
        partial
        for relative in enabled_models
        for partial in partial_paths(relative)
    }
    if (
        reserved & set(catalog)
        or reserved & directories
        or any(parent in reserved for relative in catalog for parent in relative.parents)
    ):
        raise ValueError('partial download path conflicts with catalog or directory')
    for relative in enabled_models:
        if relative in directories or any(parent in files for parent in relative.parents):
            raise ValueError(f'file/directory conflict on disk: {relative}')


def verify_models(root, models, files, dry_run, skip_sha=False, only_models=False):
    """Read-only verification with optional extension filtering and hash skipping."""
    if only_models:
        models = {rel: model for rel, model in models.items()
                  if rel.suffix.lower() in MODEL_EXTENSIONS}
        files = {rel: path for rel, path in files.items()
                 if rel.suffix.lower() in MODEL_EXTENSIONS}
    # Dry run lists the plan without reading or validating file contents.
    if dry_run:
        print(f'VERIFY (DRY RUN): {root}', flush=True)
        present = sorted(set(models) & set(files))
        missing = sorted(set(models) - set(files))
        extras = sorted(set(files) - set(models))
        for rel in present:
            print(f'VERIFY   {rel}', flush=True)
        for rel in missing:
            print(f'MISSING  {rel}', flush=True)
        for rel in extras:
            print(f'EXTRA    {rel}', flush=True)
        print(f'{len(present)} files to verify, {len(missing)} missing, {len(extras)} extra files', flush=True)
        return 0
    # Read-only check of the entire mirror, including unexpected files.
    print(f'VERIFY: {root}', flush=True)
    invalid = 0
    for rel, model in sorted(models.items()):
        reason = problem(model, files.get(rel), not skip_sha)
        if reason:
            print(f'INVALID  {rel} ({reason})', flush=True)
            invalid += 1
        else:
            print(f'OK       {rel}', flush=True)
    extras = sorted(set(files) - set(models))
    for rel in extras:
        print(f'EXTRA    {rel}', flush=True)
    print(f'{len(models) - invalid} valid, {invalid} missing or invalid, {len(extras)} extra files', flush=True)
    return 1 if invalid or extras else 0

def plan_changes(args, models, files):
    """Determine downloads and extras without modifying the filesystem."""
    downloads, deletions, errors = [], [], []
    matches = 0
    for rel, model in sorted(models.items()):
        try:
            reason = problem(model, files.get(rel), False)
            if not reason:
                matches += 1
            elif args.command in ('update', 'add'):
                if model.url == '?':
                    raise ValueError(f'{reason}; missing download link (Link = ?)')
                downloads.append((model, reason))
        except (OSError, ValueError, RuntimeError) as error:
            if args.command != 'update':
                if isinstance(error, ValueError):
                    raise ValueError(f'{rel}: {error}') from None
                raise
            errors.append(f'{rel}: {error}')
    if args.command in ('update', 'remove'):
        # Preserve resume files for downloads included in this plan.
        keep = {p for model, _ in downloads for p in partial_paths(model.path)}
        deletions = sorted(set(files) - set(models) - keep)
    # Schedule smaller models first, with deterministic path ordering for ties.
    downloads.sort(key=lambda item: (item[0].size, item[0].path))
    return ModelPlan(downloads, deletions, matches, errors)


def show_plan(args, root, plan):
    """Display the selected operations and their aggregate counts."""
    downloads, deletions, matches = plan.downloads, plan.deletions, plan.matches
    print(f'{args.command.upper()}{" (DRY RUN)" if args.dry_run else ""}: {root}', flush=True)
    print(f'{matches} matches, {len(downloads)} downloads, {len(deletions)} deletions', flush=True)
    for model, reason in downloads:
        print(f'DOWNLOAD {model.path} ({reason})', flush=True)
    for rel in deletions:
        print(f'DELETE   {rel}', flush=True)

def download_error_detail(error):
    """Report known-safe errors without including request URLs or tokens."""
    detail = type(error).__name__
    if isinstance(error, ValueError):
        message = str(error)
        safe_messages = {
            'unsafe download redirect',
            'ZIP contains no file of expected size',
            'ZIP contains no file with expected SHA-256',
            'extracted model larger than expected',
            'download SHA-256 mismatch',
        }
        if message in safe_messages:
            detail += f': {message}'
        elif (
            message.startswith('download size mismatch (expected ')
            and message.endswith(' bytes)')
            and message.removeprefix('download size mismatch (expected ')
                .removesuffix(' bytes)').replace(' bytes, got ', '').isdigit()
        ):
            detail += f': {message}'
    elif isinstance(error, DownloadError):
        detail += f': {error}'
    elif isinstance(getattr(error, 'code', None), int):
        detail += f': HTTP {error.code}'
    return detail


def run_downloads(args, root, plan):
    """Execute concurrent downloads with the existing progress reporting."""
    downloads, deletions, matches = plan.downloads, plan.deletions, plan.matches
    # Serialize terminal rendering and shared progress counters across model workers.
    lock = threading.Lock()
    active = {}
    finished = 0
    successful_bytes = 0
    planned_bytes = sum(model.size for model, _ in downloads)
    tty = sys.stderr.isatty()
    drawn = 0

    def clear():
        nonlocal drawn
        if tty and drawn:
            sys.stderr.write(f'\x1b[{drawn}A\x1b[J')
            drawn = 0

    def render():
        nonlocal drawn
        if not tty:
            return
        lines = [entry[0] for entry in active.values()]
        # Archive payload sizes may differ from catalog sizes, so aggregate progress is estimated.
        estimated = successful_bytes + sum(entry[1] * entry[3] for entry in active.values())
        speed = sum(entry[2] for entry in active.values())
        fraction = min(estimated / planned_bytes, 1) if planned_bytes else 1
        lines.append(f'TOTAL (estimated): {fraction:.1%} | {speed:.1f} MiB/s | {finished}/{len(downloads)} finished')
        width = shutil.get_terminal_size((100, 24)).columns
        for line in lines:
            sys.stderr.write(line[:max(1, width - 1)] + '\n')
        sys.stderr.flush()
        drawn = len(lines)

    sizes = {model.path: model.size for model, _ in downloads}
    def progress(path, line, fraction, speed):
        with lock:
            if not tty:
                print(line, file=sys.stderr, flush=True)
                return
            clear()
            active[path] = (line, fraction, speed, sizes[path])
            render()

    def finish(model, message, success):
        nonlocal finished, successful_bytes
        with lock:
            clear()
            active.pop(model.path, None)
            finished += 1
            if success:
                successful_bytes += model.size
            print(message, file=sys.stderr, flush=True)
            if finished < len(downloads):
                render()

    failures = 0
    with ThreadPoolExecutor(max_workers=args.parallel_downloads) as pool:
        futures = {pool.submit(copy_context().run, download, model, root,
                               args.connections_per_download, progress): model
                   for model, _ in downloads}
        for future in as_completed(futures):
            model = futures[future]
            try:
                future.result()
                finish(model, f'COMPLETE {model.path}', True)
                continue
            except Exception as error:
                failures += 1
                detail = download_error_detail(error)
                finish(model, f'Error: download failed for {model.path}: {detail}', False)
    print(f'{matches} matches, {len(downloads) - failures} downloads completed, {failures} failed, {len(deletions)} deletions', flush=True)
    if failures:
        return 1
    return 0



CIVITAI_FOLDERS = {
    'checkpoint': 'checkpoints', 'lora': 'loras', 'locon': 'loras',
    'dora': 'loras', 'textualinversion': 'embeddings',
    'hypernetwork': 'hypernetworks', 'controlnet': 'controlnet',
    'vae': 'vae', 'upscaler': 'upscale_models', 'motionmodule': 'animatediff_models',
    'poses': 'poses', 'wildcards': 'wildcards', 'clip': 'clip',
}


def civitai_strength(client, hostname, version, headers):
    """Read the exact version's structured setting, when Civitai exposes it."""
    import httpx
    settings = version.get('settings')
    if not isinstance(settings, dict):
        model_id = str(version.get('modelId', ''))
        if not model_id.isdecimal():
            return None
        try:
            response = client.get(f'https://{hostname}/models/{model_id}', headers={
                'Accept': 'text/html', 'User-Agent': headers['User-Agent'],
            })
            if response.status_code != 200:
                return None
            match = re.search(r'<script[^>]*\bid="__NEXT_DATA__"[^>]*>(.*?)</script>',
                              response.text, re.DOTALL)
            if not match:
                return None
            page = json.loads(match[1])['props']['pageProps']['trpcState']['json']
            for query in page['queries']:
                if query['queryKey'][0] == ['model', 'getById']:
                    for candidate in query['state']['data']['modelVersions']:
                        if candidate['id'] == version['id']:
                            settings = candidate.get('settings')
        except (ValueError, KeyError, TypeError, IndexError):
            return None
        except httpx.HTTPError:
            return None
    strength = settings.get('strength') if isinstance(settings, dict) else None
    return strength if type(strength) in (int, float) and math.isfinite(strength) else None


def civitai_metadata(url):
    """Resolve a direct Civitai download to its exact version and model metadata."""
    import httpx
    parsed = urlsplit(url)
    if token_key(url) != 'TOKEN_CA':
        return None
    match = re.fullmatch(r'/api/download/models/([0-9]+)/?', parsed.path)
    if not match:
        raise ValueError('Civitai direct download URL required (/api/download/models/ID)')
    if parsed.scheme != 'https' or parsed.username is not None or parsed.password is not None:
        raise ValueError('unsafe Civitai download URL')
    endpoint = f'https://{parsed.hostname}/api/v1/model-versions/{match[1]}'
    headers = {'Accept': 'application/json', 'User-Agent': 'comfy-model-sync/0.1'}
    token = auth_token(endpoint)
    if token:
        headers['Authorization'] = f'Bearer {token}'
    try:
        with httpx.Client(timeout=30.0, follow_redirects=False, trust_env=False) as client:
            response = client.get(endpoint, headers=headers)
            if response.status_code != 200:
                raise DownloadError(f'Civitai API HTTP {response.status_code}')
            version = response.json()
            if not isinstance(version, dict) or str(version.get('id')) != match[1]:
                raise ValueError('invalid Civitai version metadata')
            model = version.get('model') or {}
            if not model.get('name') or not model.get('type'):
                model_id = str(version.get('modelId', ''))
                if not model_id.isdecimal():
                    raise ValueError('missing Civitai model ID')
                response = client.get(f'https://{parsed.hostname}/api/v1/models/{model_id}', headers=headers)
                if response.status_code != 200:
                    raise DownloadError(f'Civitai model API HTTP {response.status_code}')
                model = response.json()
            folder = CIVITAI_FOLDERS.get(str(model.get('type', '')).casefold())
            strength = civitai_strength(client, parsed.hostname, version, headers) if folder == 'loras' else None
    except (httpx.HTTPError, ValueError):
        raise DownloadError('cannot retrieve Civitai model metadata') from None
    if folder is None:
        raise ValueError(f'unsupported Civitai model type: {model.get("type")}')
    name, version_name = model.get('name'), version.get('name')
    if not isinstance(name, str) or not name.strip() or not isinstance(version_name, str) or not version_name.strip():
        raise ValueError('missing Civitai model name or version')
    # Preserve the original URL and its file-selection query parameters.
    # Inspect the actual response rather than guessing which variant it serves.
    metadata = compile_direct_model(url)
    files = [f for f in version.get('files', []) if f.get('name') == metadata['filename']]
    if not files:
        raise ValueError('downloaded filename absent from Civitai version metadata')
    hashes = [str((f.get('hashes') or {}).get('SHA256', '')).lower() for f in files]
    if any(hashes) and metadata['hash'].lower() not in hashes:
        raise ValueError('Civitai SHA-256 differs from API metadata')
    metadata.update(name=name, version=version_name, folder=folder)
    if folder == 'loras':
        metadata['strength'] = 1 if strength is None else strength
    words = version.get('trainedWords')
    if isinstance(words, list):
        prompts = [word.strip() for word in words if isinstance(word, str) and word.strip()]
        metadata.update({f'prompt {number}': prompt for number, prompt in enumerate(prompts[:4], 1)})
    return metadata


def compile_model(url):
    """Compile a direct download, enriching Civitai links through its API."""
    metadata = civitai_metadata(url)
    return metadata if metadata is not None else compile_direct_model(url)


def compile_direct_model(url):
    """Stream a direct model payload to discover filename, size and digest."""
    import httpx
    headers = {'User-Agent': 'comfy-model-sync/0.1', 'Accept-Encoding': 'identity'}
    token = auth_token(url)
    if token:
        headers['Authorization'] = f'Bearer {token}'
    digest = hashlib.sha256()
    size = 0
    with httpx.Client(timeout=httpx.Timeout(connect=10.0, read=READ_IDLE_TIMEOUT,
                                            write=10.0, pool=10.0),
                      follow_redirects=False, trust_env=False) as client:
        try:
            with closing(stream(client, url, headers)) as response:
                if response.status_code != 200:
                    raise DownloadError(f'HTTP {response.status_code}')
                kind = response.headers.get('content-type', '').split(';')[0].lower()
                if kind.startswith('text/') or kind in ('application/json', 'application/zip',
                                                       'application/x-zip-compressed'):
                    raise DownloadError('direct binary model download required')
                disposition = Message()
                disposition['Content-Disposition'] = response.headers.get('content-disposition', '')
                filename = disposition.get_filename() or unquote(urlsplit(str(response.url)).path.rsplit('/', 1)[-1])
                relative_path('', filename)
                if Path(filename).suffix.lower() not in MODEL_EXTENSIONS:
                    raise DownloadError('cannot identify a supported model filename')
                for data in response.iter_raw(CHUNK):
                    digest.update(data)
                    size += len(data)
                length = response.headers.get('content-length', '')
                if not size or (length.isdecimal() and size != int(length)):
                    raise DownloadError('empty or incomplete model response')
        except httpx.HTTPError:
            raise DownloadError('model metadata download failed') from None
    return {'name': Path(filename).stem, 'version': '?', 'filename': filename,
            'size': size, 'hash': digest.hexdigest(), 'enable': ''}


def model_row_defaults(row):
    if str(row.get('folder') or '').strip().split('/')[0].casefold() == 'loras':
        return {'strength': 1}
    return {}


def compile_model_catalog(args):
    folder = getattr(args, 'folder', None)

    return compile_catalog(
        args, FIELDS, compile_model,
        lambda path: load_manifest(path, allow_empty=folder is not None, folder=folder),
        optional_fields=OPTIONAL_FIELDS, legacy_field_pattern=LEGACY_PROMPT_PATTERN,
        fixed_optional_fields=True, row_defaults=model_row_defaults,
        row_filter=(lambda row: not row.get('folder') or in_folder(row['folder'], folder))
        if folder else None,
        prefilled_fields=('folder',) if folder else (),
    )


def run(args):
    """Dispatch the requested mode and perform preflight before modifying files."""
    if args.command == 'check' and args.dry_run:
        return 0
    if args.database.suffix.lower() != '.xlsx':
        raise ValueError('manifest must have the .xlsx extension')
    if args.command == 'compile':
        compile_model_catalog(args)
        return 0
    if args.command == 'record':
        return record(args)
    folder = getattr(args, 'folder', None)
    manifest = args.database.resolve(strict=True)
    if args.command == 'check':
        catalog = load_manifest(manifest, allow_empty=folder is not None, folder=folder)
        enabled = sum(model.enabled for model in catalog.values())
        print(f'CHECK: {manifest}', flush=True)
        print(f'XLSX valid: {len(catalog)} entries, {enabled} enabled, {len(catalog) - enabled} disabled', flush=True)
        return 0
    root = args.models_dir.resolve()
    if root == Path(root.anchor) or root == Path.home().resolve() or root == Path.cwd().resolve():
        raise ValueError('refusing root, home or current working directory as models root')
    if manifest.is_relative_to(root):
        raise ValueError('XLSX must be outside the models directory')
    if args.command == 'update':
        candidates = compile_model_catalog(args)
        if candidates and args.dry_run:
            print('Update plan deferred until link-only rows are compiled.')
            return 0
    catalog = load_manifest(manifest, allow_empty=folder is not None, folder=folder)
    # Disabled rows are excluded from the desired mirror but still reserve catalog paths.
    models = {rel: model for rel, model in catalog.items() if model.enabled}
    files, dirs = scan(root, folder)
    if not catalog and files and args.command in ('update', 'remove'):
        raise ValueError('empty folder catalog refused as a deletion safeguard')
    if args.command == 'verify' and args.only_models:
        # Non-model entries are outside the comparison, but retain filesystem
        # safety checks for model paths (including non-model parent-file conflicts).
        model_catalog = {rel: model for rel, model in catalog.items()
                         if rel.suffix.lower() in MODEL_EXTENSIONS}
        validate_disk_layout(model_catalog,
                             {rel: model for rel, model in models.items() if rel in model_catalog},
                             files, dirs)
    else:
        validate_disk_layout(catalog, models, files, dirs)
    if args.command == 'verify':
        return verify_models(root, models, files, args.dry_run,
                             skip_sha=args.skip_sha, only_models=args.only_models)

    plan = plan_changes(args, models, files)
    show_plan(args, root, plan)
    for error in plan.errors:
        print(f'Error: {error}', file=sys.stderr, flush=True)
    if args.dry_run:
        return int(bool(plan.errors))
    if args.command != 'update':
        preflight_downloads(plan.downloads)
        for rel in plan.deletions:
            files[rel].unlink()
        return run_downloads(args, root, plan)

    # Isolate preflight failures so unrelated downloads can still proceed.
    ready = []
    for item in plan.downloads:
        model, _ = item
        try:
            preflight_downloads([item])
        except (OSError, ValueError, RuntimeError) as error:
            message = f'{model.path}: {error}'
            plan.errors.append(message)
            print(f'Error: {message}', file=sys.stderr, flush=True)
        else:
            ready.append(item)
    plan.downloads = ready

    # Keep the existing safety guarantee: an incomplete download plan does not
    # authorize deleting extras. Independent, valid downloads can still run.
    deleted = []
    if plan.errors:
        if plan.deletions:
            print(f'SKIPPED {len(plan.deletions)} deletions: incomplete download plan',
                  file=sys.stderr, flush=True)
    else:
        for rel in plan.deletions:
            try:
                files[rel].unlink()
            except OSError as error:
                message = f'delete {rel}: {error}'
                plan.errors.append(message)
                print(f'Error: {message}', file=sys.stderr, flush=True)
            else:
                deleted.append(rel)
    plan.deletions = deleted
    status = run_downloads(args, root, plan)
    if plan.errors:
        print(f'{len(plan.errors)} planning, preflight or deletion errors', flush=True)
    return int(bool(status or plan.errors))


def discover_db(script_dir):
    """Locate the unique database directory adjacent to the repository."""
    databases = sorted(p for p in script_dir.parent.glob('comfy-db*') if p.is_dir())
    if len(databases) != 1:
        raise ValueError(f'expected exactly one comfy-db* directory; found {len(databases)}')
    return databases[0]


def discover_database(script_dir):
    """Return the default model catalog path."""
    return discover_db(script_dir) / 'model-db.xlsx'


def resolve_defaults(args):
    """Resolve omitted catalog and model directory arguments."""
    script_dir = Path(__file__).resolve().parent.parent
    if args.database is None:
        args.database = discover_database(script_dir)
    if args.command not in ('check', 'compile') and args.models_dir is None:
        args.models_dir = script_dir.parent / 'comfy-models'
        if not args.models_dir.is_dir():
            raise ValueError(f'default models directory does not exist or is not a directory: {args.models_dir}; specify --directory')
    return args


def main(argv=None):
    """Parse CLI options and report expected failures with a nonzero exit status."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            'Credentials: --token for a provider, then TOKEN_CA and TOKEN_HF in the environment, or '
            'token-db.env in a unique ../comfy-db* directory relative to the script.'
        ),
    )
    parser.add_argument(
        'command',
        choices=('update', 'add', 'remove', 'verify', 'check', 'record', 'compile'),
        help='verify checks model files; check validates XLSX; compile completes link-only rows',
    )
    parser.add_argument(
        'folder', nargs='?', metavar='FOLDER',
        help='limit the operation to one top-level models folder and its subdirectories',
    )
    parser.add_argument(
        '--database', type=Path,
        help='XLSX manifest (default: model-db.xlsx in unique ../comfy-db* directory relative to script)',
    )
    parser.add_argument(
        '--directory', dest='models_dir', type=Path,
        help='dedicated models root (default: ../comfy-models relative to script)',
    )
    parser.add_argument(
        '--dry-run', action='store_true',
        help='print the plan without writes, downloads or hash checks; check --dry-run does nothing',
    )
    parser.add_argument('--skip-sha', action='store_true',
                        help='verify only: check presence and size without computing SHA-256')
    parser.add_argument('--only-models', action='store_true',
                        help='verify only: compare files with supported model extensions only')
    parser.add_argument(
        '--token', metavar='TOKEN', action='append', default=[],
        help='override authentication for Civitai or Hugging Face (hf_ prefix; '
             'optional ca: or hf: prefix to select provider; repeat for both)',
    )
    parser.add_argument('--parallel-downloads', type=int, default=8)
    parser.add_argument('--connections-per-download', type=int, default=4)
    args = parser.parse_intermixed_args(argv)
    if args.folder is not None:
        if not re.fullmatch(r'[A-Za-z0-9_-]+', args.folder):
            parser.error('FOLDER must be a top-level models directory name')
        args.folder = args.folder.lower()
    if args.command != 'verify' and (args.skip_sha or args.only_models):
        parser.error('--skip-sha and --only-models are only supported with verify')
    if min(args.parallel_downloads, args.connections_per_download) < 1:
        parser.error('download concurrency must be positive')
    if args.command == 'check' and args.dry_run:
        return 0
    if args.token and args.command not in ('add', 'update', 'compile'):
        parser.error('--token is only supported with add, update and compile')
    try:
        explicit_tokens = parse_cli_tokens(args.token)
    except ValueError as e:
        parser.error(str(e))
    auth = CLI_TOKENS.set(explicit_tokens)
    try:
        return run(resolve_defaults(args))
    except (OSError, ValueError, BadZipFile, ParseError, RuntimeError) as e:
        print(f'Error: {e}', file=sys.stderr)
        return 1
    finally:
        CLI_TOKENS.reset(auth)

if __name__ == '__main__':
    sys.exit(main())
