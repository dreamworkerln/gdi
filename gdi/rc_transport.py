"""Scoped native rclone RC transport over a private authenticated Unix socket."""

import base64
from datetime import datetime, timezone
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote

from gdi.branches import directory_ref
from gdi.git import GdiError
from gdi.transport import Rclone
from gdi.diagnostics import rc_call, subprocess_call
from gdi.diagnostics import note


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path, timeout=180):
        super().__init__('localhost', timeout=timeout)
        self.path = str(path)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        try:
            self.sock.connect(self.path)
        except BaseException:
            self.sock.close()
            raise


class RcError(GdiError):
    def __init__(self, status, detail):
        self.status = status
        super().__init__(f'RC HTTP {status}: {detail[:2000]}')


class RcServer:
    def __init__(self, *, executable='rclone', timeout=None, trace_path=None, options=None, network=None):
        self.executable = executable
        self.timeout = timeout
        self.process = None
        self.temporary = None
        self.errors = None
        self.events = []
        self.closed = False
        self.trace_path = Path(trace_path) if trace_path else None
        self.trace = None
        self.options = options or {}
        from .network import NetworkRoutes
        self.network = network if network is not None else NetworkRoutes()
        self.network_route = None
        self.lock = threading.RLock()
        self.profile_call = None
        self.profile_result = None
        self.password = secrets.token_urlsafe(32)
        self.authorization = 'Basic ' + base64.b64encode(
            ('gdi:' + self.password).encode()).decode()

    def __enter__(self):
        self.closed = False
        if self.network_route is None:
            self.network_route = next(route for route in self.network.routes() if self.network.available(route))
        if self.trace_path is not None:
            self.trace_path.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(self.trace_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            self.trace = os.fdopen(descriptor, 'a', encoding='utf-8')
        from .rclone_policy import diagnostic_log, flags
        self.log_path, self.log_line = diagnostic_log(getattr(self.network, 'log_kind', 'cli'))
        self.temporary = tempfile.TemporaryDirectory(prefix='gdi-rc-')
        self.directory = Path(self.temporary.name)
        self.path = self.directory / 'rc.sock'
        self.errors = (self.directory / 'stderr').open('w+')
        self.error_lock = threading.Lock()
        # Do not inherit RC listeners, auth, files or browser settings.
        environment = {key: value for key, value in self.network.environment(self.network_route).items()
                       if not key.startswith('RCLONE_RC_')}
        environment.update(RCLONE_RC_USER='gdi', RCLONE_RC_PASS=self.password)
        args = [self.executable, 'rcd', *flags(self.options), '--rc-addr', str(self.path), '--rc-serve',
                '--contimeout', str(self.options.get('connect_timeout_seconds', 20)) + 's',
                '--timeout', str(self.options.get('timeout_seconds', 180)) + 's',
                '--retries', str(self.options.get('retries', 1)),
                '--low-level-retries', str(self.options.get('low_level_retries', 1)),
                '--rc-server-read-timeout', '0', '--rc-server-write-timeout', '0']
        started = time.monotonic()
        self.record({'event': 'process_start', 'argv': args})
        self.profile_call = subprocess_call(args)
        self.profile_result = self.profile_call.__enter__()
        try:
            if not sys.platform.startswith('linux'):
                raise GdiError('native RC requires Linux parent-death protection; use GDI_TRANSPORT=cli')
            child = str(Path(__file__).with_name('rc_child.py'))
            self.process = subprocess.Popen([sys.executable, child, str(os.getpid()), *args],
                                            env=environment, stdout=subprocess.DEVNULL,
                                            stderr=subprocess.PIPE)
            def consume_errors():
                for raw in iter(self.process.stderr.readline, b''):
                    line = raw.decode('utf-8', errors='replace').replace(self.password, '[redacted]')
                    self.log_line(line)
                    # Startup diagnostics are bounded independently of persistent logs.
                    with self.error_lock:
                        if self.errors.tell() < 16000:
                            self.errors.write(line[:16000])
                            self.errors.flush()
            self.error_thread = threading.Thread(target=consume_errors, daemon=True)
            self.error_thread.start()
            deadline = time.monotonic() + 10
            while not self.path.exists():
                if self.process.poll() is not None or time.monotonic() > deadline:
                    with self.error_lock:
                        self.errors.seek(0)
                        detail = self.errors.read(2000).replace(self.password, '[redacted]')
                    raise GdiError('RC startup failed: ' + detail + f"; rclone log: {self.log_path}")
                time.sleep(0.02)
            self.record({'event': 'process_ready', 'seconds': time.monotonic() - started})
            return self
        except BaseException as error:
            self.profile_result['error'] = error
            self.record({'event': 'process_startup_failure', 'error': type(error).__name__})
            self.close()
            raise

    def record(self, value):
        value = {'time': datetime.now(timezone.utc).isoformat(), **value}
        self.events.append(value)
        if hasattr(self, 'log_line') and value['event'] in ('rc_start', 'rc_finish'):
            self.log_line(json.dumps({key: item for key, item in value.items() if key != 'parameters'}))
        if self.trace is not None:
            self.trace.write(json.dumps(value, ensure_ascii=False) + '\n')
            self.trace.flush()

    def __exit__(self, *args):
        self.close()

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.process is not None:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=5)
            if hasattr(self, 'error_thread'):
                self.error_thread.join()
                self.process.stderr.close()
            self.record({'event': 'process_finish', 'returncode': self.process.returncode})
            self.profile_result['result'] = subprocess.CompletedProcess(
                [self.executable, 'rcd'], self.process.returncode, '', '')
        if self.profile_call is not None:
            self.profile_call.__exit__(None, None, None)
            self.profile_call = None
        if self.errors is not None:
            self.errors.close()
            self.errors = None
        if self.temporary is not None:
            self.temporary.cleanup()
            self.temporary = None
        if self.trace is not None:
            self.trace.close()
            self.trace = None

    def transport(self, url):
        return RcTransport(url, self)

    def request(self, route, value=None, *, get=False):
        # Serialize cache resets with operations, including worker log publication.
        with self.lock:
            if not get and not route.startswith(('/operations/', '/sync/')):
                return self._single_request(route, value)
            return self.network.run(lambda network_route: self._routed_request(network_route, route, value, get=get))

    def _use_route(self, route):
        if route != self.network_route:
            self.network_route = route
            # Starting a daemon belongs to the session context. In particular,
            # a request on an unstarted server must not spawn an orphan process.
            if self.process is not None:
                self.close()
                self.__enter__()

    def _routed_request(self, network_route, route, value, *, get=False):
        self._use_route(network_route)
        if not get and route.startswith(('/operations/', '/sync/')):
            # Default to one attempt on this route; explicit retry settings
            # still apply. A network failure can select a different route.
            config = {'Retries': self.options.get('retries', 1),
                      'LowLevelRetries': self.options.get('low_level_retries', 1)}
            value = {**(value or {}), '_config': {**config, **(value or {}).get('_config', {})}}
        return self._single_request(route, value, get=get)

    def _single_request(self, route, value=None, *, get=False):
        with rc_call('read' if get else route.lstrip('/'), value) as profile:
            return self._request(route, value, get=get, profile=profile)

    def transfer(self, route, value, label, total=None):
        with self.lock:
            def attempt(network_route):
                self._use_route(network_route)
                config = {'Retries': self.options.get('retries', 1),
                          'LowLevelRetries': self.options.get('low_level_retries', 1)}
                parameters = {**value, '_config': {**config, **value.get('_config', {})}}
                return self._transfer(route, parameters, label, total)
            return self.network.run(attempt)

    def _transfer(self, route, value, label, total=None):
        from .diagnostics import TransferProgress
        import uuid
        # Keep the cache/transfer lock for the whole job; polling uses the same
        # thread and reentrant lock, so worker publication cannot clear its Fs.
        with self.lock:
            group = 'gdi/' + uuid.uuid4().hex
            progress = TransferProgress(label, total)
            jid, error = None, None
            try:
                job = self._single_request(route, {**value, '_async': True, '_group': group})
                jid = job.get('jobid')
                if type(jid) is not int:
                    raise GdiError('invalid RC asynchronous job identity')
                while True:
                    status = self._single_request('/job/status', {'jobid': jid})
                    # These calls are local to the daemon, not Drive API requests.
                    stats = self._single_request('/core/stats', {'group': group})
                    progress.update(stats, final=status.get('finished') is True and status.get('success') is True)
                    if status.get('finished') is True:
                        if status.get('success') is not True:
                            raise RcError(500, str(status.get('error', 'transfer failed')).replace(self.password, '[redacted]'))
                        return status.get('output', {})
                    time.sleep(.5)
            except BaseException as exc:
                error = type(exc).__name__
                if type(jid) is int:
                    try:
                        self._single_request('/job/stop', {'jobid': jid})
                    except (GdiError, OSError):
                        pass
                raise
            finally:
                progress.finish(error)

    def _request(self, route, value=None, *, get=False, profile=None):
        if self.process is None or self.process.poll() is not None:
            raise GdiError('RC process is not running')
        call_id = len(self.events)
        self.record({'event': 'rc_start', 'call_id': call_id,
                            'route': route, 'parameters': value})
        started = time.monotonic()
        # Native transfers send their HTTP response only after the entire copy.
        # Do not turn the metadata deadline into a size limit for large bundles:
        # transfer progress/idle deadlines are enforced by rclone itself.
        timeout = self.timeout
        if timeout is None and route not in ('/sync/copy', '/operations/copyfile'):
            timeout = max(180, self.options.get('timeout_seconds', 180) + 30)
        connection = UnixHTTP(self.path, timeout)
        status, error = None, None
        try:
            connection.request('GET' if get else 'POST', route,
                               None if get else json.dumps(value or {}),
                               {'Content-Type': 'application/json',
                                'Authorization': self.authorization})
            response = connection.getresponse()
            status = response.status
            profile['status'] = status
            # GET is used only for bounded metadata, never bundles/artifacts.
            raw = response.read(1024 * 1024 + 1) if get else response.read()
            if status != 200:
                detail = raw.decode('utf-8', errors='replace').replace(self.password, '[redacted]')
                raise RcError(status, detail + f"; rclone log: {self.log_path}")
            if get:
                if len(raw) > 1024 * 1024:
                    raise GdiError('metadata exceeds 1 MiB')
                return raw
            try:
                data = json.loads(raw)
            except ValueError as exc:
                raise GdiError('invalid RC response JSON') from exc
            if not isinstance(data, dict):
                raise GdiError('invalid RC response')
            return data
        except BaseException as exc:
            error = type(exc).__name__
            raise
        finally:
            connection.close()
            self.record({'event': 'rc_finish', 'call_id': call_id,
                                'seconds': time.monotonic() - started,
                                'status': status, 'error': error})


