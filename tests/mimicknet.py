#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Offline GPU inference, model parity and asset reuse; never opens the scanner."""
import argparse
import hashlib
import json
import shutil
from pathlib import Path
import ssl
from tempfile import TemporaryDirectory

import cupy as cp
import numpy as np
from onnx.reference import ReferenceEvaluator

from nvus.mimicknet import DISPLAY_GAIN_DB, EngineCompatibilityError, MimickNet
from nvus import mimicknet_setup as setup


class Response:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exception):
        return False

    def read(self, size=-1):
        return self.payload if size is None or size < 0 else self.payload[:size]


def download():
    writes, sizes, calls = [], [], []
    urlopen, write_bytes = setup.urlopen, Path.write_bytes

    class Served(Response):
        def read(self, size=-1):
            sizes.append(size)
            return super().read(size)

    def record(path, data):
        writes.append(path.suffix)
        return write_bytes(path, data)

    def attempt(payload, expected):
        def serve(*arguments, **options):
            calls.append(options)
            return Served(payload)

        setup.urlopen = serve
        with TemporaryDirectory() as directory:
            try:
                setup.prepare(Path(directory) / 'mimicknet.engine')
            except ValueError as error:
                assert expected in str(error), str(error)
            else:
                raise AssertionError(f'Accepted a download that should fail: {expected}')

    Path.write_bytes = record
    try:
        attempt(b'not the pinned model', 'checksum mismatch')
        assert '.h5' not in writes, 'Wrote unverified weights to disk'
        print('PASS: wrong-checksum download rejected before any weights reach disk')
        oversize = bytes(4 << 20)
        sizes.clear()
        attempt(oversize, 'exceed')
        assert sizes and all(s is not None and 0 <= s < len(oversize) for s in sizes), sizes
        assert '.h5' not in writes, 'Wrote an oversize download to disk'
        print('PASS: oversize download rejected from a bounded read')
        context = calls[0].get('context')
        assert isinstance(context, ssl.SSLContext), 'Download did not pass an explicit TLS context'
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        assert context.minimum_version >= ssl.TLSVersion.TLSv1_2
        print('PASS: download uses a certificate- and hostname-verifying TLS 1.2+ context')
    finally:
        setup.urlopen, Path.write_bytes = urlopen, write_bytes


def parity(engine):
    operation = MimickNet(engine)
    reference = ReferenceEvaluator(str(engine.with_suffix('.onnx')))
    for shape, constant in (((32, 48), False), ((31, 33), False), ((32, 48), True),
                            ((528, 519), False), ((527, 519), False)):
        image = np.random.default_rng(42).uniform(-90., 0., shape).astype(np.float32)
        if constant:
            image.fill(-40.)
        with cp.cuda.Stream(non_blocking=True):
            source = cp.asarray(image)
            actual = cp.asnumpy(operation.validate(source))
            np.testing.assert_array_equal(cp.asnumpy(source), image)
        assert actual.shape == shape and np.all(np.isfinite(actual))
        assert actual.min() >= -50 and actual.max() <= 0
        if shape[0] > 32:
            continue
        normalized = np.maximum(image - image.max(), -80.)
        normalized = (normalized - normalized.min()) / max(np.ptp(normalized), 1e-12)
        extra = [(-size) % 16 for size in shape]
        # Upstream make_shape pads both sides, then prepends any odd remainder.
        padded = np.pad(normalized, [(n // 2, n // 2) for n in extra], mode='symmetric')
        padded = np.pad(padded, [(n % 2, 0) for n in extra], mode='symmetric')[None, None]
        expected = reference.run(None, {'image': padded})[0][0, 0]
        z, x = [(n + 1) // 2 for n in extra]
        expected = np.clip(expected[z:z+shape[0], x:x+shape[1]] * 50 - 50 + DISPLAY_GAIN_DB, -50, 0)
        np.testing.assert_allclose(actual, expected, rtol=0, atol=.001)
    print('PASS: GPU/reference parity, odd/constant inputs, full PW4cm grids and source preservation')


def assets(engine):
    paths = [engine.with_suffix(suffix) for suffix in ('.h5', '.onnx', '.engine', '.json')]
    before = [(path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest()) for path in paths]
    download = setup.urlopen
    setup.urlopen = lambda *a, **k: (_ for _ in ()).throw(AssertionError('Reuse attempted a download'))
    try:
        setup.prepare(engine)
    finally:
        setup.urlopen = download
    assert before == [(p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest()) for p in paths]
    with TemporaryDirectory() as directory:
        target = Path(directory) / 'mimicknet.engine'
        for path in paths:
            shutil.copy2(path, target.with_suffix(path.suffix))
        original = json.loads(engine.with_suffix('.json').read_text())
        for key in ('gpu', 'tensorrt'):
            changed = dict(original, build=dict(original['build'], **{key: 'incompatible'}))
            sidecar = target.with_suffix('.json')
            sidecar.write_text(json.dumps(changed))
            try:
                MimickNet(target)
            except EngineCompatibilityError as error:
                assert 'incompatible' in str(error)
            else:
                raise AssertionError(f'Accepted incompatible {key}')
            assert json.loads(sidecar.read_text()) == changed
        # Old deployments used capitalized keys and shipped only engine + JSON.
        legacy = dict(original, build={'TensorRT': '11.1.0.106', 'GPU': 'NVIDIA GB10'})
        sidecar.write_text(json.dumps(legacy))
        target.with_suffix('.h5').unlink()
        target.with_suffix('.onnx').unlink()
        old_assets = {path.name: path.read_bytes() for path in (target, sidecar)}
        download = setup.urlopen
        setup.urlopen = lambda *a, **k: (_ for _ in ()).throw(OSError('download unavailable'))
        try:
            try:
                setup.prepare(target)
            except OSError as error:
                assert 'download unavailable' in str(error)
            else:
                raise AssertionError('Ignored a failed rebuild')
        finally:
            setup.urlopen = download
        assert all((target.parent / name).read_bytes() == data
                   for name, data in old_assets.items())
        # Use pinned local weights so the rebuild check needs no network.
        setup.urlopen = lambda *a, **k: engine.with_suffix('.h5').open('rb')
        try:
            setup.prepare(target)
        finally:
            setup.urlopen = download
        parity(target)
        changed = dict(original, engine_sha256='corrupt')
        sidecar.write_text(json.dumps(changed))
        try:
            setup.prepare(target)
        except RuntimeError as error:
            assert 'Existing assets preserved' in str(error)
        else:
            raise AssertionError('Rebuilt assets with a corrupt checksum')
        assert json.loads(sidecar.read_text()) == changed
        weights = Path(directory) / 'bad.h5'
        weights.write_bytes(b'not the pinned model')
        try:
            setup.export_onnx(weights, weights.with_suffix('.onnx'))
        except ValueError as error:
            assert 'checksum mismatch' in str(error)
        else:
            raise AssertionError('Accepted corrupt weights')
    print('PASS: offline reuse, legacy engine rebuild, failed rebuild preservation and corrupt-asset rejection')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('engine', type=Path)
    args = parser.parse_args()
    download()
    parity(args.engine)
    assets(args.engine)
