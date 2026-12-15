#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""GPU/offscreen end-to-end check of bounded enhancement, pixels and shutdown.

Uses the installed package and real MimickNet engine; never opens hardware.
"""
import argparse
from contextlib import closing
import importlib.util
from pathlib import Path

import cupy as cp
import numpy as np
from nvus import _pw4cm
from nvus.mimicknet import MimickNet
from nvus.scanner_display import Display


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine', type=Path, required=True)
    parser.add_argument('--reference-module', type=Path)
    args = parser.parse_args()
    model = MimickNet(args.engine)
    reference = model
    if args.reference_module:
        spec = importlib.util.spec_from_file_location('nvus._reference_mimicknet', args.reference_module)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        reference = module.MimickNet(args.engine)
    z, x = cp.indices((528, 519), dtype=cp.float32)
    inputs = [(-25 + 24 * cp.sin(z / (9 + i) + x / 17)).astype(cp.float32)
              for i in range(12)]
    enabled = [i % 3 != 1 for i in range(len(inputs))]
    expected = []
    for image, enhance in zip(inputs, enabled):
        planes = cp.stack((image, reference(image) if enhance else image))
        expected.append(cp.asnumpy((cp.clip((planes + 50) / 50, 0, 1) * 255).astype(cp.uint8)))
    display = Display(enabled=True, pretty=True, enhancement=model,
                      enhancement_enabled=True, pinned_readback=True)
    publish = display._publish
    checked = []

    def verify(gray):
        shown = publish(gray)
        np.testing.assert_array_equal(display._pixels, expected[len(checked)])
        checked.append(enabled[len(checked)])
        return shown

    display._publish = verify
    reused = cp.empty_like(inputs[0])
    try:
        display.start(inputs[0].shape, dict(depth_mm=40, dynamic_range_db=50))
        assert display.report['ready'] and display._published == 0
        viewer_pid = display._process.pid
        for image, enhance in zip(inputs, enabled):
            cp.copyto(reused, image)
            display.enhancement_enabled = enhance
            assert display.show(reused, dict(depth_mm=40, dynamic_range_db=50))
            assert len(display._pending) <= 2
            assert display._process.pid == viewer_pid
            reused.fill(123)  # Must not change a queued frame's owned input.
    finally:
        display.close()
    assert checked == enabled
    assert display.report['completed_images'] == len(inputs)
    assert display.report['inferred_images'] == sum(enabled)
    assert display.report['published_images'] == len(inputs)
    assert display._worker is None and display._process is None

    simulation = _pw4cm.parse_args(['--simulate', '--continuous', '--max-seconds=5'])
    with closing(Display(enabled=True, pretty=True)) as waiting:
        waiting.start((528, 519), dict(depth_mm=40, dynamic_range_db=50))
        with _pw4cm.cpp_policy_run(simulation, None, _pw4cm.RunResources(), waiting) as run:
            waiting._closed.set()  # Same signal as EXIT; no show() or frame consumer.
            assert run.executor.wait(2000)
            assert run.executor.status().reason.name == 'Stopped'
        with np.testing.assert_raises_regex(RuntimeError, 'Viewer closed before'):
            with _pw4cm.cpp_policy_run(simulation, None, _pw4cm.RunResources(), waiting):
                raise AssertionError('Closed viewer allowed acquisition to restart')
    assert waiting.report['redraws'] >= 1 and waiting.report['displayed_images'] == 0
    assert waiting._process is waiting._exit_watcher is None

    failed = Display(enabled=False, enhancement=model, enhancement_enabled=True)
    deliver = failed._deliver

    def fail(*args):
        deliver(*args)
        raise RuntimeError('intentional inference failure')

    failed._deliver = fail
    failed.show(inputs[0])
    try:
        failed.close()
    except RuntimeError as error:
        assert str(error) == 'intentional inference failure'
    else:
        raise AssertionError('Worker failure was lost')
    assert failed._worker is None
    print('PASS: 12 exact image pairs, reused inputs, inference toggles, bounded queue, '
          'final-frame drain, worker error propagation and clean viewer shutdown; no ultrasound')


if __name__ == '__main__':
    main()