def relative_path(path, *, empty=False):
    if (not isinstance(path, str) or not path and not empty or
            path and any(part in ('', '.', '..') for part in path.split('/')) or
            '\\' in path or any(ord(char) < 32 or ord(char) == 127 for char in path)):
        raise GdiError('invalid RC relative path')
    return path


class RcTransport(Rclone):
    def __init__(self, url, server):
        super().__init__(url)
        self.server = server

    def call(self, *args, **kwargs):
        raise AssertionError('native RC transport must not spawn CLI commands')

    def api(self, endpoint, **value):
        return self.server.request('/' + endpoint, value)

    def transfer_api(self, endpoint, *, label='transfer', total=None, **value):
        from .diagnostics import transfer_progress_enabled
        if not transfer_progress_enabled():
            return self.api(endpoint, **value)
        return self.server.transfer('/' + endpoint, value, label, total)

    def mkdir(self, relative):
        self.api('operations/mkdir', fs=self.url, remote=relative_path(relative, empty=True))

    def list(self, relative, *, recursive=False):
        relative_path(relative, empty=True)
        data = self.api('operations/list', fs=self.url, remote=relative,
                        opt={'recurse': recursive, 'noModTime': True, 'noMimeType': True}).get('list')
        if not isinstance(data, list) or any(not isinstance(item, dict) or
                not isinstance(item.get('Path'), str) or type(item.get('IsDir')) is not bool
                for item in data):
            raise GdiError('invalid RC directory listing')
        prefix = relative + '/' if relative else ''
        result = []
        for item in data:
            if not item['Path'].startswith(prefix):
                raise GdiError('RC listing path outside requested directory')
            result.append({**item, 'Path': item['Path'][len(prefix):]})
        names = [item['Path'] for item in result]
        if len(names) != len(set(names)):
            raise GdiError('duplicate paths on remote')
        return result

    def read(self, relative):
        relative_path(relative)
        with self.server.lock:
            if relative == 'repository.json':
                # Drive backends retain folder IDs inside cached Fs objects.
                # A new Fs resolves the current path rather than the renamed folder.
                self.api('fscache/clear')
            return self.server.request('/' + quote('[' + self.url + ']/' + relative, safe='/'),
                                       {'fs': self.url, 'remote': relative}, get=True)

    def publication_listing(self, ref):
        from .branches import branch_directory
        branch = branch_directory(ref)
        # Check immediate folder names first: listing a duplicate branch folder
        # directly could silently select just one of its Drive IDs.
        parents = self.list('branches')
        selected = [item for item in parents if item['Path'] == branch]
        if not selected:
            return []
        if selected[0]['IsDir'] is not True:
            raise GdiError('publication branch must be a directory')
        rows = self.list('branches/' + branch)
        return [{**item, 'Path': branch + '/' + item['Path']} for item in rows]

    def read_optional(self, relative):
        relative_path(relative)
        try:
            return self.read(relative)
        except RcError as exc:
            if exc.status == 404:
                return None
            raise

    def update_head(self, source, relative):
        from .transport import validate_head_path
        validate_head_path(relative)
        source = Path(source).resolve(strict=True)
        self.transfer_api('operations/copyfile', label='publish branch pointer',
            srcFs=str(source.parent), srcRemote=source.name, dstFs=self.url, dstRemote=relative,
            _config={'IgnoreTimes': True})

    def packet_exists(self, relative):
        from .transport import validate_packet_path
        validate_packet_path(relative)
        return self.api('operations/stat', fs=self.url, remote=relative,
                        opt={'filesOnly': True}).get('item') is not None

    def move_packet(self, source_url, source_relative, target_relative):
        from .transport import validate_packet_path, validate_url
        from .agent_sync import PUSH_NAME
        validate_url(source_url)
        validate_packet_path(target_relative)
        if (not source_relative.startswith('inbox/') or not PUSH_NAME.fullmatch(source_relative[6:])
                or source_url.split(':', 1)[0] != self.url.split(':', 1)[0]):
            raise GdiError('packet adoption requires an inbox packet on the same backend')
        self.transfer_api('operations/movefile', label='adopt uploaded Git packet',
            srcFs=source_url, srcRemote=source_relative, dstFs=self.url, dstRemote=target_relative,
            _config={'IgnoreTimes': True})

    def update_repository(self, source):
        from .publication import decode, validate_repository
        source = Path(source).resolve(strict=True)
        if validate_repository(decode(source.read_bytes()))['version'] != 4:
            raise GdiError('upgrade requires protocol v4 metadata')
        self.transfer_api('operations/copyfile', label='activate protocol v4', srcFs=str(source.parent),
            srcRemote=source.name, dstFs=self.url, dstRemote='repository.json', _config={'IgnoreTimes': True})

    def delete_packet(self, relative):
        from .transport import validate_packet_path
        validate_packet_path(relative)
        self.api('operations/deletefile', fs=self.url, remote=relative)

    def delete_head(self, relative):
        from .transport import validate_head_path
        validate_head_path(relative)
        self.api('operations/deletefile', fs=self.url, remote=relative)

    def read_many(self, relatives):
        paths = list(relatives)
        if len(paths) != len(set(paths)) or any(not re.fullmatch(
                r'branches/[^/]+/[0-9a-f]{64}\.json', path) for path in paths):
            raise GdiError('invalid batch publication paths')
        for path in paths:
            directory_ref(path.split('/')[1])
        if not paths:
            return {}
        if len(paths) == 1:
            return {paths[0]: self.read(paths[0])}
        note('download publication metadata batch', files=len(paths), paths=paths)
        with tempfile.TemporaryDirectory(prefix='gdi-rc-metadata-') as directory:
            root = Path(directory)
            selection = root / 'files.txt'
            selection.write_text(''.join(path + '\n' for path in paths), encoding='utf-8')
            destination = root / 'snapshot'
            self.transfer_api('sync/copy', label='download metadata', srcFs=self.url, dstFs=str(destination),
                     _config={'NoTraverse': True, 'IgnoreTimes': True},
                     _filter={'FilesFromRaw': [str(selection)]})
            result = {}
            for path in paths:
                source = destination / path
                if source.is_symlink() or not source.is_file():
                    raise GdiError('remote metadata missing: ' + path)
                with source.open('rb') as handle:
                    raw = handle.read(1024 * 1024 + 1)
                if len(raw) > 1024 * 1024:
                    raise GdiError('metadata exceeds 1 MiB')
                result[path] = raw
            return result

    def download(self, relative, target):
        target = Path(target).resolve()
        self.transfer_api('operations/copyfile', label='download ' + relative.rsplit('/', 1)[-1],
                          srcFs=self.url, srcRemote=relative_path(relative),
                 dstFs=str(target.parent), dstRemote=target.name,
                 _config={'IgnoreTimes': True})

    def upload(self, source, relative):
        relative_path(relative)
        source = Path(source).resolve(strict=True)
        note('upload immutable file', path=relative, source_file_bytes=source.stat().st_size)
        with tempfile.TemporaryDirectory(prefix='gdi-rc-upload-') as directory:
            staged = Path(directory) / relative
            staged.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(source, staged)
            except OSError:
                shutil.copyfile(source, staged)
            self.transfer_api('sync/copy', label='upload ' + relative.rsplit('/', 1)[-1],
                              total=source.stat().st_size, srcFs=directory, dstFs=self.url,
                     _config={'NoTraverse': True, 'Immutable': True, 'CheckSum': True})

    def update_advisory(self, source, relative):
        if not re.fullmatch(r'ci/(?:workers/[A-Za-z0-9][A-Za-z0-9_-]{0,63}/(?:status|capabilities)|jobs/[0-9a-f]{32}/status)\.json', relative):
            raise GdiError('only CI advisory snapshots may be overwritten')
        source = Path(source).resolve(strict=True)
        self.transfer_api('operations/copyfile', label='upload ' + relative.rsplit('/', 1)[-1],
                          total=source.stat().st_size, srcFs=str(source.parent), srcRemote=source.name,
                 dstFs=self.url, dstRemote=relative, _config={'IgnoreTimes': True})

    def delete_queue(self, relative):
        if not re.fullmatch(r'ci/queue/[0-9a-f]{32}\.json', relative):
            raise GdiError('only a single CI queue pointer may be removed')
        self.api('operations/deletefile', fs=self.url, remote=relative)

    def delete_notification(self, relative):
        from .agent_sync import PUSH_NAME
        if not (re.fullmatch(r'inbox/[0-9a-f]{32}-[0-9a-f]{64}\.json', relative)
                or relative.startswith('inbox/') and PUSH_NAME.fullmatch(relative[len('inbox/'):])):
            raise GdiError('only a single immutable inbox notification may be removed')
        self.api('operations/deletefile', fs=self.url, remote=relative)

    def delete_bundle(self, relative):
        if not re.fullmatch(r'bundles/[0-9a-f]{64}\.bundle', relative):
            raise GdiError('GC may delete only a single content-addressed bundle')
        self.api('operations/deletefile', fs=self.url, remote=relative)


    def enable_work(self, source):
        from .publication import decode, validate_repository
        before = validate_repository(decode(self.read('repository.json')))
        after = validate_repository(decode(Path(source).read_bytes()))
        if after != {**before, 'work_version': 1}:
            raise GdiError('work activation may only add work_version=1 to the same repository')
        self.transfer_api('operations/copyfile', label='enable work lifecycle',
                          srcFs=str(Path(source).parent), srcRemote=Path(source).name,
                          dstFs=self.url, dstRemote='repository.json', _config={'IgnoreTimes': True})

    def enable_checkpoints(self, source):
        from .publication import decode, validate_repository
        from .publication_checkpoints import CAPABILITY
        before = validate_repository(decode(self.read('repository.json')))
        after = validate_repository(decode(Path(source).read_bytes()))
        if after != {**before, CAPABILITY: 1}:
            raise GdiError('checkpoint activation may only add its capability to the same repository')
        self.transfer_api('operations/copyfile', label='enable publication checkpoints',
                          srcFs=str(Path(source).parent), srcRemote=Path(source).name,
                          dstFs=self.url, dstRemote='repository.json', _config={'IgnoreTimes': True})

    def update_checkpoint(self, source, relative):
        from .transport import validate_checkpoint_path
        validate_checkpoint_path(relative)
        source = Path(source).resolve(strict=True)
        self.transfer_api('operations/copyfile', label='publish metadata checkpoint',
                          srcFs=str(source.parent), srcRemote=source.name,
                          dstFs=self.url, dstRemote=relative, _config={'IgnoreTimes': True})

    def update_agent_export(self, source, relative):
        from .transport import validate_agent_export_path
        validate_agent_export_path(relative)
        source = Path(source).resolve(strict=True)
        self.transfer_api('operations/copyfile', label='publish agent export', total=source.stat().st_size,
                          srcFs=str(source.parent), srcRemote=source.name,
                          dstFs=self.url, dstRemote=relative, _config={'IgnoreTimes': True})

    def delete_publication(self, relative):
        from .transport import validate_publication_path
        validate_publication_path(relative)
        self.api('operations/deletefile', fs=self.url, remote=relative)

    def delete_checkpoint(self, relative):
        from .transport import validate_checkpoint_path
        validate_checkpoint_path(relative)
        self.api('operations/deletefile', fs=self.url, remote=relative)

    def delete_work_manifest(self, relative):
        from .transport import validate_work_manifest_path
        validate_work_manifest_path(relative)
        self.api('operations/deletefile', fs=self.url, remote=relative)

    def remove_work_directory(self, relative):
        from .transport import validate_work_directory
        validate_work_directory(relative)
        self.api('operations/rmdir', fs=self.url, remote=relative)


class TransportSession:
    """Lazy RC process shared only within one command or one worker operation."""

    def __init__(self, *, options=None):
        self.options = options or {}
        from .network import NetworkRoutes
        self.network = NetworkRoutes()
        self.server = None
        self.depth = 0
        self.mode = os.environ.get('GDI_TRANSPORT', 'rc' if sys.platform.startswith('linux') else 'cli')
        if self.mode not in ('cli', 'rc'):
            raise GdiError('GDI_TRANSPORT must be rc or cli')

    def __enter__(self):
        self.depth += 1
        return self

    def __exit__(self, *args):
        self.depth -= 1
        if self.depth == 0:
            self.close()

    def close(self):
        if self.server is not None:
            try:
                self.server.close()
            finally:
                self.server = None

    def __call__(self, url):
        if self.depth == 0:
            raise GdiError('rclone transport used outside its operation lifetime')
        if self.mode == 'cli':
            return Rclone(url, options=self.options, network=self.network)
        # Worker starts its first request on the main operation thread before
        # starting the log publisher. No process is spawned for local-only commands.
        if self.server is None:
            self.server = RcServer(options=self.options, network=self.network)
            self.server.__enter__()
        return self.server.transport(url)
