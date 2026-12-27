from __future__ import annotations

import gzip
import json
import math
import os
import re
import threading
import time
from array import array
from bisect import bisect_left
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import requests
from requests.adapters import HTTPAdapter

HOST = '0.0.0.0'
PORT = int(os.environ.get('PORT', '3000'))
BASE_DIR = Path(__file__).resolve().parent
PUBLIC_DIR = BASE_DIR / 'public'
CACHE_DIR = Path(os.environ.get('RANKFINDER_CACHE_DIR', str(BASE_DIR / '.cache' / 'contests')))
REQUIRED_UI_FILES = ('index.html', 'app.js', 'styles.css')
PAGE_SIZE = 25
# Pull-based worker pool matched to benchmarked leetcode.cn throughput (~20 pages/s, 0 errors).
INDEX_WORKERS = 48
INDEX_RETRY_WORKERS = 8
INDEX_RETRY_ROUNDS = 2
SSE_HEARTBEAT_INTERVAL = 15
MAX_PAGES = 5000
# Keep the last 10 weekly and 10 biweekly contest snapshots indexed for instant binary search.
SERIES_CACHE_LIMIT = 10
HISTORY_CACHE_LIMIT = 500
INFO_CACHE_LIMIT = 200
CACHE_SCHEMA_VERSION = 1
# Skip retrying leetcode.com on every page while Cloudflare is returning 403.
COM_COOLDOWN_SECONDS = 300

HEADERS = {
    'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36',
    'Accept': 'application/json, text/plain, */*',
    'Accept-Language': 'en-US,en;q=0.9',
    'Origin': 'https://leetcode.com',
    'Referer': 'https://leetcode.com/',
    'sec-fetch-site': 'same-origin',
    'sec-fetch-mode': 'cors',
    'sec-fetch-dest': 'empty',
}

CONTEST_LABELS = {
    'weekly': 'Weekly',
    'biweekly': 'Biweekly',
}

SESSION = requests.Session()
_ADAPTER = HTTPAdapter(pool_connections=64, pool_maxsize=64)
SESSION.mount('https://', _ADAPTER)
SESSION.mount('http://', _ADAPTER)
SESSION.headers.update(HEADERS)

CACHE_LOCK = threading.Lock()
INFO_CACHE: dict[str, dict | None] = {}
HISTORY_CACHE: dict[str, list] = {}

COM_LOCK = threading.Lock()
COM_COOLDOWN_UNTIL = 0.0

INDEX_LOCK = threading.Lock()
CONTEST_INDEX_CACHE: dict[str, dict[int, ContestIndex]] = {
    series: {} for series in CONTEST_LABELS
}
INDEX_JOBS: dict[tuple[str, int], ContestIndexJob] = {}


class UpstreamForbiddenError(RuntimeError):
    """Raised when an upstream endpoint answers 403 (e.g. Cloudflare challenge)."""


@dataclass
class ContestIndex:
    contest_type: str
    contest: int
    # Each row tuple: (user_slug, display_name, rank_1based, score, finish_ts, country, country_code, page)
    rows: list[tuple]
    slug_keys: list[str]
    slug_indices: array
    name_keys: list[str]
    name_indices: array
    total_users: int
    total_pages: int
    start_time: int
    source: str
    fetched_at: float


def remember(cache: dict, key: str, value, limit: int):
    with CACHE_LOCK:
        if key in cache:
            del cache[key]
        cache[key] = value
        while len(cache) > limit:
            cache.pop(next(iter(cache)))


def normalize(value) -> str:
    return str(value or '').strip().casefold()


def is_com_in_cooldown() -> bool:
    with COM_LOCK:
        return time.monotonic() < COM_COOLDOWN_UNTIL


def trip_com_cooldown():
    global COM_COOLDOWN_UNTIL
    with COM_LOCK:
        COM_COOLDOWN_UNTIL = time.monotonic() + COM_COOLDOWN_SECONDS


