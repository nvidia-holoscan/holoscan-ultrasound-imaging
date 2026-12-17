# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""PW frame reconstruction through a captured CUDA graph, outside the acquisition loop."""
from collections import deque
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from functools import cached_property
import math

import cupy as cp
import numpy as np

from . import perf, raw, recon, tx
from .live_recon import Beamformer


@dataclass(frozen=True)
class Reconstruction:
    kind: str = 'plane_wave'
    angles_deg: tuple = (0.,)
    depth_mm: float = 40.
    c: float = 1480.
    system_delay_us: float = 0.
    onset_sample: int = 183
    f_number: float = 1.
    grid_frequency_hz: float = 5e6
    iq_profile: str = 'live_fir31'
    db_ref: float | None = None
    db_percentile: float = 99.7
    minimum_iq_samples: int = 0

    def __post_init__(self):
        object.__setattr__(self, 'angles_deg', tuple(self.angles_deg))
        if self.kind != 'plane_wave':
            raise ValueError('reconstruction requires plane waves')
        if self.iq_profile != 'live_fir31':
            raise ValueError('reconstruction requires live_fir31')
        values = (self.depth_mm, self.c, self.system_delay_us, self.f_number,
                  self.grid_frequency_hz, self.db_percentile)
        if not np.isfinite(values).all() or min(self.depth_mm, self.c, self.f_number,
                                              self.grid_frequency_hz) <= 0:
            raise ValueError('invalid reconstruction dimensions or timing')
        if not isinstance(self.onset_sample, int) or self.onset_sample < 0:
            raise ValueError('onset_sample must be a nonnegative integer')
        if (not isinstance(self.minimum_iq_samples, int) or isinstance(self.minimum_iq_samples, bool)
                or not 0 <= self.minimum_iq_samples <= 65536):
            raise ValueError('minimum IQ samples must be an integer in [0, 65536]')
        if not 0 < self.db_percentile <= 100:
            raise ValueError('percentile must be in (0,100]')
        if self.db_ref is not None and (not math.isfinite(self.db_ref) or self.db_ref <= 0):
            raise ValueError('display reference must be positive and finite')
        if not self.angles_deg or not np.isfinite(self.angles_deg).all():
            raise ValueError('finite nonempty reconstruction geometry required')


@dataclass(frozen=True)
class Image:
    complex: object
    envelope: object
    db: object
    metadata: dict


_ELEMENT_INDICES = {side: tuple(raw.element_indices(side)) for side in ('odd', 'even')}


