#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Offline installed-package check: native simulation, GPU replay and timing output.

Requires a real CUDA device. Never opens ultrasound hardware.
"""
import argparse
import csv
import json
from pathlib import Path

import cupy as cp
from nvus import _pw4cm, perf
from nvus.native_observation import read_native_observation
from nvus.scanner_processing import Processor, Reconstruction


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir()
    _pw4cm.main(['--simulate', '--frame-limit=4', '--perf-warmup=0',
                f'--perf={args.output / "cpu"}',
                f'--record-rf-dir={args.output / "rf"}',
                '--record-rf-frames=1', '--record-rf-skip=0'])
    reconstruction = _pw4cm.main(['--simulate', '--process', '--no-display',
                                  '--frame-limit=4'])['result']['cadence']
    intervals = reconstruction['reconstruction_completion_intervals']
    assert intervals['count'] == 3 and intervals['mean_ms'] > 0
    assert reconstruction['reconstruction_fps'] == 1000 / intervals['mean_ms']
    observations = list((args.output / 'rf' / 'observations').glob('*/observation.json'))
    if len(observations) != 1:
        raise RuntimeError('Expected exactly one saved observation')
    observation = read_native_observation(observations[0].parent)
    processor = Processor(Reconstruction(angles_deg=tuple(-7.75 + .5*i for i in range(32)),
                                         iq_profile='live_fir31', db_percentile=99.7))
    stream = cp.cuda.Stream(non_blocking=True)
    with stream:
        original = processor.process(observation).db.copy()
    stream.synchronize()
    recording = perf.Recording(args.output / 'gpu',
        dict(workload=dict(kind='saved_simulated_rf', frames=4), provenance={}),
        warmup_seconds=0)
    error = None
    try:
        with stream:
            for _ in range(4):
                measured = processor.process(observation).db
                if not bool(cp.all(cp.isfinite(measured))):
                    raise RuntimeError('Nonfinite reconstructed image')
                if not bool(cp.array_equal(original, measured)):
                    raise RuntimeError('Recording changed reconstructed pixels')
    except BaseException as exc:
        error = exc
        raise
    finally:
        recording.close(dict(frames=4, exact_pixels=True), error)
    processor.close()
    for directory, required in (
            ('cpu', {'plan', 'compile', 'acquire.shot', 'group.assemble'}),
            ('gpu', {'reconstruct.frame',
                     'postprocess.bmode'})):
        path = args.output / directory
        summary = json.loads((path / 'summary.json').read_text())
        with (path / 'samples.csv').open() as source:
            blocks = {row['block'] for row in csv.DictReader(source)}
        if not summary['complete'] or not required <= blocks:
            raise RuntimeError(f'Incomplete {directory} timings: {required - blocks}')
    for collision in (False, True):
        directory = args.output / ('error-collision' if collision else 'error')
        recording = perf.Recording(directory, {}, warmup_seconds=0, use_gpu=False)
        if collision:
            (directory / 'run.json').mkdir()
        primary = RuntimeError('intentional offline processing failure')
        error = None
        try:
            try:
                with perf.cpu('check.exception'):
                    raise primary
            except BaseException as exc:
                error = exc
                raise
            finally:
                recording.close(error=error)
        except RuntimeError as exc:
            if exc is not primary:
                raise RuntimeError('Recording replaced the primary failure') from exc
        else:
            raise RuntimeError('Timing context swallowed the primary failure')
        if not collision:
            failed = json.loads((directory / 'run.json').read_text())
            if failed['complete'] or failed['error'] != str(primary):
                raise RuntimeError('Failed processing was reported as complete')
    print('PASS: simulated acquisition, exact GPU replay pixels, non-default stream timing, '
          'failure preservation; no ultrasound')


if __name__ == '__main__':
    main()
