# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Optional native timing spans; CUDA events follow the caller's current stream."""
from contextlib import nullcontext
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import resource
import sys
import threading
import time

_active = False
_noop = nullcontext()
_bound = threading.local()


def cpu(block, correlation=0):
    if not _active:
        return _noop
    from . import _scanner
    return _scanner.perf_cpu(block, correlation)


def gpu(block, correlation=0):
    if not _active:
        return _noop
    import cupy as cp
    from . import _scanner
    if not getattr(_bound, 'done', False):
        # The recorder rejects a span begun without its primary context current,
        # and a thread's first span can precede its first CuPy call.
        cp.cuda.Device().use()
        _bound.done = True
    return _scanner.perf_gpu(block, cp.cuda.get_current_stream().ptr, correlation)


class Recording:
    """One session per process; close only after acquisition and restoration stop."""
    def __init__(self, directory, metadata, *, warmup_seconds=2, use_gpu=True, defer=False):
        self.directory = Path(directory)
        self.metadata = metadata
        self.warmup_seconds = warmup_seconds
        self.use_gpu = use_gpu
        self.started = None
        self.closed = False
        if not defer:
            self.start()

    def start(self):
        global _active
        from . import _scanner
        if self.started is not None or self.closed:
            raise RuntimeError('A performance session can only start once')
        if _active or _scanner.perf_enabled():
            raise RuntimeError('A performance recording is already active')
        environment = dict(machine=platform.machine(), system=platform.platform(),
                           python=platform.python_version(), packages={},
                           cpu_affinity=sorted(os.sched_getaffinity(0)),
                           execution={key: os.environ.get(key) for key in
                                      ('NVUS_ACQUIRE_CPU', 'CUDA_VISIBLE_DEVICES')})
        for package in ('numpy', 'cupy-cuda13x', 'cupy-cuda12x', 'hololink', 'holoscan', 'holoscan-core-cu13',
                        'holoscan-vision-cu13', 'holoscan-visualization-cu13', 'tensorrt'):
            try:
                environment['packages'][package] = importlib.metadata.version(package)
            except importlib.metadata.PackageNotFoundError:
                pass
        device = -1
        if self.use_gpu:
            import cupy as cp
            device = cp.cuda.Device().id
            properties = cp.cuda.runtime.getDeviceProperties(device)
            environment['gpu'] = dict(ordinal=device, name=properties['name'].decode(),
                                      total_memory=properties['totalGlobalMem'])
            environment['cuda_driver'] = cp.cuda.runtime.driverGetVersion()
            environment['cuda_runtime'] = cp.cuda.runtime.runtimeGetVersion()
            environment['cupy'] = cp.__version__
        metadata = dict(self.metadata, schema='nvus.perf.v1', environment=environment,
                        warmup_seconds=self.warmup_seconds)
        _scanner.perf_start(str(self.directory), json.dumps(metadata, allow_nan=False),
                            self.warmup_seconds, 8192, device)
        self.started = time.monotonic()
        self.usage = resource.getrusage(resource.RUSAGE_SELF)
        _active = True

    def close(self, result=None, error=None):
        global _active
        if self.closed:
            return
        from . import _scanner
        self.closed = True
        if self.started is None:
            return
        _active = False
        failure = None
        try:
            _scanner.perf_stop()
        except Exception as exc:
            failure = exc
        wall = time.monotonic() - self.started
        usage = resource.getrusage(resource.RUSAGE_SELF)
        user = usage.ru_utime - self.usage.ru_utime
        system = usage.ru_stime - self.usage.ru_stime
        final_error = error or failure
        report = dict(complete=final_error is None, result=result,
                      error=str(final_error) if final_error else None,
                      process=dict(wall_seconds=wall, user_seconds=user,
                                   system_seconds=system,
                                   cpu_core_equivalents=(user + system) / wall if wall else 0))
        try:
            with (self.directory / 'run.json').open('x') as output:
                json.dump(report, output, indent=2, allow_nan=False)
                output.write('\n')
        except Exception as exc:
            failure = failure or exc
        if failure is not None and error is not None:
            print(f'Performance finalization also failed: {failure}', file=sys.stderr)
        if failure is not None and error is None:
            raise failure