class Processor:
    """One fixed geometry and at most two retained RF frames.

    Owns the graph, intermediate buffers, calibration, and CUDA modules.
    Retains RF and caller images through their completion events.
    """
    def __init__(self, settings):
        self.settings = settings
        self._key = self._plan = self._decoder = None
        self._reference = settings.db_ref
        self._reference_host = None
        self._graph = self._ready = None
        self._closed = False
        self._pending = deque()
        self._last_completion = None

    @cached_property
    def _profiles(self):
        return [tuple(tx.plane_wave_delays(math.radians(v), c=self.settings.c))
                for v in self.settings.angles_deg]

    def _validate(self, observation):
        events = tuple(observation.prepared.events)
        records = tuple(observation.records)
        if not getattr(observation, 'complete', True) or not events or len(records) != len(events):
            raise ValueError('incomplete observation')
        ids = [e.event_id for e in events]
        if len(set(ids)) != len(ids):
            raise ValueError('duplicate event ID')
        for event, record in zip(events, records):
            if not getattr(record, 'valid', True) or record.event_id != event.event_id:
                raise ValueError('invalid or reordered event record')
            if hasattr(record, 'samples') and record.samples != event.samples:
                raise ValueError('record sample count differs from prepared event')
            if tuple(event.element_indices) != _ELEMENT_INDICES.get(event.rx_side):
                raise ValueError('physical element mapping differs from reconstruction')
            if record.rx_side != {'odd':0, 'even':1}.get(event.rx_side):
                raise ValueError('receive mux does not match prepared event')
        profiles = self._profiles
        groups = {}
        signatures = []
        for event in events:
            request = event.request
            geometry = request.geometry_id
            if not isinstance(geometry,int) or not 0 <= geometry < len(profiles):
                raise ValueError('unknown geometry ID')
            if tuple(event.delays_half_cycles) != profiles[geometry]:
                raise ValueError('achieved transmit delays differ from reconstruction geometry')
            if len(request.transmit.aperture) != 128 or not all(request.transmit.aperture):
                raise ValueError('this reconstruction requires the full transmit aperture')
            waveform = request.transmit.waveform
            signature = (event.actual_frequency_hz, waveform.cycles, waveform.quiet,
                         event.samples, event.start_us, event.interval_ns)
            signatures.append(signature)
            groups.setdefault((geometry,event.rx_side),[]).append(event)
            if request.pair_id is not None or request.transmit.invert:
                raise ValueError('reconstruction does not support pulse inversion')
        if any(e.samples <= self.settings.onset_sample for e in events):
            raise ValueError('onset must lie within acquired RF')
        if len(set(signatures)) != 1:
            raise ValueError('waveform/timing/window mismatch; separate acquisition groups required')
        for geometry in range(len(profiles)):
            for side in ('odd','even'):
                group=groups.get((geometry,side),[])
                if len(group)!=1:
                    raise ValueError('each geometry requires both receive halves exactly once')
        return events, signatures[0]

    def plan_for(self, observation, validated=None):
        _, signature = validated or self._validate(observation)
        key = (observation.prepared.id, observation.prepared.config_id, signature)
        if key != self._key:
            frequency, cycles = signature[:2]
            s = self.settings
            plan = recon.make_plan(depth=s.depth_mm*1e-3,c=s.c,demod_freq=frequency,
                                   f_number=s.f_number,rx_half='both',grid_frequency_hz=s.grid_frequency_hz,
                                   minimum_iq_samples=s.minimum_iq_samples)
            recon.set_plan_frequency(plan,frequency,burst_cycles=cycles)
            plan.system_delay_s=s.system_delay_us*1e-6
            self._decoder = Beamformer(plan)
            self._plan,self._key=plan,key
            self._reference=s.db_ref
            self._reference_host=None
        return self._plan

    def _finish_image(self, observation, compound, events):
        correlation = getattr(observation, 'id', 0)
        with perf.gpu('postprocess.bmode', correlation):
            envelope=cp.abs(compound)
            if self._reference is None:
                self._reference=cp.maximum(recon.norm_reference(envelope,self.settings.db_percentile),
                                           cp.float32(1e-12))
            db=recon.to_db(envelope,self._reference)
        # Calibration is fixed until the plan changes. Re-reading this GPU
        # scalar every frame would block behind all preceding stream work.
        if self._reference_host is None:
            self._reference_host=float(self._reference)
        metadata=dict(prepared_id=observation.prepared.id,event_ids=[e.event_id for e in events],
                      reconstruction=asdict(self.settings),iq_profile=self.settings.iq_profile,
                      pulse_inversion=None,
                      display_reference=self._reference_host,display_range_db=50.,
                      focused=None)
        return Image(compound,envelope,db,metadata)

    def process(self, observation):
        with perf.cpu('reconstruct', getattr(observation, 'id', 0)):
            if hasattr(observation, 'gpu_rf'):
                lease = observation.gpu_rf()
            else:
                observation.wait_ready()
                lease = nullcontext(observation.rf)
            with lease as pages:
                with perf.gpu('reconstruct.frame', getattr(observation, 'id', 0)):
                    return self._process_rf_ready(observation, pages)

    def _process_rf_ready(self, observation, raw_pages):
        if self._closed:
            raise RuntimeError('Frame processor is closed')
        while self._pending and self._pending[0][0].done:
            self._pending.popleft()
        if len(self._pending) >= 2:
            self._pending[0][0].synchronize()
            self._pending.popleft()
        if self._last_completion is not None:
            # Callers may change CUDA streams. Fixed pointer-table storage
            # must not be overwritten before the preceding graph consumes it.
            cp.cuda.get_current_stream().wait_event(self._last_completion)
            # The host staging table is mutable too: finish its previous
            # upload before set_pages() writes it again.
            self._ready.synchronize()
        validated = self._validate(observation)
        events, signature = validated
        key = (observation.prepared.id, observation.prepared.config_id, signature)
        if self._key is not None and key != self._key:
            raise ValueError('Frame processor requires fixed geometry and calibration')
        plan = self.plan_for(observation, validated)
        if len(raw_pages) != len(events):
            raise ValueError('Missing RF buffers')
        pages = {}
        for event, raw in zip(events, raw_pages):
            host = np.frombuffer(raw, dtype=np.uint8) if isinstance(
                raw, (bytes, bytearray, memoryview)) else raw
            page = cp.asarray(host)
            if page.dtype != cp.uint8 or page.ndim != 1 or page.size != event.samples * 96:
                raise ValueError('RF shape/type differs from prepared event')
            pages[event.event_id] = page
        ordered = sorted(events, key=lambda e: (
            {'odd': 0, 'even': 1}[e.rx_side], e.request.geometry_id))
        angles = tuple(map(math.radians, self.settings.angles_deg))
        n_angles = len(angles)
        self._decoder.set_pages([pages[e.event_id] for e in ordered])
        shape = (n_angles, 128, plan.n_keep)
        if self._graph is None:
            # Fixed addresses make the three launches replayable. The decoder
            # skips its zero tail, so this buffer must start zero-filled.
            self._channels = cp.zeros(shape, cp.complex64)
            launches = (self._decoder.baseband_launch(
                len(ordered), self.settings.onset_sample, self._channels, n_angles),
                *self._decoder.compound_launches(self._channels, angles))
            capture = cp.cuda.Stream(non_blocking=True)
            with capture:
                capture.begin_capture()
                try:
                    for kernel, grid, block, arguments in launches:
                        kernel(grid, block, arguments)
                except BaseException:
                    try:
                        capture.end_capture()
                    except Exception:
                        pass
                    raise
                self._graph = capture.end_capture()
            self._ready = cp.cuda.Event(disable_timing=True)
        compound = cp.empty((plan.nz, plan.nx), cp.complex64)
        self._ready.record(cp.cuda.get_current_stream())
        retention = cp.cuda.Event(disable_timing=True)
        # Retain native RF owners and temporary uploads even if the caller
        # immediately discards its image; all work follows the caller's stream.
        self._pending.append((retention, (tuple(pages.values()), compound)))
        try:
            self._graph.launch(cp.cuda.get_current_stream())
            cp.copyto(compound, self._decoder._image)
            image = self._finish_image(observation, compound, events)
            retention.record(cp.cuda.get_current_stream())
            self._last_completion = retention
        except BaseException:
            cp.cuda.get_current_stream().synchronize()
            self._pending.clear()
            self._closed = True
            raise
        return image

    def close(self):
        for completed, owners in self._pending:
            completed.synchronize()
        self._pending.clear()
        self._closed = True

    def __del__(self):
        if getattr(self, '_graph', None) is not None:
            self.close()

    @property
    def plan_json(self):
        return ('{"backend":"cuda","stages":["decode","das","reduce"]}'
                if self._graph is not None else None)