def send_json(handler: BaseHTTPRequestHandler, status: int, payload: dict):
    body = json.dumps(payload).encode('utf-8')
    handler.send_response(status)
    handler.send_header('Content-Type', 'application/json; charset=utf-8')
    handler.send_header('Cache-Control', 'no-store')
    handler.send_header('Content-Length', str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def get_json(url: str, referer: str | None = None, retries: int = 3):
    headers = dict(HEADERS)
    if referer:
        headers['Referer'] = referer
    retryable_statuses = {408, 425, 429, 500, 502, 503, 504}
    last_error = None
    for attempt in range(retries):
        try:
            response = SESSION.get(url, headers=headers, timeout=(5, 12))
            if response.status_code == 200:
                return response.json()
            if response.status_code == 403:
                # Fail fast on Cloudflare 403 so callers can switch straight to the mirror.
                raise UpstreamForbiddenError('upstream returned 403')
            last_error = RuntimeError(f'upstream returned {response.status_code}')
            if response.status_code not in retryable_statuses:
                break
        except UpstreamForbiddenError:
            raise
        except Exception as error:  # pragma: no cover - network dependent
            last_error = error
        if attempt + 1 < retries:
            time.sleep(0.25 * (attempt + 1))
    raise last_error or RuntimeError('upstream request failed')


def contest_slug(contest_type: str, contest: int) -> str:
    return f'{contest_type}-contest-{contest}'


def contest_title(contest_type: str, contest: int) -> str:
    return f'{CONTEST_LABELS[contest_type]} Contest {contest}'


def ranking_url(contest_type: str, contest: int, page: int) -> str:
    return f'https://leetcode.com/contest/api/ranking/{contest_slug(contest_type, contest)}/?pagination={page}&region=global_v2'


def cn_ranking_url(contest_type: str, contest: int, page: int) -> str:
    return f'https://leetcode.cn/contest/api/ranking/{contest_slug(contest_type, contest)}/?pagination={page}&region=global_v2'


def fetch_page(contest_type: str, contest: int, page: int) -> dict:
    if not is_com_in_cooldown():
        try:
            slug = contest_slug(contest_type, contest)
            data = get_json(
                ranking_url(contest_type, contest, page),
                f'https://leetcode.com/contest/{slug}/ranking/{page}/?region=global_v2',
                retries=2,
            )
            data['__rankfinder_source'] = 'live'
            return data
        except UpstreamForbiddenError:
            trip_com_cooldown()
        except Exception:
            pass
    # LeetCode's main API blocks server-side requests with a Cloudflare 403.
    # The official CN mirror exposes the same global_v2 leaderboard schema.
    data = get_json(cn_ranking_url(contest_type, contest, page), 'https://leetcode.cn/')
    data['__rankfinder_source'] = 'mirror'
    return data


def fetch_info(contest_type: str, contest: int) -> dict | None:
    key = f'{contest_type}:{contest}'
    with CACHE_LOCK:
        if key in INFO_CACHE:
            return INFO_CACHE[key]
    try:
        data = get_json(f'https://leetcode.cn/contest/api/info/{contest_slug(contest_type, contest)}/', 'https://leetcode.cn/')
        info = data.get('contest')
    except Exception:
        info = None
    if info is not None:
        remember(INFO_CACHE, key, info, INFO_CACHE_LIMIT)
    return info


def info_start_time(info: dict | None) -> int:
    return int((info or {}).get('start_time') or (info or {}).get('origin_start_time') or 0)


def get_cached_history(username: str) -> list | None:
    key = normalize(username)
    with CACHE_LOCK:
        return HISTORY_CACHE.get(key)


def fetch_history(username: str) -> list:
    key = normalize(username)
    with CACHE_LOCK:
        if key in HISTORY_CACHE:
            return HISTORY_CACHE[key]
    query = '''query ContestHistory($username: String!) {
      userContestRankingHistory(username: $username) {
        attended ranking problemsSolved totalProblems finishTimeInSeconds rating
        contest { title titleSlug startTime }
      }
    }'''
    response = SESSION.post(
        'https://leetcode.com/graphql',
        headers={**HEADERS, 'Content-Type': 'application/json'},
        json={'operationName': 'ContestHistory', 'variables': {'username': username}, 'query': query},
        timeout=(5, 12),
    )
    response.raise_for_status()
    history = response.json().get('data', {}).get('userContestRankingHistory') or []
    remember(HISTORY_CACHE, key, history, HISTORY_CACHE_LIMIT)
    return history


def find_history_entry(history: list | None, contest_type: str, contest: int) -> dict | None:
    if not history:
        return None
    desired_slug = normalize(contest_slug(contest_type, contest))
    desired_title = normalize(contest_title(contest_type, contest))
    return next(
        (
            entry for entry in history
            if entry.get('attended')
            and (entry.get('ranking') or 0) > 0
            and (
                normalize((entry.get('contest') or {}).get('titleSlug')) == desired_slug
                or normalize((entry.get('contest') or {}).get('title')) == desired_title
            )
        ),
        None,
    )


def match_row(row: dict, username: str) -> bool:
    target = normalize(username)
    return any(normalize(row.get(key)) == target for key in ('username', 'user_slug', 'userSlug'))


def find_row(data: dict | None, username: str):
    if not data:
        return None
    return next((row for row in data.get('total_rank', []) if match_row(row, username)), None)


def page_for_rank(rank: int) -> int:
    return max(1, math.ceil(int(rank) / PAGE_SIZE))


def resolve_rank(row: dict, zero_indexed: bool = False) -> int:
    # LeetCode's region=global_v2 ranking API returns 0-indexed `rank` values
    # (0 for 1st place, 24 for 25th) on 1-indexed `pagination` pages, while
    # GraphQL contest history `ranking` values are already 1-indexed.
    raw_rank = row.get('rank')
    if raw_rank is not None and raw_rank != '':
        return int(raw_rank) + (1 if zero_indexed else 0)
    raw_rank_v2 = row.get('rank_v2')
    if raw_rank_v2 is not None and raw_rank_v2 != '':
        return int(raw_rank_v2)
    return 0


def compact_row(row: dict, page: int) -> tuple:
    user_slug = str(row.get('user_slug') or row.get('userSlug') or row.get('username') or '')
    display_name = str(row.get('username') or user_slug)
    return (
        user_slug,
        display_name,
        resolve_rank(row, zero_indexed=True),
        row.get('score'),
        int(row.get('finish_time') or 0),
        row.get('country_name') or '',
        row.get('country_code') or '',
        int(page),
    )


def row_tuple_to_dict(row: tuple) -> dict:
    return {
        'user_slug': row[0],
        'username': row[1],
        'rank': row[2],
        'score': row[3],
        'finish_time': row[4],
        'country_name': row[5] or None,
        'country_code': row[6] or None,
    }


def build_contest_index(
    contest_type: str,
    contest: int,
    rows: list[tuple],
    total_users: int,
    total_pages: int,
    start_time: int,
    source: str,
    fetched_at: float | None = None,
) -> ContestIndex:
    seen_keys: set[tuple[str, int]] = set()
    unique_rows: list[tuple] = []
    for row in rows:
        key = (normalize(row[0]), row[2])
        if key in seen_keys:
            continue
        seen_keys.add(key)
        unique_rows.append(row)
    unique_rows.sort(key=lambda row: row[2])

    slug_pairs = sorted(
        ((normalize(row[0]), idx) for idx, row in enumerate(unique_rows) if row[0]),
        key=lambda item: item[0],
    )
    slug_keys = [item[0] for item in slug_pairs]
    slug_indices = array('I', (item[1] for item in slug_pairs))

    name_pairs = sorted(
        (
            (normalize(row[1]), idx)
            for idx, row in enumerate(unique_rows)
            if row[1] and normalize(row[1]) != normalize(row[0])
        ),
        key=lambda item: item[0],
    )
    name_keys = [item[0] for item in name_pairs]
    name_indices = array('I', (item[1] for item in name_pairs))

    return ContestIndex(
        contest_type=contest_type,
        contest=contest,
        rows=unique_rows,
        slug_keys=slug_keys,
        slug_indices=slug_indices,
        name_keys=name_keys,
        name_indices=name_indices,
        total_users=total_users or len(unique_rows),
        total_pages=total_pages,
        start_time=start_time,
        source=source,
        fetched_at=time.time() if fetched_at is None else fetched_at,
    )


def _binary_lookup(keys: list[str], indices: array, target: str) -> int | None:
    pos = bisect_left(keys, target)
    if pos < len(keys) and keys[pos] == target:
        return indices[pos]
    return None


def lookup_in_index(index: ContestIndex, username: str) -> tuple | None:
    target = normalize(username)
    idx = _binary_lookup(index.slug_keys, index.slug_indices, target)
    if idx is None:
        idx = _binary_lookup(index.name_keys, index.name_indices, target)
    return index.rows[idx] if idx is not None else None


def contest_cache_path(contest_type: str, contest: int) -> Path:
    return CACHE_DIR / f'{contest_type}-{contest}.json.gz'


def prune_disk_cache(contest_type: str):
    try:
        pattern = f'{contest_type}-*.json.gz'
        files = sorted(CACHE_DIR.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
        for stale in files[SERIES_CACHE_LIMIT:]:
            stale.unlink(missing_ok=True)
    except OSError:
        pass


def persist_contest_index(index: ContestIndex):
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        target = contest_cache_path(index.contest_type, index.contest)
        tmp = target.with_suffix('.json.gz.tmp')
        payload = {
            'version': CACHE_SCHEMA_VERSION,
            'contestType': index.contest_type,
            'contest': index.contest,
            'totalUsers': index.total_users,
            'totalPages': index.total_pages,
            'startTime': index.start_time,
            'source': index.source,
            'fetchedAt': index.fetched_at,
            'rows': [list(row) for row in index.rows],
        }
        with gzip.open(tmp, 'wt', encoding='utf-8', compresslevel=1) as handle:
            json.dump(payload, handle, separators=(',', ':'))
        os.replace(tmp, target)
        prune_disk_cache(index.contest_type)
    except OSError:
        pass


def load_contest_index_from_disk(contest_type: str, contest: int) -> ContestIndex | None:
    path = contest_cache_path(contest_type, contest)
    if not path.is_file():
        return None
    try:
        with gzip.open(path, 'rt', encoding='utf-8') as handle:
            payload = json.load(handle)
        if payload.get('version') != CACHE_SCHEMA_VERSION:
            return None
        rows = [tuple(item) for item in payload.get('rows', [])]
        if not rows:
            return None
        # Refresh mtime on access so LRU pruning keeps actively searched contests.
        try:
            os.utime(path, None)
        except OSError:
            pass
        return build_contest_index(
            contest_type=contest_type,
            contest=contest,
            rows=rows,
            total_users=int(payload.get('totalUsers') or len(rows)),
            total_pages=int(payload.get('totalPages') or 1),
            start_time=int(payload.get('startTime') or 0),
            source=str(payload.get('source') or 'mirror'),
            fetched_at=float(payload.get('fetchedAt') or time.time()),
        )
    except Exception:
        return None


def store_contest_index(index: ContestIndex, persist: bool = True):
    with INDEX_LOCK:
        series_cache = CONTEST_INDEX_CACHE[index.contest_type]
        if index.contest in series_cache:
            del series_cache[index.contest]
        series_cache[index.contest] = index
        while len(series_cache) > SERIES_CACHE_LIMIT:
            evicted_contest = next(iter(series_cache))
            series_cache.pop(evicted_contest)
            try:
                contest_cache_path(index.contest_type, evicted_contest).unlink(missing_ok=True)
            except OSError:
                pass
    if persist:
        persist_contest_index(index)


def get_cached_index(contest_type: str, contest: int) -> ContestIndex | None:
    with INDEX_LOCK:
        series_cache = CONTEST_INDEX_CACHE[contest_type]
        index = series_cache.get(contest)
        if index is not None:
            del series_cache[contest]
            series_cache[contest] = index
            return index
    disk_index = load_contest_index_from_disk(contest_type, contest)
    if disk_index is not None:
        store_contest_index(disk_index, persist=False)
    return disk_index


class ContestIndexJob:
    """Single-flight background fetcher that downloads, indexes, and caches one contest."""

    def __init__(self, contest_type: str, contest: int):
        self.contest_type = contest_type
        self.contest = contest
        self.lock = threading.Lock()
        self.condition = threading.Condition(self.lock)
        self.total_users = 0
        self.total_pages = 0
        self.completed = 0
        self.start_time = 0
        self.source = 'live'
        self.pending_pages: list[int] = []
        self.fetched_pages: set[int] = set()
        self.failed_pages: list[int] = []
        self.rows: list[tuple] = []
        self.rows_by_slug: dict[str, tuple] = {}
        self.finished = False
        self.error: Exception | None = None
        self.index: ContestIndex | None = None
        self.priority_page: int | None = None
        self._thread = threading.Thread(
            target=self._run,
            name=f'rankfinder-index-{contest_type}-{contest}',
            daemon=True,
        )

    def start(self):
        self._thread.start()

    def _ingest_page(self, page: int, data: dict):
        page_rows = [compact_row(row, page) for row in data.get('total_rank', [])]
        page_source = 'live' if data.get('__rankfinder_source') == 'live' else 'mirror'
        with self.condition:
            if page in self.fetched_pages:
                return
            self.fetched_pages.add(page)
            self.completed += 1
            if not self.total_users and data.get('user_num'):
                self.total_users = int(data['user_num'])
            if page_source == 'mirror':
                self.source = 'mirror'
            for row in page_rows:
                self.rows.append(row)
                slug_key = normalize(row[0])
                if slug_key and slug_key not in self.rows_by_slug:
                    self.rows_by_slug[slug_key] = row
            self.condition.notify_all()

    def prioritize(self, target_page: int):
        with self.condition:
            if self.finished or not self.pending_pages:
                self.priority_page = target_page
                return
            self.priority_page = target_page
            self.pending_pages.sort(
                key=lambda page: (abs(page - target_page), 0 if page > target_page else 1),
                reverse=True,
            )

    def has_page(self, page: int) -> bool:
        with self.lock:
            return page in self.fetched_pages

    def _pop_page(self) -> int | None:
        with self.lock:
            while self.pending_pages:
                page = self.pending_pages.pop()
                if page not in self.fetched_pages:
                    return page
            return None

    def _worker_loop(self) -> list[int]:
        failures: list[int] = []
        while True:
            page = self._pop_page()
            if page is None:
                return failures
            try:
                data = fetch_page(self.contest_type, self.contest, page)
            except Exception:
                failures.append(page)
                continue
            self._ingest_page(page, data)

    def _run(self):
        try:
            # Fetch contest info in parallel with page 1 so start_time is cached once.
            with ThreadPoolExecutor(max_workers=2) as meta_executor:
                info_future = meta_executor.submit(fetch_info, self.contest_type, self.contest)
                first_page = fetch_page(self.contest_type, self.contest, 1)
                info = info_future.result()

            total_users = int(first_page.get('user_num') or first_page.get('total_users') or 0)
            total_pages = min(MAX_PAGES, max(1, math.ceil(total_users / PAGE_SIZE)))
            with self.condition:
                self.total_users = total_users
                self.total_pages = total_pages
                self.start_time = info_start_time(info)
                self.source = 'live' if first_page.get('__rankfinder_source') == 'live' else 'mirror'
                remaining = list(range(2, total_pages + 1))
                if self.priority_page is not None:
                    target = self.priority_page
                    remaining.sort(
                        key=lambda page: (abs(page - target), 0 if page > target else 1),
                        reverse=True,
                    )
                else:
                    remaining.reverse()
                self.pending_pages = remaining
            self._ingest_page(1, first_page)

            failures: list[int] = []
            if total_pages > 1:
                worker_count = min(INDEX_WORKERS, total_pages - 1)
                with ThreadPoolExecutor(max_workers=worker_count) as executor:
                    futures = [executor.submit(self._worker_loop) for _ in range(worker_count)]
                    for future in futures:
                        failures.extend(future.result())

            # Retry transient failures with lower concurrency before deciding completeness.
            for attempt in range(INDEX_RETRY_ROUNDS):
                if not failures:
                    break
                time.sleep(0.4 * (attempt + 1))
                retry_list = sorted(set(failures))
                failures = []
                with self.lock:
                    self.pending_pages = list(reversed(retry_list))
                retry_workers = min(INDEX_RETRY_WORKERS, len(retry_list))
                with ThreadPoolExecutor(max_workers=retry_workers) as executor:
                    futures = [executor.submit(self._worker_loop) for _ in range(retry_workers)]
                    for future in futures:
                        failures.extend(future.result())

            index = build_contest_index(
                contest_type=self.contest_type,
                contest=self.contest,
                rows=self.rows,
                total_users=total_users,
                total_pages=total_pages,
                start_time=self.start_time,
                source=self.source,
            )
            if not failures and index.rows:
                store_contest_index(index, persist=True)

            with self.condition:
                self.failed_pages = failures
                self.index = index
                self.finished = True
                # Drop temporary buffers once indexed to keep memory tight.
                self.rows = []
                self.rows_by_slug = {}
                self.condition.notify_all()
        except Exception as error:
            with self.condition:
                self.error = error
                self.finished = True
                self.condition.notify_all()
        finally:
            with INDEX_LOCK:
                if INDEX_JOBS.get((self.contest_type, self.contest)) is self:
                    INDEX_JOBS.pop((self.contest_type, self.contest), None)


def get_or_start_index_job(contest_type: str, contest: int) -> ContestIndexJob:
    key = (contest_type, contest)
    with INDEX_LOCK:
        job = INDEX_JOBS.get(key)
        if job is not None and not job.finished:
            return job
        job = ContestIndexJob(contest_type, contest)
        INDEX_JOBS[key] = job
    job.start()
    return job


def result_for(
    row: dict,
    contest_type: str,
    contest: int,
    page: int | None,
    info: dict | None,
    source: str,
    rank_is_zero_indexed: bool = False,
    **extra,
):
    start_time = int(extra.get('startTime') or info_start_time(info))
    finish_timestamp = int(row.get('finish_time') or 0)
    finish_time = max(0, finish_timestamp - start_time) if finish_timestamp and start_time else extra.get('finishTime')
    user_slug = row.get('user_slug') or row.get('userSlug') or row.get('username')
    slug = contest_slug(contest_type, contest)
    ranking_page_url = (
        f'https://leetcode.com/contest/{slug}/ranking/{page}/?region=global_v2'
        if page is not None
        else f'https://leetcode.com/contest/{slug}/ranking/?region=global_v2'
    )
    return {
        'contestType': contest_type,
        'contest': contest,
        'contestTitle': contest_title(contest_type, contest),
        'username': user_slug,
        'displayName': row.get('username') or user_slug,
        'rank': resolve_rank(row, zero_indexed=rank_is_zero_indexed),
        'score': row.get('score'),
        'finishTime': finish_time,
        'finishTimestamp': finish_timestamp or None,
        'country': row.get('country_name'),
        'countryCode': row.get('country_code'),
        'profileUrl': f'https://leetcode.com/u/{quote(str(user_slug), safe="")}/',
        'rankingUrl': ranking_page_url,
        'page': page,
        'source': source,
        'problemsSolved': extra.get('problemsSolved'),
        'totalProblems': extra.get('totalProblems'),
        'rating': extra.get('rating'),
        'historyRank': extra.get('historyRank'),
        'totalParticipants': extra.get('totalParticipants'),
    }


def result_from_tuple(
    row: tuple,
    contest_type: str,
    contest: int,
    start_time: int,
    total_users: int,
    source: str,
    history_extra: dict,
) -> dict:
    return result_for(
        row_tuple_to_dict(row),
        contest_type,
        contest,
        row[7],
        None,
        source,
        rank_is_zero_indexed=False,
        startTime=start_time,
        totalParticipants=total_users,
        **history_extra,
    )


def history_extra_for(history_entry: dict | None) -> dict:
    if not history_entry:
        return {}
    return {
        'problemsSolved': history_entry.get('problemsSolved'),
        'totalProblems': history_entry.get('totalProblems'),
        'rating': history_entry.get('rating'),
        'historyRank': int(history_entry['ranking']),
    }


def write_event(handler: BaseHTTPRequestHandler, event: str, payload: dict):
    message = f'event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n'.encode('utf-8')
    lock = getattr(handler, '_rankfinder_stream_lock', None)
    try:
        if lock:
            with lock:
                handler.wfile.write(message)
                handler.wfile.flush()
        else:
            handler.wfile.write(message)
            handler.wfile.flush()
    except OSError as error:
        raise ConnectionError('client disconnected') from error


def search_stream(handler: BaseHTTPRequestHandler, contest_type: str, contest: int, username: str):
    handler.send_response(HTTPStatus.OK)
    handler.send_header('Content-Type', 'text/event-stream; charset=utf-8')
    handler.send_header('Cache-Control', 'no-cache, no-store, must-revalidate')
    handler.send_header('Connection', 'close')
    handler.send_header('X-Accel-Buffering', 'no')
    handler.close_connection = True
    handler.end_headers()
    stream_lock = threading.Lock()
    handler._rankfinder_stream_lock = stream_lock
    with stream_lock:
        handler.wfile.write(b': connected\n\n')
        handler.wfile.flush()

    progress_state = {'scanned': 0, 'totalPages': 0}
    state_lock = threading.Lock()
    heartbeat_stop = threading.Event()

    def heartbeat():
        while not heartbeat_stop.wait(SSE_HEARTBEAT_INTERVAL):
            with state_lock:
                snapshot = dict(progress_state)
            try:
                write_event(handler, 'heartbeat', snapshot)
            except ConnectionError:
                return

    heartbeat_thread = threading.Thread(target=heartbeat, name='rankfinder-sse-heartbeat', daemon=True)
    heartbeat_thread.start()

    def status(message: str, detail: str = ''):
        write_event(handler, 'status', {'message': message, 'detail': detail})

    def progress(scanned: int, total_pages: int):
        percent = min(100, round(scanned / total_pages * 100, 1)) if total_pages else 0
        with state_lock:
            progress_state.update({'scanned': scanned, 'totalPages': total_pages})
        write_event(handler, 'progress', {
            'scanned': scanned,
            'totalPages': total_pages,
            'percent': percent,
        })

    def emit_history_fallback(history_entry: dict, start_time: int):
        history_rank = int(history_entry['ranking'])
        finish_seconds = history_entry.get('finishTimeInSeconds')
        history_row = {
            'username': username,
            'user_slug': username,
            'rank': history_rank,
            'score': None,
            'finish_time': (start_time + int(finish_seconds)) if start_time and finish_seconds is not None else 0,
        }
        write_event(handler, 'result', result_for(
            history_row, contest_type, contest, None, None, 'contest history',
            rank_is_zero_indexed=False,
            startTime=start_time,
            finishTime=finish_seconds,
            **history_extra_for(history_entry),
        ))
        write_event(handler, 'done', {})

    try:
        # Fast path: contest is already indexed in memory or disk cache -> O(log N) binary search.
        cached_index = get_cached_index(contest_type, contest)
        if cached_index is not None:
            status(f'Searching cached {contest_title(contest_type, contest)}', 'Running binary search over the sorted contest index.')
            start_time = cached_index.start_time
            if not start_time:
                start_time = info_start_time(fetch_info(contest_type, contest))
                if start_time:
                    cached_index.start_time = start_time
                    persist_contest_index(cached_index)
            progress(cached_index.total_pages, cached_index.total_pages)
            row = lookup_in_index(cached_index, username)
            if row is not None:
                history_entry = find_history_entry(get_cached_history(username), contest_type, contest)
                write_event(handler, 'result', result_from_tuple(
                    row, contest_type, contest, start_time, cached_index.total_users,
                    'cached index', history_extra_for(history_entry),
                ))
                write_event(handler, 'done', {})
                return
            write_event(handler, 'not_found', {
                'contest': contest,
                'username': username,
                'message': f'No exact match for “{username}” was found in {contest_title(contest_type, contest)}.',
            })
            write_event(handler, 'done', {})
            return

        # Cold path: start a single shared full-contest indexer immediately and fetch
        # contest history concurrently so neither blocks the other.
        status(
            f'Fetching {contest_title(contest_type, contest)} leaderboard',
            'Building and caching a sorted index so future searches are instant.',
        )
        target = normalize(username)
        job = get_or_start_index_job(contest_type, contest)

        history_state: dict = {'done': False, 'entry': None, 'prioritized': False}
        history_lock = threading.Lock()
        history_checked = {'page': False}

        def load_history_hint():
            entry = None
            try:
                entry = find_history_entry(fetch_history(username), contest_type, contest)
            except Exception:
                entry = None
            with history_lock:
                history_state['entry'] = entry
                history_state['done'] = True
            if entry is not None:
                job.prioritize(page_for_rank(int(entry['ranking'])))
            with job.condition:
                job.condition.notify_all()

        history_thread = threading.Thread(target=load_history_hint, name='rankfinder-history-hint', daemon=True)
        history_thread.start()

        last_reported = -1
        while True:
            with history_lock:
                history_entry = history_state['entry']
                should_prioritize = history_entry is not None and not history_state['prioritized']
                if should_prioritize:
                    history_state['prioritized'] = True

            if should_prioritize and history_entry is not None and not history_checked['page']:
                history_checked['page'] = True
                hint_page = page_for_rank(int(history_entry['ranking']))
                job.prioritize(hint_page)
                if not job.has_page(hint_page):
                    try:
                        hint_data = fetch_page(contest_type, contest, hint_page)
                        job._ingest_page(hint_page, hint_data)
                    except Exception:
                        pass

            with job.condition:
                matched = job.rows_by_slug.get(target)
                completed = job.completed
                total_pages = job.total_pages
                finished = job.finished
                index = job.index
                error = job.error
                start_time = job.start_time
                total_users = job.total_users
                job_source = job.source
                if matched is None and not finished:
                    job.condition.wait(timeout=0.5)
                    matched = job.rows_by_slug.get(target)
                    completed = job.completed
                    total_pages = job.total_pages
                    finished = job.finished
                    index = job.index
                    error = job.error
                    start_time = job.start_time
                    total_users = job.total_users
                    job_source = job.source

            if total_pages and completed != last_reported:
                last_reported = completed
                progress(completed, total_pages)

            if matched is not None:
                if not start_time:
                    start_time = info_start_time(fetch_info(contest_type, contest))
                with history_lock:
                    history_entry = history_state['entry']
                source_label = 'global leaderboard' if job_source == 'live' else 'leaderboard mirror'
                write_event(handler, 'result', result_from_tuple(
                    matched, contest_type, contest, start_time, total_users,
                    source_label, history_extra_for(history_entry),
                ))
                write_event(handler, 'done', {})
                return

            if finished:
                history_thread.join(timeout=1)
                with history_lock:
                    history_entry = history_state['entry']
                if index is not None:
                    row = lookup_in_index(index, username)
                    if row is not None:
                        source_label = 'global leaderboard' if index.source == 'live' else 'leaderboard mirror'
                        write_event(handler, 'result', result_from_tuple(
                            row, contest_type, contest, index.start_time, index.total_users,
                            source_label, history_extra_for(history_entry),
                        ))
                        write_event(handler, 'done', {})
                        return
                if history_entry is not None:
                    emit_history_fallback(history_entry, start_time or info_start_time(fetch_info(contest_type, contest)))
                    return
                if error is not None:
                    raise error
                write_event(handler, 'not_found', {
                    'contest': contest,
                    'username': username,
                    'message': f'No exact match for “{username}” was found in {contest_title(contest_type, contest)}.',
                })
                write_event(handler, 'done', {})
                return
    except (BrokenPipeError, ConnectionResetError, ConnectionError):
        return
    except Exception as error:
        try:
            write_event(handler, 'error', {'message': 'The leaderboard could not be reached right now.', 'detail': str(error)})
            write_event(handler, 'done', {})
        except Exception:
            pass
    finally:
        heartbeat_stop.set()
        heartbeat_thread.join(timeout=1)


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, format, *args):
        # Keep the preview log readable; upstream status is surfaced in the app.
        return

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == '/api/health':
            missing = [name for name in REQUIRED_UI_FILES if not (PUBLIC_DIR / name).is_file()]
            if missing:
                return send_json(self, 503, {'ok': False, 'error': 'Required UI files are missing from public/.', 'missing': missing})
            return send_json(self, 200, {'ok': True})
        if parsed.path == '/api/search':
            params = parse_qs(parsed.query)
            contest_type = (params.get('contestType') or params.get('type') or ['weekly'])[0].lower()
            contest_value = (params.get('contest') or [''])[0]
            username = (params.get('username') or [''])[0].strip()
            if contest_type not in CONTEST_LABELS:
                return send_json(self, 400, {'error': 'Choose weekly or biweekly contest.'})
            if not re.fullmatch(r'\d{1,5}', contest_value or '') or not 1 <= int(contest_value) <= 9999:
                return send_json(self, 400, {'error': 'Enter a valid contest number.'})
            if not re.fullmatch(r'[A-Za-z0-9_.-]{1,40}', username):
                return send_json(self, 400, {'error': 'Enter a valid LeetCode username.'})
            return search_stream(self, contest_type, int(contest_value), username)
        return self.serve_static(parsed.path)

    def serve_static(self, request_path: str):
        relative = 'index.html' if request_path in ('', '/') else request_path.lstrip('/')
        target = (PUBLIC_DIR / relative).resolve()
        if PUBLIC_DIR.resolve() not in target.parents and target != PUBLIC_DIR.resolve():
            return send_json(self, 403, {'error': 'Forbidden'})
        if not target.exists() or not target.is_file():
            return send_json(self, 404, {'error': 'File not found'})
        content_types = {
            '.html': 'text/html; charset=utf-8',
            '.css': 'text/css; charset=utf-8',
            '.js': 'text/javascript; charset=utf-8',
            '.json': 'application/json; charset=utf-8',
            '.svg': 'image/svg+xml',
        }
        body = target.read_bytes()
        self.send_response(200)
        self.send_header('Content-Type', content_types.get(target.suffix, 'application/octet-stream'))
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == '__main__':
    # Warm a generic public GraphQL request so LeetCode can set its CSRF cookie.
    # Avoid querying or hardcoding any account during app startup.
    try:
        SESSION.get('https://leetcode.com/graphql?query=query%20%7B%20__typename%20%7D', timeout=8)
    except Exception:
        pass
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f'RankFinder running at http://{HOST}:{PORT}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
