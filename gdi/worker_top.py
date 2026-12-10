"""Interactive, read-only view of the worker's local CI requests."""

from collections import deque
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from time import monotonic

from . import service
from .ci_protocol import TERMINAL
from .exchange import hex_value
from .git import GdiError
from .worker_job_logs import local_ledger, tail_start

MAX_JOBS = 10
LOG_LINES = 50
READ_SIZE = 256 * 1024
ANSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)')
IMAGE = re.compile(r'\bStart image=(\S+)')


def json_object(raw):
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError):
        return {}
    return value if isinstance(value, dict) else {}


def read_metadata(path):
    try:
        return json_object(path.read_bytes())
    except FileNotFoundError:
        return {}


def printable(line):
    line = ANSI.sub('', line).expandtabs(4)
    return ''.join(char if char.isprintable() else ' ' for char in line)


def console_lines(raw, message=None):
    if not isinstance(message, str):
        message = raw.decode('utf-8', errors='replace')
    return [printable(line) for line in message.removesuffix('\n').split('\n')]


def journal_page(before=None):
    args = ['journalctl', '--user', '--unit=' + service.UNIT, '--no-pager',
            '--output=json', '--output-fields=MESSAGE,__REALTIME_TIMESTAMP',
            '--lines=' + str(LOG_LINES + (before is not None))]
    if before is not None:
        args += ['--reverse', '--cursor=' + before]
    try:
        result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=1)
    except FileNotFoundError:
        return ['journalctl is unavailable.'], None
    except subprocess.TimeoutExpired:
        return ['Timed out reading the worker journal.'], None
    if result.returncode:
        return console_lines(result.stderr or b'Cannot read the worker journal.'), None

    entries = [json_object(raw) for raw in result.stdout.splitlines()]
    if before is not None:
        entries = [entry for entry in entries if entry.get('__CURSOR') != before][:LOG_LINES]
        entries.reverse()
    lines = []
    for entry in entries:
        message = entry.get('MESSAGE')
        if isinstance(message, list):
            try:
                message = bytes(message).decode('utf-8', errors='replace')
            except (TypeError, ValueError):
                message = None
        try:
            prefix = datetime.fromtimestamp(int(entry['__REALTIME_TIMESTAMP']) / 1_000_000).strftime(
                '%m-%d %H:%M:%S ')
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            prefix = ''
        lines.extend(prefix + line for line in console_lines(b'', message))
    oldest = entries[0].get('__CURSOR') if len(entries) >= LOG_LINES else None
    return lines, oldest


class LogHistory:
    def __init__(self):
        self.live()

    def live(self):
        self.lines = None
        self.before = None
        self.scroll = 0

    def older(self, read_page, page):
        if self.lines is None:
            self.lines, self.before = read_page()
        offset = self.scroll + max(1, page - 1)
        while self.before is not None and len(self.lines) < page + offset:
            lines, before = read_page(self.before)
            self.lines[:0] = lines
            if before == self.before:
                self.before = None
                break
            self.before = before
        self.scroll = min(offset, max(0, len(self.lines) - page))

    def newer(self, page):
        self.scroll = max(0, self.scroll - max(1, page - 1))
        if not self.scroll:
            self.live()

    def window(self, live_lines, page):
        lines = list(live_lines) if self.lines is None else self.lines
        end = len(lines) - min(self.scroll, max(0, len(lines) - page))
        return lines[max(0, end - page):end]


class Console:
    def __init__(self):
        self.offset = 0
        self.path = None
        self.complete_offset = 0
        self.identity = None
        self.pending = b''
        self.lines = deque(maxlen=LOG_LINES)
        self.job = ''
        self.images = {}
        self.started_at = ''

    def update(self, path):
        try:
            handle = path.open('rb')
        except FileNotFoundError:
            return
        with handle:
            stat = os.fstat(handle.fileno())
            identity = (stat.st_dev, stat.st_ino)
            if identity != self.identity or stat.st_size < self.offset:
                self.__init__()
                self.identity = identity
            self.path = path
            handle.seek(self.offset)
            data = handle.read(READ_SIZE)
            self.offset = handle.tell()
        if not data:
            return
        records = (self.pending + data).split(b'\n')
        # An incomplete write is retried at the next refresh without decoding half a record.
        pending = records.pop()
        self.pending = pending[-4 * READ_SIZE:]
        if records:
            self.complete_offset = self.offset - len(pending)
        for raw in records:
            self.append(raw)

    def append(self, raw):
        record = json_object(raw) if raw.startswith(b'{') else {}
        message = record.get('msg')
        job = record.get('job')
        if isinstance(job, str) and job:
            self.job = job
            if isinstance(message, str):
                image = IMAGE.search(message)
                if image and not record.get('raw_output'):
                    self.images[job] = image[1]
        if not self.started_at and isinstance(record.get('time'), str):
            self.started_at = record['time']
        self.lines.extend(console_lines(raw, message))

    def page(self, before=None):
        end = self.complete_offset if before is None else before
        if not end or self.path is None:
            return [], None
        try:
            with self.path.open('rb') as handle:
                stat = os.fstat(handle.fileno())
                if (stat.st_dev, stat.st_ino) != self.identity or stat.st_size < end:
                    return [], None
                start = tail_start(handle, end, LOG_LINES)
                handle.seek(start)
                records = handle.read(end - start).split(b'\n')[:-1]
        except FileNotFoundError:
            return [], None
        lines = []
        for raw in records:
            record = json_object(raw) if raw.startswith(b'{') else {}
            lines.extend(console_lines(raw, record.get('msg')))
        return lines, start or None


