#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Installed PW4cm CLI and HSDK simulation; never opens hardware."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from nvus import _pw4cm, _scanner as cpp
from nvus.native_observation import read_native_observation


def cli(*options, expected=0):
    result = subprocess.run([sys.executable, '-m', 'nvus.cli', 'run', 'pw4cm',
                             *options, '--format', 'json'], capture_output=True, text=True)
    assert result.returncode == expected, result.stderr
    return json.loads(result.stdout) if result.stdout else None


def main():
    report = cli('--dry-run')
    assert report['effect'] == 'offline' and report['ok']
    assert 'requires a terminal' in cli(expected=1)['error']
    assert '--pretty' in report['arguments'] and '--continuous' in report['arguments']
    assert '--mimicknet' not in report['arguments']
    assert '--mimicknet' in cli('--dry-run', '--mimicknet')['arguments']
    for options in (('--pipeline', 'native'), ('--rollout-length', '1'), ('--frames', '0'), ('--duration', 'nan'), ('--duration', '0s'),
                    ('--duration', '3m'), ('--continuous', '--duration', '2m')):
        cli(*options, expected=2)
    assert '--max-seconds=120.0' in cli('--dry-run', '--duration', '2m')['arguments']
    assert '--continuous' in cli('--dry-run', '--continuous')['arguments']
    assert 'require --output' in cli('--dry-run', '--record-frames', '2', expected=1)['error']
    with TemporaryDirectory() as directory:
        for invalid in ('0', '-1', 'invalid'):
            cli('--dry-run', '--output', directory + '/invalid',
                '--record-frames', invalid, expected=2)
        cli('--dry-run', '--output', directory + '/unbounded',
            '--record-frames', 'all', expected=2)
        perf_path = str(Path(directory) / 'perf')
        preview = cli('--dry-run', '--frames', '4', '--perf', perf_path, '--perf-warmup', '0')
        assert f'--perf={perf_path}' in preview['arguments'] and not Path(perf_path).exists()
        _pw4cm.main(['--simulate', *preview['arguments'][1:]])
        assert json.loads((Path(perf_path) / 'summary.json').read_text())['complete']
        assert json.loads((Path(perf_path) / 'run.json').read_text())['complete']
        recording = str(Path(directory) / 'recording')
        report = cli('--dry-run', '--frames', '2', '--headless',
                     '--output', recording)
        assert '--no-display' in report['arguments']
        result = _pw4cm.main(['--simulate', *report['arguments'][1:]])['result']
        assert result['simulated'] and result['frames'] == 2 and result['received_events'] == 128
        assert result['completed_logical_transmits'] == 64
        assert result['completion'] == 'Repetitions' and Path(recording).is_dir()
        observations = list((Path(recording) / 'observations').glob('observation_*'))
        assert len(observations) == 1
        for path in observations:
            observation = read_native_observation(path)
            assert observation.complete and len(observation.records) == len(observation.rf) == 64
            for record, payload in zip(observation.records, observation.rf, strict=True):
                assert payload == bytes([record.event_id]) * (record.samples * 96)
        metadata = json.loads((Path(recording) / 'metadata.json').read_text())
        writer = metadata['recorded']['writer']
        assert writer['written'] == writer['submitted'] == 1
        assert writer['peak_slots'] <= writer['slot_capacity'] == 16
        for label, stopping, skip in (('frames', ('--frames', '4'), 1),
                                      ('duration', ('--duration', '.1s'), 1)):
            root = Path(directory) / label
            report = cli('--dry-run', *stopping, '--headless', '--output', str(root),
                         '--record-frames', 'all', '--record-skip', str(skip))
            result = _pw4cm.main(['--simulate', *report['arguments'][1:]])['result']
            manifest = json.loads((root / 'metadata.json').read_text())
            acquired = result['received_events'] // 64
            assert result['frames'] == result['completed_groups'] == acquired
            expected = acquired - skip
            assert expected > 0
            assert manifest['acceptance']['complete']
            assert manifest['requested']['record_rf_frames'] == 'all'
            assert manifest['recorded']['count'] == expected
            assert manifest['recorded']['writer']['written'] == expected
            saved = sorted((root / 'observations').glob('observation_*'),
                           key=lambda p: int(p.name.rsplit('_', 1)[1]))
            assert [read_native_observation(p).boundary for p in saved] == list(range(skip + 1, acquired + 1))
        limits = cpp.PolicyLimits()
        limits.groups = 1
        executor = cpp.PolicyExecutor(cpp.FakeHardware(),
            cpp.Pw4cmPolicy([-7.75 + .5*i for i in range(32)]), 32, limits)
        try:
            executor.start()
            frame = executor.next(5000).observation
            writer_path = Path(directory) / 'writer-failure'
            writer = cpp.RfRecorder(str(writer_path), sum(b.size for b in frame.buffers))
            collision = writer_path / f'observation_{frame.run_id}_{frame.id}'
            collision.mkdir()
            sentinel = collision / 'rf.bin'
            sentinel.write_bytes(b'preserve existing recording')
            writer.submit(frame, '{"schema":2}')
            for _ in range(2):
                try:
                    writer.close()
                except RuntimeError as error:
                    assert 'already exists' in str(error)
                else:
                    raise AssertionError('asynchronous disk error was not reported')
            assert sentinel.read_bytes() == b'preserve existing recording'
            assert writer.statistics['written'] == 0
        finally:
            executor.stop()
            executor.wait()
    report = cli('--dry-run', '--duration', '1s', '--headless')
    result = _pw4cm.main(['--simulate', *report['arguments'][1:]])['result']
    assert result['simulated'] and result['completion'] == 'TimeLimit'
    print('PASS: PW4cm CLI, stopping options, recording and HSDK execution; no hardware')


if __name__ == '__main__':
    main()
