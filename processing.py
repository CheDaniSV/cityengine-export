"""Bounded ordered workers and disposable, content-addressed build cache."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor, wait, FIRST_COMPLETED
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


def available_mb():
    if os.name == 'nt':
        import ctypes
        # MEMORYSTATUSEX: two DWORDs followed by eight-byte counters.
        info = (ctypes.c_ulonglong * 8)()
        info[0] = ctypes.sizeof(info)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(info)):
            return info[2] // 1024**2
    return None


def concurrency(requested, free):
    cores = os.cpu_count() or 4
    # Reserve room for CityEngine, the main process and other applications.
    memory_limit = max(1, (free - 3072) // 384) if free is not None else 24
    return max(1, min(24, memory_limit, cores, int(requested or min(16, max(1, cores-2)))))


class Progress:
    """Local ETA for a measurable phase. No extrapolation across different phases."""
    def __init__(self, label, total, workers, history=None, timings=None):
        self.label, self.total, self.workers = label, total, workers
        self.history = history or {}
        self.timings = timings
        self.started = self.last = perf_counter()
        self.update(0)

    def update(self, n, item='', hits=0, fraction=None):
        now = perf_counter()
        if n and n != self.total and now - self.last < .75:
            return
        self.last = now
        seconds = now - self.started
        fraction = fraction if fraction is not None else n / max(1, self.total)
        eta = None
        if 0 < fraction < 1 and n >= 3 and seconds >= 2:
            eta = round(seconds * (1-fraction) / fraction)
        remaining = None
        if self.label in self.history:
            previous, tail = self.history[self.label]
            remaining = round(tail + (eta if eta is not None else previous*(1-fraction)))
        if n == self.total and self.timings is not None:
            self.timings[self.label] = (seconds, now)
        print('Progress: ' + json.dumps(dict(label=self.label, done=n, total=self.total,
              workers=self.workers, item=item, hits=hits, eta=eta, remaining=remaining)), flush=True)


class Processing:
    def __init__(self, job, output, cancel_path=None):
        self.cancel_path = cancel_path
        self.started = perf_counter()
        self.output = Path(output)
        free = available_mb()
        self.workers = concurrency(job.get('workers'), free)
        # Text meshes expand substantially into Python tuples and numeric arrays.
        self.buffer_bytes = min(256, max(32, (free or 8192)//48)) * 1024**2
        self.pool = ThreadPoolExecutor(self.workers)
        self.processes = min(self.workers, max(1, int(job.get('processes') or self.workers)))
        self.render_pool = None
        self.shared = {}
        self.rendered = 0
        self.process_error = None
        self.lock = Lock()
        self.times = Counter()
        self.stats = Counter()
        self.history, self.timings = {}, {}
        self.layer = ''
        self.native = job.get('cityEngineSeconds')
        self.native_stages = job.get('cityEngineStages', {})
        self.db = None
        if job.get('cache', True):
            try:
                root = self.output.parent / '.citymap-cache'
                root.mkdir(exist_ok=True)
                plan = [(l.get('id'), len(l.get('objects', [])), l.get('components'), l.get('maxZoom2d'))
                        for l in job.get('layers', [])]
                self.plan = sha256(json.dumps([plan, self.workers, self.processes], sort_keys=True).encode()).hexdigest()
                self.history_path = root / 'timings.json'
                try:
                    prior = json.loads(self.history_path.read_bytes())
                    if prior['plan'] == self.plan:
                        self.history = {label: (duration, tail) for label, (duration, tail) in prior['phases'].items()
                                        if all(isinstance(t, (int, float)) and 0 <= t < 1e7 for t in (duration, tail))}
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    pass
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

    def ordered(self, fn, values, sizes=None):
        if self.workers == 1:
            for value in values:
                self.check_cancel()
                yield fn(value)
            return
        # Refill free slots even if an earlier object is slow. Commit in source
        # order: feature indices, 3D owners and the order of tile writes depend on it.
        source = iter(values)
        pending, ready = {}, {}
        submitted = emitted = used = 0
        exhausted = False
        while not exhausted or pending or ready:
            self.check_cancel()
            while not exhausted and len(pending) < self.workers and submitted-emitted < 4*self.workers:
                if sizes and submitted < len(sizes) and submitted > emitted and used+sizes[submitted] > self.buffer_bytes:
                    break
                try:
                    value = next(source)
                except StopIteration:
                    exhausted = True
                    break
                pending[self.pool.submit(fn, value)] = submitted
                used += sizes[submitted] if sizes else 0
                submitted += 1
            if emitted in ready:
                used -= sizes[emitted] if sizes else 0
                yield ready.pop(emitted)
                emitted += 1
            elif pending:
                done, _ = wait(pending, timeout=.5, return_when=FIRST_COMPLETED)
                for future in done:
                    ready[pending.pop(future)] = future.result()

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
        if self.timings and hasattr(self, 'history_path'):
            end = perf_counter()
            phases = {name: (round(duration, 3), round(end-finished, 3))
                      for name, (duration, finished) in self.timings.items()}
            try:
                self.history_path.write_text(json.dumps(dict(plan=self.plan, phases=phases)), encoding='utf-8')
            except OSError:
                pass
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