def local_requests(config, consoles):
    with local_ledger(config) as (root, db):
        rows = [] if db is None else db.execute(
            'SELECT job_id, request, state FROM jobs ORDER BY sequence DESC LIMIT ?', (MAX_JOBS,)
        ).fetchall()

    requests = []
    for job_id, raw, ledger_state in rows:
        if not hex_value(job_id, 32):
            raise GdiError('invalid job ID in local worker ledger')
        spool = root / 'jobs' / job_id
        request = json_object(raw)
        submission = read_metadata(spool / 'submission.json')
        result = read_metadata(spool / 'result.json')
        status = read_metadata(spool / 'status.json')
        console = consoles.setdefault(job_id, Console())
        console.update(spool / 'build.log')
        state = result.get('state') or status.get('state') or ledger_state
        finished = result.get('finished_at')
        if not finished and state in TERMINAL:
            finished = status.get('updated_at')
        titles = (console.job, request.get('github_repository'), submission.get('repository_path'),
                  request.get('repository_id'), job_id)
        title = next(value for value in titles if isinstance(value, str) and value)
        requests.append((job_id, printable(title), finished or console.started_at, state,
                         console.images.get(console.job, ''), console))
    current = {row[0] for row in requests}
    for stale in consoles.keys() - current:
        del consoles[stale]
    return requests


def last_receipt(config):
    root = Path(config['state_dir']) / config['worker_id'] / 'agent-pushes'
    journals = []
    for path in root.glob('*/*/journal.json'):
        try:
            journals.append((path.stat().st_mtime_ns, path))
        except FileNotFoundError:
            continue
    for stamp, path in sorted(journals, reverse=True):
        journal = read_metadata(path)
        # receipt.json is written before the upload. DONE is persisted after delivery.
        receipt = journal.get('receipt')
        if journal.get('phase') != 'DONE' or not isinstance(receipt, dict):
            continue
        request_id = receipt.get('request_id')
        state = receipt.get('state')
        if (hex_value(request_id, 32) and request_id == path.parent.name
                and receipt.get('worker_id') == config['worker_id'] and state in ('PUBLISHED', 'CONFLICT')):
            when = datetime.fromtimestamp(stamp / 1_000_000_000).strftime('%m-%d %H:%M:%S')
            return f'Last receipt: {request_id}  {state}  {when}'
    return 'Last receipt: -'


def worker_status():
    try:
        values = service.action('status')
    except (GdiError, OSError):
        values = {}
    active = values.get('ActiveState') or 'unknown'
    if active in ('active', 'reloading'):
        active = 'running'
    elif active in ('inactive', 'failed'):
        active = 'stopped'
    enabled = values.get('UnitFileState') or 'unknown'
    return f'worker: {active} [{enabled}]'


def local_time(value):
    if not isinstance(value, str) or not value:
        return '-'
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone().strftime('%m-%d %H:%M:%S')
    except ValueError:
        return '-'


