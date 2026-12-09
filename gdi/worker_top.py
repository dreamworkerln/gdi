"""Interactive, read-only view of the worker's local CI requests."""

from collections import deque
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
from time import monotonic

from .ci_protocol import TERMINAL
from .exchange import hex_value
from .git import GdiError
from .worker_job_logs import local_ledger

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


class Console:
    def __init__(self):
        self.offset = 0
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
            handle.seek(self.offset)
            data = handle.read(READ_SIZE)
            self.offset = handle.tell()
        if not data:
            return
        records = (self.pending + data).split(b'\n')
        # An incomplete write is retried at the next refresh without decoding half a record.
        self.pending = records.pop()[-4 * READ_SIZE:]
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
        if not isinstance(message, str):
            message = raw.decode('utf-8', errors='replace')
        self.lines.extend(printable(line) for line in message.removesuffix('\n').split('\n'))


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
    scroll = 0
    receipt = ''
    next_receipt_refresh = 0
    while True:
        now = monotonic()
        if now >= next_receipt_refresh:
            receipt = last_receipt(config)
            next_receipt_refresh = now + 2
        rows = local_requests(config, consoles)
        index = next((i for i, row in enumerate(rows) if row[0] == selected), 0)
        if rows and rows[index][0] != selected:
            selected = rows[index][0]
            scroll = 0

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
        if height < 8 or width < 47:
            draw(1, 'Enlarge the terminal to view requests and logs.')
        else:
            image_width = min(72, max(0, width - 65))
            title_width = width - 33 - (image_width + 1 if image_width else 0)

            def columns(title, stamp, state, image):
                row = f'{title[:title_width]:<{title_width}} {stamp:14} {state:16}'
                return row + (' ' + image[:image_width] if image_width else '')

            draw(1, columns('CI', 'START / END', 'STATUS', 'ACT IMAGE'), curses.A_BOLD)
            table_height = min(len(rows), max(1, height - 7))
            first = max(0, index - table_height + 1)
            for y, row in enumerate(rows[first:first + table_height], start=2):
                job_id, title, stamp, state, image, _ = row
                draw(y, columns(title, local_time(stamp), state, image or '-'),
                     curses.A_REVERSE if job_id == selected else 0)
            log_header = 2 + table_height
            if rows:
                console = rows[index][-1]
                page = height - log_header - 3
                log = list(console.lines)
                scroll = min(scroll, max(0, len(log) - page))
                end = len(log) - scroll
                draw(log_header, 'Log ' + selected + ('  [scrolled]' if scroll else '  [live]'), curses.A_BOLD)
                for y, line in enumerate(log[max(0, end - page):end], start=log_header + 1):
                    draw(y, line)
            else:
                draw(2, 'No local CI requests yet.')

        draw(height - 2, 'Up/Down: select  PgUp/PgDn: log  End: live  q: quit')
        draw(height - 1, receipt, curses.A_REVERSE)
        screen.refresh()
        key = screen.getch()
        if key in (ord('q'), ord('Q')):
            return 0
        if key in (curses.KEY_UP, curses.KEY_DOWN) and rows:
            step = 1 if key == curses.KEY_DOWN else -1
            selected = rows[max(0, min(len(rows) - 1, index + step))][0]
            scroll = 0
        if key == curses.KEY_PPAGE:
            scroll += 10
        if key == curses.KEY_NPAGE:
            scroll = max(0, scroll - 10)
        if key == curses.KEY_END:
            scroll = 0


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
