"""Bounded ordered workers and disposable, content-addressed build cache."""
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from multiprocessing import get_context
from multiprocessing.shared_memory import SharedMemory
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from threading import Lock
from time import perf_counter, time_ns

import numpy
import PIL
import shapely


class BuildCancelled(Exception):
    pass


class Processing:
    def __init__(self, job, output, cancel_path=None):
        self.cancel_path = cancel_path
        self.started = perf_counter()
        self.output = Path(output)
        self.workers = max(1, min(8, int(job.get('workers') or min(4, os.cpu_count() or 1))))
        self.pool = ThreadPoolExecutor(self.workers)
        self.processes = min(self.workers, max(1, int(job.get('processes') or 4)))
        self.render_pool = None
        self.shared = {}
        self.rendered = 0
        self.process_error = None
        self.lock = Lock()
        self.times = Counter()
        self.stats = Counter()
        self.native = job.get('cityEngineSeconds')
        self.native_stages = job.get('cityEngineStages', {})
        self.db = None
        if job.get('cache', True):
            try:
                root = self.output.parent / '.citymap-cache'
                root.mkdir(exist_ok=True)
                self.db = sqlite3.connect(root / 'data.sqlite', timeout=.5, check_same_thread=False)
                self.db.execute('CREATE TABLE IF NOT EXISTS cache (key BLOB PRIMARY KEY, '
                                'value BLOB, checksum BLOB, used INTEGER)')
                # Increment when a cached geometry or raster algorithm changes.
                self.version = repr((1, shapely.geos_version, shapely.__version__,
                                     numpy.__version__, PIL.__version__)).encode()
            except (OSError, sqlite3.Error) as error:
                self.disable(error)

    def disable(self, error):
        print('Cache unavailable:', error, flush=True)
        if self.db is not None:
            self.db.close()
            self.db = None

    @contextmanager
    def measure(self, name):
        start = perf_counter()
        try:
            yield
        finally:
            with self.lock:
                self.times[name] += perf_counter() - start

    def check_cancel(self):
        if self.cancel_path and self.cancel_path.is_file():
            raise BuildCancelled()

    def ordered(self, fn, values):
        if self.workers == 1:
            for value in values:
                self.check_cancel()
                yield fn(value)
            return
        pending = deque()
        for value in values:
            self.check_cancel()
            pending.append(self.pool.submit(fn, value))
            if len(pending) >= self.workers * 2:
                yield pending.popleft().result()
        while pending:
            self.check_cancel()
            yield pending.popleft().result()

    def render(self, draw, parts):
        # Called on a cache miss only. Queue depth is bounded by the thread pool.
        if self.processes == 1 or self.process_error:
            return draw(parts)
        try:
            with self.lock:
                if self.render_pool is None:
                    self.render_pool = ProcessPoolExecutor(self.processes, mp_context=get_context('spawn'))
                payload = []
                for triangles, color, texture in parts:
                    descriptor = None
                    if texture is not None:
                        if id(texture) not in self.shared:
                            block = SharedMemory(create=True, size=texture.nbytes)
                            self.shared[id(texture)] = block
                            block.buf[:] = memoryview(texture).cast('B')
                        descriptor = (self.shared[id(texture)].name, texture.shape)
                    payload.append((triangles, color, descriptor))
                future = self.render_pool.submit(draw, payload)
            result = future.result()
            with self.lock:
                self.rendered += 1
            return result
        except (BrokenProcessPool, OSError) as exc:
            self.process_error = str(exc)
            print('Using local tile renderer:', exc, flush=True)
            return draw(parts)

    def release_textures(self):
        for block in self.shared.values():
            block.close()
            block.unlink()
        self.shared.clear()

    def cached(self, kind, digest, compute):
        if self.db is None:
            return compute()
        key = sha256(self.version + kind.encode() + digest).digest()
        with self.lock:
            if self.db is not None:
                try:
                    row = self.db.execute('SELECT value,checksum FROM cache WHERE key=?', (key,)).fetchone()
                    if row and isinstance(row[0], bytes) and sha256(key + row[0]).digest() == row[1]:
                        self.stats[kind + 'Hits'] += 1
                        return row[0]
                    self.stats[kind + 'Misses'] += 1
                except sqlite3.Error as error:
                    self.disable(error)
        data = compute()
        with self.lock:
            if self.db is not None and len(data) <= 8 * 1024**2:
                try:
                    self.db.execute('INSERT OR REPLACE INTO cache VALUES (?,?,?,?)',
                                    (key, data, sha256(key + data).digest(), time_ns()))
                    if self.db.total_changes % 256 == 0:
                        self.db.commit()
                        self.trim()
                except sqlite3.Error as error:
                    self.disable(error)
        return data

    def trim(self):
        # Keep at most 512 MiB of payload; SQLite reuses freed pages.
        if (self.db.execute('SELECT sum(length(value)) FROM cache').fetchone()[0] or 0) > 512 * 1024**2:
            self.db.execute('DELETE FROM cache WHERE key IN (SELECT key FROM '
                            '(SELECT key,sum(length(value)) OVER (ORDER BY used DESC) AS bytes '
                            'FROM cache) WHERE bytes > 536870912)')
            self.db.commit()

    def close(self):
        self.pool.shutdown(cancel_futures=True)
        if self.render_pool is not None:
            self.render_pool.shutdown(cancel_futures=True)
        self.release_textures()
        if self.db is not None:
            try:
                self.trim()
                self.db.commit()
            except sqlite3.Error as error:
                self.disable(error)
            else:
                self.db.close()

    def report(self):
        profile = dict(workers=self.workers, cityEngineSeconds=self.native, cityEngineStages=self.native_stages,
                       processes=self.processes, tilesInProcesses=self.rendered, processError=self.process_error,
                       builderSeconds=round(perf_counter()-self.started, 3),
                       seconds={k: round(v, 3) for k, v in self.times.items()}, cache=self.stats)
        text = json.dumps(profile, indent=2)
        print('Export profile:', text, flush=True)
        try:
            self.output.with_suffix('.profile.json').write_text(text, encoding='utf-8')
        except OSError as error:
            print('Cannot save export profile:', error, flush=True)