def dashboard(screen, curses, config):
    screen.keypad(True)
    screen.timeout(250)
    try:
        curses.curs_set(0)
    except curses.error:
        pass

    text_attr = curses.A_BOLD
    if curses.has_colors():
        try:
            curses.start_color()
            curses.use_default_colors()
            foreground = 253 if curses.COLORS >= 256 else curses.COLOR_WHITE
            curses.init_pair(1, foreground, -1)
            text_attr = curses.color_pair(1)
            if curses.COLORS < 256:
                text_attr |= curses.A_BOLD
        except curses.error:
            pass

    consoles = {}
    selected = None
    history = LogHistory()
    show_journal = False
    journal = []
    next_journal_refresh = 0
    receipt = ''
    worker = ''
    next_footer_refresh = 0
    while True:
        now = monotonic()
        if now >= next_footer_refresh:
            receipt = last_receipt(config)
            worker = worker_status()
            next_footer_refresh = now + 2
        if show_journal and history.lines is None and now >= next_journal_refresh:
            journal, _ = journal_page()
            next_journal_refresh = now + 2
        rows = local_requests(config, consoles)
        index = next((i for i, row in enumerate(rows) if row[0] == selected), 0)
        if rows and rows[index][0] != selected:
            selected = rows[index][0]
            if not show_journal:
                history.live()
        console = rows[index][-1] if rows else None
        read_page = journal_page if show_journal else console.page if console else None
        page = 0

        height, width = screen.getmaxyx()
        screen.erase()

        def draw(y, text, attr=0):
            if 0 <= y < height and width > 1:
                try:
                    screen.addnstr(y, 0, text, width - 1, text_attr | attr)
                except curses.error:
                    # Wide characters can reach the lower-right cell when clipped.
                    pass

        draw(0, f'GDI worker top  {config["worker_id"]}', curses.A_BOLD)
        if height < 8 or width < 48:
            draw(1, 'Enlarge the terminal to view requests and logs.')
        else:
            # The remaining columns keep their widths; CI takes the available space.
            gap = ' ' * 4
            available = width - 1 - 14 - 1 - 2 * len(gap)
            longest_status = max((len(row[3]) for row in rows), default=0)
            status_width = min(max(len('PASS'), longest_status), available - 8 - len('REQUEST ID'))
            available -= status_width
            request_width = min(32, available - 8)
            available -= request_width
            longest_image = max((len(row[4]) for row in rows), default=0)
            image_space = available - 18 - len(gap)
            image_width = min(max(len('ACT IMAGE'), longest_image), image_space)
            if image_width < len('ACT IMAGE'):
                image_width = 0
            title_width = available - (image_width + len(gap) if image_width else 0)

            def columns(title, stamp, state, request_id, image, *, header=False):
                status = state if header else state[:status_width]
                status_gap = ' ' * (status_width + len(gap) - len(status)) if header else gap
                row = (f'{title[:title_width]:<{title_width}} {stamp:<14}{gap}'
                       f'{status}{status_gap}{request_id[:request_width]:<{request_width}}')
                if image_width:
                    row += f'{gap}{image[:image_width]:<{image_width}}'
                return row

            draw(1, columns('CI', 'START / END', 'STATUS', 'REQUEST ID', 'ACT IMAGE', header=True),
                 curses.A_BOLD)
            table_height = min(len(rows), max(1, height - 7))
            first = max(0, index - table_height + 1)
            for y, row in enumerate(rows[first:first + table_height], start=2):
                job_id, title, stamp, state, image, _ = row
                draw(y, columns(title, local_time(stamp), state, job_id, image or '-'),
                     curses.A_REVERSE if job_id == selected else 0)
            log_header = 2 + table_height
            if not rows:
                draw(2, 'No local CI requests yet.')
                log_header += 1
            if read_page is not None:
                page = height - log_header - 3
                title = 'Worker journal' if show_journal else 'Log ' + selected
                if show_journal:
                    live_lines = journal
                else:
                    live_lines = console.lines
                mode = ' [live]' if history.lines is None else ' [history]'
                draw(log_header, title + mode, curses.A_BOLD)
                for y, line in enumerate(history.window(live_lines, page), start=log_header + 1):
                    draw(y, line)

        draw(height - 2, 'w: CI log / journal  Up/Down: select  PgUp/PgDn: log  End: live  q: quit')
        receipt_space = width - 1 - len(worker) - len(' | ')
        if receipt_space > 0:
            shown_receipt = receipt if len(receipt) <= receipt_space else receipt[:receipt_space - 1] + '…'
            footer = f'{shown_receipt} | {worker}'
        else:
            footer = worker
        draw(height - 1, footer, curses.A_REVERSE)
        screen.refresh()
        key = screen.getch()
        if key in (ord('q'), ord('Q')):
            return 0
        if key in (ord('w'), ord('W')):
            show_journal = not show_journal
            next_journal_refresh = 0
            history.live()
        if key in (curses.KEY_UP, curses.KEY_DOWN) and rows:
            step = 1 if key == curses.KEY_DOWN else -1
            selected = rows[max(0, min(len(rows) - 1, index + step))][0]
            if not show_journal:
                history.live()
        if key == curses.KEY_PPAGE and read_page is not None and page:
            history.older(read_page, page)
        if key == curses.KEY_NPAGE and page:
            history.newer(page)
        if key == curses.KEY_END:
            history.live()
            next_journal_refresh = 0


def top(config):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise GdiError('worker top requires an interactive terminal; use worker job logs for redirected output')
    try:
        import curses
    except ImportError as exc:
        raise GdiError('worker top requires Python curses support') from exc
    try:
        return curses.wrapper(dashboard, curses, config)
    except curses.error as exc:
        raise GdiError('cannot display worker top: ' + str(exc)) from exc
