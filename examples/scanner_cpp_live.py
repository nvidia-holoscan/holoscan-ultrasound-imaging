#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Live PW4cm with a C++ policy/compiler/control loop and Python setup/viewer.

Inspection and simulation never open hardware. With --commissioning:
This will start the ultrasound hardware. No Python per-frame policy or packet compiler.
"""
import argparse
from collections import deque
from contextlib import closing, contextmanager, nullcontext
import hashlib
import json
import math
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time

if not __package__ and not os.environ.get('NVUS_USE_INSTALLED'):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import nvus
from nvus import perf
from nvus.hardware import ownership
from nvus import _scanner as cpp
from nvus.native_observation import observation_view, prepared_view
from nvus.pipeline import PW4CM
from nvus.scanner import ObservationRecorder
from nvus.scanner_sequence import BoardConfig
from nvus.scanner_timing import Cadence, inspect_timing


REPOSITORY = (Path.cwd() if __package__ == 'nvus'
              else Path(__file__).resolve().parents[1])


def file_sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def command_output(*command):
    result = subprocess.run(command, cwd=REPOSITORY, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        raise RuntimeError(f'{" ".join(command)} failed: {result.stderr.strip()}')
    return result.stdout.strip()


def verify_installed_python():
    """Refuse an installed environment whose Python package differs from this tree."""
    execution_build = dict(holoscan_version=cpp.holoscan_version,
                           allowed_cpus=sorted(os.sched_getaffinity(0)),
                           requested_acquisition_cpu=os.environ.get('NVUS_ACQUIRE_CPU'))
    for name in ('NVUS_ACQUIRE_CPU',):
        value = os.environ.get(name)
        if value is not None and (not value.isascii() or not value.isdecimal()
                                  or int(value) not in execution_build['allowed_cpus']):
            raise RuntimeError(f'{name} must select a CPU in the process allowance')
    libraries = {Path(line.split()[-1]).resolve()
                 for line in Path('/proc/self/maps').read_text().splitlines()
                 if 'libholoscan_core.so' in line}
    expected = Path(cpp.holoscan_library).resolve()
    if libraries != {expected}:
        raise RuntimeError(f'HSDK runtime differs from build: {libraries}; expected {expected}')
    execution_build['holoscan_library'] = str(expected)
    execution_build['holoscan_library_sha256'] = file_sha256(expected)
    if not os.environ.get('NVUS_USE_INSTALLED'):
        extension = Path(cpp.__file__).resolve()
        return {'mode': 'source-tree', 'verified': False,
                'extension': str(extension),
                'extension_sha256': file_sha256(extension),
                'sdk_available': cpp.sdk_available, **execution_build}
    source = REPOSITORY / 'python' / 'nvus'
    if not source.is_dir():
        raise RuntimeError('Run PW4cm from the project folder')
    installed = Path(nvus.__file__).resolve().parent
    extension = Path(cpp.__file__).resolve()
    if installed == source.resolve() or extension.parent != installed:
        raise RuntimeError('Expected the installed nvus package and native extension; unset PYTHONPATH')
    mismatches = []
    hashes = {}
    files = {str(path.relative_to(source)): path for path in [*source.glob('*.py'), *source.glob('kernels/*.cu')]}
    files['_pw4cm.py'] = REPOSITORY / 'examples' / 'scanner_cpp_live.py'
    for name, path in sorted(files.items()):
        target = installed / name
        source_hash = file_sha256(path)
        installed_hash = file_sha256(target) if target.is_file() else None
        hashes[name] = source_hash
        if installed_hash != source_hash:
            mismatches.append(name)
    if mismatches:
        raise RuntimeError('Installed nvus Python differs from this checkout: '
                           + ', '.join(mismatches))
    inputs = [REPOSITORY / 'CMakeLists.txt', *sorted((REPOSITORY / 'cpp').rglob('*.cpp')),
              *sorted((REPOSITORY / 'cpp').rglob('*.hpp'))]
    identity = ''.join(
        f'{path.relative_to(REPOSITORY)}:{file_sha256(path)}\n'
        for path in sorted(inputs))
    native_hash = hashlib.sha256(identity.encode()).hexdigest()
    if getattr(cpp, 'native_source_sha256', None) != native_hash:
        raise RuntimeError('Installed native extension differs from this checkout')
    return {'mode': 'installed', 'verified': True, 'package': str(installed),
            'build_revision': getattr(cpp, 'repository_revision', None),
            'source_sha256': hashes, 'extension': str(extension),
            'extension_sha256': file_sha256(extension),
            'sdk_available': cpp.sdk_available, **execution_build}


def repository_metadata():
    git = ('git', '-c', f'safe.directory={REPOSITORY}')
    status = command_output(*git, 'status', '--porcelain', '--untracked-files=no')
    return dict(path=str(REPOSITORY),
                branch=command_output(*git, 'branch', '--show-current'),
                revision=command_output(*git, 'rev-parse', 'HEAD'), dirty=bool(status))


class RfRecording:
    """Bounded caller-side persistence for completed, owned observations."""
    RUN_METADATA_RESERVE_BYTES = 1024 * 1024
    FRAME_METADATA_RESERVE_BYTES = 2 * 1024 * 1024

    def __init__(self, args, prepared, environment):
        self.directory = args.record_rf_dir.resolve()
        self.skip = args.record_rf_skip
        self.frames = args.record_rf_frames
        self.paths = []
        self.connection = {}
        raw_per_frame = sum(event.samples * 96 for event in prepared.events)
        # Serial receive cannot acquire faster than the total sample window.
        capture_seconds = sum(event.samples for event in prepared.events) / prepared.board.sample_rate_hz
        estimated_frames = self.frames or (max(0, args.frame_limit - self.skip)
            if args.frame_limit else math.ceil(args.max_seconds / capture_seconds))
        self.raw_bytes = raw_per_frame * estimated_frames
        self.estimated_bytes = (self.raw_bytes + self.RUN_METADATA_RESERVE_BYTES
                                + estimated_frames * self.FRAME_METADATA_RESERVE_BYTES)
        self.repository = repository_metadata()
        parent = self.directory.parent
        if not parent.is_dir():
            raise ValueError('record-rf-dir parent must already exist')
        available = shutil.disk_usage(parent).free
        if available < self.estimated_bytes:
            raise RuntimeError(
                f'Insufficient recording space: need {self.estimated_bytes} bytes, '
                f'only {available} bytes available')
        self.available_bytes_before = available
        self.directory.mkdir()  # Never merge with or overwrite prior results.
        self.recorder = ObservationRecorder(self.directory / 'observations', prepared,
                                            device=0 if args.commissioning else -1)
        self.environment = environment
        print(f'RF recording estimate: {self.raw_bytes} raw bytes; '
              f'{self.estimated_bytes} bytes including metadata reserve; '
              f'{available} bytes available')

    def consume(self, frame_index, observation):
        if frame_index < self.skip or (self.frames and len(self.paths) >= self.frames):
            return
        path = self.recorder.write(observation)
        self.paths.append(str(path.relative_to(self.directory)))

    def expected_frames(self, received_events):
        # PW4cm receives 64 shots per frame; a timed run may end mid-frame.
        return self.frames or max(0, received_events // 64 - self.skip)

    def manifest(self, args, initial, summary, error):
        result = summary.get('result', {})
        connection = result.get('connection', self.connection)
        return dict(
            schema='nvus.rx-attenuation-run.v1',
            status='complete' if error is None else 'failed',
            error=None if error is None else f'{type(error).__name__}: {error}',
            command=' '.join(shlex.quote(value) for value in sys.argv),
            repository=self.repository, environment=self.environment,
            requested=dict(frame_limit=args.frame_limit,
                continuous=args.continuous, max_seconds=args.max_seconds,
                record_rf_skip=self.skip, record_rf_frames=self.frames or 'all',
                rollout_length=PW4CM.rollout_length,
                queue_capacity=PW4CM.queue_capacity,
                receive_attenuation_code=initial.board.receive_attenuation_code,
                receive_source_ohms=initial.board.receive_source_ohms,
                receive_dtgc_start_db=initial.board.receive_dtgc_start_db,
                receive_dtgc_start_us=initial.board.receive_dtgc_start_us,
                receive_dtgc_ramp_us=initial.board.receive_dtgc_ramp_us,
                fpga_auto_sync_start=args.fpga_auto_sync_start,
                fpga_auto_sync_guard_us=args.fpga_auto_sync_guard_us,
                fpga_auto_sync_pri_us=args.fpga_auto_sync_pri_us,
                rx_arm_delay_s=args.rx_arm_delay_s,
                tx_dual_bank=args.tx_dual_bank,
                fpga_tx_release_lead_us=args.fpga_tx_release_lead_us,
                no_display=args.no_display, pretty=args.pretty),
            storage=dict(raw_bytes_estimate=self.raw_bytes,
                total_bytes_estimate=self.estimated_bytes,
                available_bytes_before=self.available_bytes_before),
            recorded=dict(count=len(self.paths), observations=self.paths,
                          writer=self.recorder.statistics),
            acquisition=result, connection=connection,
            acceptance=dict(
                complete=(error is None
                          and ((args.continuous
                                and result.get('completion') in ('Stopped', 'TimeLimit'))
                               or (not args.continuous
                                   and result.get('frames') == args.frame_limit
                                   and result.get('received_events')
                                       == 64 * args.frame_limit
                                   and result.get('completion') == 'Repetitions'))
                          and len(self.paths) == self.expected_frames(result['received_events'])
                          and connection.get('restoration', {}).get('restored') is True)))

    def finalize(self, args, initial, summary, error=None):
        close_error = None
        try:
            self.recorder.close()
        except Exception as exc:
            close_error = exc
        manifest = self.manifest(args, initial, summary, error or close_error)
        if error is not None and close_error is not None:
            message = f'RF writer: {type(close_error).__name__}: {close_error}'
            manifest['error'] = summary['error'] = f"{manifest['error']}; {message}"
            print(message, file=sys.stderr)
        serialized = json.dumps(manifest, indent=2, allow_nan=False) + '\n'
        path = self.directory / 'metadata.json'
        with path.open('x') as output:
            output.write(serialized)
            output.flush()
            os.fsync(output.fileno())
        directory_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        if close_error is not None and error is None:
            raise close_error


def prefer_performance_cores():
    """Pin acquisition to a fastest available CPU core."""
    frequencies = {}
    for cpu in os.sched_getaffinity(0):
        try:
            path = Path(f'/sys/devices/system/cpu/cpu{cpu}/cpufreq/cpuinfo_max_freq')
            frequencies[cpu] = int(path.read_text())
        except (OSError, ValueError):
            return
    if len(set(frequencies.values())) < 2:
        return
    fastest = sorted(cpu for cpu, hz in frequencies.items()
                     if hz == max(frequencies.values()))
    if fastest:
        os.environ.setdefault('NVUS_ACQUIRE_CPU', str(fastest[0]))



class Images:
    """Reconstruct the one geometry declared by this PW4cm policy."""
    def __init__(self):
        self.processor = None
        self.angles = None
        self.processing_ms = deque(maxlen=65536)
        from nvus.scanner_display import PinnedReadback
        self._readback = PinnedReadback()

    def valid(self, db):
        import cupy as cp
        if db.shape != (528, 519):
            return False
        finite = cp.isfinite(db).all()
        return bool(self._readback.copy(finite))

    def process(self, observation, action):
        from nvus.scanner_processing import Processor, Reconstruction
        angles = tuple(action.angles_deg)
        if self.processor is None:
            self.angles = angles
            settings = Reconstruction(angles_deg=angles,
                depth_mm=action.config.depth_mm, c=action.config.sound_speed_m_s,
                minimum_iq_samples=max(0, action.config.capture_samples - 183),
                onset_sample=183, iq_profile='live_fir31', db_percentile=99.7)
            self.processor = Processor(settings)
        if angles != self.angles:
            raise RuntimeError('PW4cm observation geometry changed unexpectedly')
        started = time.monotonic_ns()
        image = self.processor.process(observation)
        self.processing_ms.append((time.monotonic_ns() - started) / 1e6)
        return image.db

    def close(self):
        if self.processor is not None:
            self.processor.close()

    @property
    def report(self):
        report = dict(presentation='single PW4cm image', angles_deg=self.angles,
                      processing_ms=list(self.processing_ms),
                      processing_timing='Host process() duration including initialization; '
                                        'last 65536 frames; not a GPU-only measurement')
        if self.processor is not None:
            report['processing_plan'] = json.loads(self.processor.plan_json)
        return report


class RunResources:
    """Resources and results owned by one C++ policy run."""
    def __init__(self):
        self.executor = None
        self.session = None
        self.restoration = {'restored': False, 'scope': 'not initialized'}

    @property
    def readback(self):
        return self.session.readback if self.session else {}


def make_hardware(args, initial, resources):
    if not args.commissioning:
        resources.restoration = {'restored': True, 'scope': 'simulation; no device access'}
        return cpp.FakeHardware()
    from nvus.scanner_hardware import _HsbSession
    prefer_performance_cores()
    resources.session = _HsbSession(
        args.hololink, initial.board, args.ibv_name, 0, 1024, True)
    config = resources.session.open(initial)
    config.rx_arm_delay_s = args.rx_arm_delay_s
    config.rf_pool_slots = PW4CM.rf_pool_slots
    config.rf_copy_batch = PW4CM.rf_copy_batch
    execution = cpp.HsbExecutionConfig()
    execution.fpga_auto_start = args.fpga_auto_sync_start
    execution.fpga_auto_guard_ticks = round(
        args.fpga_auto_sync_guard_us * initial.board.sync_clock_hz * 1e-6)
    execution.fpga_auto_interval_ticks = round(
        args.fpga_auto_sync_pri_us * initial.board.sync_clock_hz * 1e-6)
    execution.tx_dual_bank = args.tx_dual_bank
    execution.allow_sequence_wrap = args.continuous
    if args.tx_dual_bank:
        event = initial.events[0]
        capture_end_us = (initial.board.tx_delay_us + event.start_us +
                          event.samples / initial.board.sample_rate_hz * 1e6)
        release_us = capture_end_us - args.fpga_tx_release_lead_us
        capture_start_us = initial.board.tx_delay_us + event.start_us
        if release_us <= capture_start_us:
            raise ValueError('FPGA TX release lead leaves no in-capture update window')
        execution.fpga_tx_release_ticks = round(
            release_us * initial.board.sync_clock_hz * 1e-6)
    return cpp.make_hololink_hardware(config, execution)


def make_executor(args, hardware):
    limits = cpp.PolicyLimits()
    limits.plane_wave_config = plane_wave_config(args)
    limits.groups = args.frame_limit
    limits.max_duration_ms = math.ceil(args.max_seconds * 1000)
    limits.queue_capacity = PW4CM.queue_capacity
    limits.rollout_queue_capacity = PW4CM.rollout_queue_capacity
    limits.host_pacing = not args.fpga_auto_sync_start
    limits.frame_lookahead = True
    limits.continuous = args.continuous
    angles = [-7.75 + .5*index for index in range(32)]
    policy = cpp.Pw4cmPolicy(angles)
    return cpp.PolicyExecutor(hardware, policy, PW4CM.rollout_length, limits)


def stop_executor(executor):
    if executor is None:
        return True, []
    try:
        executor.stop()
        quiescent = executor.wait()
        status = executor.status()
        if not quiescent or status.cleanup_error:
            raise RuntimeError(f'C++ executor shutdown unverified: {status.cleanup_error}')
        return True, []
    except BaseException as error:
        return False, [error]


def restore_hardware(resources, quiescent):
    if resources.session is None:
        return []
    try:
        if not quiescent:
            raise RuntimeError('Analog restoration skipped: C++ shutdown is unverified')
        resources.restoration = resources.session.close()
        return []
    except BaseException as error:
        resources.restoration = dict(resources.session.restoration, restored=False, error=str(error))
        return [error]


def finish_run(resources, primary):
    quiescent, errors = stop_executor(resources.executor)
    errors.extend(restore_hardware(resources, quiescent))
    if not errors:
        return
    failure = RuntimeError('; '.join(
        f'{type(error).__name__}: {error}' for error in errors))
    if primary is not None:
        raise failure from primary
    raise failure


@contextmanager
def cpp_policy_run(args, initial, resources, display, performance=None):
    """Start one supervised C++ run, then stop and restore it in safety order."""
    try:
        if display.closed:
            raise RuntimeError('Viewer closed before hardware initialization')
        hardware = make_hardware(args, initial, resources)
        if performance is not None:
            performance.start()
        resources.executor = make_executor(args, hardware)
        if display.closed:
            raise RuntimeError('Viewer closed during initialization; acquisition cancelled')
        resources.executor.start()
        display.stop_on_exit(resources.executor.stop)
        yield resources
    finally:
        finish_run(resources, sys.exc_info()[1])


def validate_frame(frame, index, board):
    observation = observation_view(frame, board)
    if not observation.complete or len(observation.records) != 64:
        raise RuntimeError(f'Incomplete C++ frame: {observation.error}')
    if observation.boundary != index + 1:
        raise RuntimeError('Missing or reordered C++ frame')
    expected = tuple(-7.75 + .5*i for i in range(32))
    if tuple(frame.action.angles_deg) != expected:
        raise RuntimeError('RF action differs from the PW4cm policy')
    return observation


def render_frame(args, images, display, observation, action, cadence):
    if not (args.commissioning or args.process):
        return True
    import cupy as cp
    db = images.process(observation, action)
    if not images.valid(db):
        raise RuntimeError('Invalid reconstructed image')
    # valid() already waits for GPU completion through pinned scalar readback.
    if not display.enabled or display.report.get('ready'):
        cadence.record_reconstruction(time.monotonic_ns())
    return display.show(db)


def scanner_metadata(prepared, depth_mm, angles):
    event, board = prepared.events[0], prepared.board
    return dict(
        probe_name='L12-5 D', probe_type='Linear 128', mode='B-Mode · PW Compound',
        depth_mm=float(depth_mm),
        tx_frequency_mhz=float(event.actual_frequency_hz / 1e6),
        pulse_cycles=event.request.transmit.waveform.cycles,
        angles=angles, dynamic_range_db=50,
        receive_attenuation_db=board.receive_attenuation_code * .25,
        receive_source_ohms=board.receive_source_ohms,
        dtgc_start_db=board.receive_dtgc_start_db,
        dtgc_ramp_us=board.receive_dtgc_ramp_us,
        analog_lpf_mhz=board.analog_lpf_mhz)


def consume_frames(args, executor, images, display, cadence, board, recording=None):
    count = 0
    try:
        while True:
            with perf.cpu('queue.frames.pop_wait'):
                frame = executor.next(100)  # Periodically return for signals/UI.
            if display.closed:
                return count, True, False
            if frame is None:
                # The last frame can arrive between a timed-out next() and wait().
                if executor.wait(0) and not executor.status().queued_observations:
                    return count, False, False
                continue
            observation = validate_frame(frame, count, board)
            if recording is not None:
                recording.consume(count, observation)
            with perf.cpu('image.consume', observation.id):
                shown = render_frame(args, images, display, observation, frame.action, cadence)
            count += 1
            cadence.record(observation, time.monotonic_ns())
            display.set_trigger_rate(cadence.transmit_events_per_second)
            if not shown:
                return count, True, False
    except KeyboardInterrupt:
        return count, False, True


def validate_completion(args, status, count, window_closed, operator_stopped,
                        recording=None):
    failed = (status.state == cpp.State.Fault or status.cleanup_error or
              (status.error and status.reason != cpp.Completion.Stopped))
    if failed:
        raise RuntimeError(
            f'C++ acquisition failed: {status.error}; {status.cleanup_error}')
    if args.continuous:
        expected = {cpp.Completion.Stopped}
        if args.max_seconds:
            expected.add(cpp.Completion.TimeLimit)
        if (status.reason not in expected
                or (status.reason == cpp.Completion.Stopped
                    and not (window_closed or operator_stopped))):
            raise RuntimeError(f'Unexpected continuous-run completion: {status.reason}')
    else:
        incomplete = (count != args.frame_limit or
                      status.received_events != 64 * args.frame_limit or
                      status.reason != cpp.Completion.Repetitions)
        if not (window_closed or operator_stopped) and incomplete:
            raise RuntimeError(
                f'Incomplete run: {count}/{args.frame_limit}; {status.reason}')
    if recording is not None:
        recording.recorder.close()
        expected = recording.expected_frames(status.received_events)
        written = recording.recorder.statistics['written']
        if not written == len(recording.paths) == expected:
            raise RuntimeError(f'Incomplete RF recording: {written}/{expected} frames written')


def make_enhancement(args):
    if not args.mimicknet:
        return None
    engine = Path(os.environ.get(
        'MIMICKNET_ENGINE_PATH',
        Path.cwd() / '.runtime/mimicknet.engine'))
    import cupy as cp
    from nvus.mimicknet import MimickNet
    operation = MimickNet(engine)
    image = cp.linspace(-80., 0., 528 * 519, dtype=cp.float32).reshape(528, 519)
    operation.validate(image)
    return operation


def acquire(args, initial, recording=None, performance=None, summary=None):
    from nvus.scanner_display import Display
    cadence, images = Cadence(), Images()
    enhancement = make_enhancement(args)
    display = Display(scale=1., enabled=args.commissioning and not args.no_display,
                      enhancement=enhancement, enhancement_enabled=args.mimicknet,
                      pretty=args.pretty, pinned_readback=True)
    started = time.monotonic()
    resources = RunResources()
    try:
        with closing(display):
            display.start((528, 519), scanner_metadata(
                initial, plane_wave_config(args).depth_mm, 32))
            with cpp_policy_run(args, initial, resources, display, performance):
                executor = resources.executor
                count, window_closed, operator_stopped = consume_frames(
                    args, executor, images, display, cadence, initial.board, recording)
    finally:
        if summary is not None:
            summary['cleanup'] = dict(readback=resources.readback, restoration=resources.restoration)
            if resources.executor is not None:
                stopped = resources.executor.status()
                summary['cleanup']['executor'] = dict(completion=stopped.reason.name,
                    cleanup_error=stopped.cleanup_error, completed_groups=stopped.completed_groups,
                    received_events=stopped.received_events)
        if recording is not None:
            recording.connection = dict(readback=resources.readback,
                                        restoration=resources.restoration)
        images.close()
    status = executor.status()
    validate_completion(args, status, count, window_closed, operator_stopped,
                        recording)
    timings = cadence.report()
    if display.enhancement is not None and display.enabled:
        timings['consumer_enqueue_fps'] = timings['pipeline_fps']
        timings['pipeline_fps'] = display.report['submitted_fps']
        timings['submission_measurement'] = 'Worker after enhanced image readback and viewer submission; queued work drained before reporting.'
    return dict(simulated=not args.commissioning, frames=count,
        completed_logical_transmits=32 * status.completed_groups,
        completed_groups=status.completed_groups, received_events=status.received_events,
        completion=status.reason.name, window_closed=window_closed,
        operator_stopped=operator_stopped,
        elapsed_s=time.monotonic()-started, cadence=timings, display=display.report,
        connection=dict(readback=resources.readback, restoration=resources.restoration),
        observer=images.report,
        enhancement=enhancement.metadata if enhancement else None,
        control=f'C++ PolicyExecutor rollout_length={PW4CM.rollout_length}; '
                f'queue_capacity={PW4CM.queue_capacity}; dual_bank={args.tx_dual_bank}; '
                'no Python callbacks or transmit cache')


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--simulate', action='store_true')
    mode.add_argument('--commissioning', action='store_true')
    stopping = parser.add_mutually_exclusive_group(required=True)
    stopping.add_argument('--frame-limit', type=int)
    stopping.add_argument('--continuous', action='store_true',
                          help='Run until Ctrl+C or the display window is closed')
    parser.add_argument('--max-seconds', type=float,
                        help='Optional run limit; defaults to 120 for finite runs')
    parser.add_argument('--fpga-auto-sync-start', action='store_true',
                        help='Launch each event in FPGA after its TX update commits')
    parser.add_argument('--fpga-auto-sync-guard-us', type=float, default=0.,
                        help='FPGA guard after TX update completion (default: 0)')
    parser.add_argument('--fpga-auto-sync-pri-us', type=float, default=0.,
                        help='FPGA minimum event interval in auto-sync mode (default: 0 us)')
    parser.add_argument('--rx-arm-delay-s', type=float, default=0.,
                        help='Wait after receiver setup before the first TX update (default: 0 s)')
    parser.add_argument('--tx-dual-bank', action='store_true',
                        help='Keep one future TX update queued during capture')
    parser.add_argument('--fpga-tx-release-lead-us', type=float, default=35.,
                        help='Start the queued TX update this long before capture end (default: 35 us)')
    parser.add_argument('--rx-atten-code', type=int, choices=range(49),
                        help='TX fixed receive attenuation code (default: 23; nominal 0.25 dB/step)')
    parser.add_argument('--rx-source-ohms', type=int, choices=(100, 200, 400, 800),
                        help='TX receive attenuator source-impedance model (default: unchanged)')
    parser.add_argument('--tx-dtgc-enable', action='store_true',
                        help='Use a one-segment dynamic TX receive attenuation ramp')
    parser.add_argument('--tx-dtgc-start-db', type=float, default=12.,
                        help='Dynamic receive attenuation at ramp start (default: 12 dB)')
    parser.add_argument('--tx-dtgc-start-us', type=float, default=10.,
                        help='Dynamic ramp start after TR_BF_SYNC (default: 10 us)')
    parser.add_argument('--tx-dtgc-ramp-us', type=float, default=40.,
                        help='Requested duration of the attenuation ramp (default: 40 us)')
    parser.add_argument('--record-rf-dir', type=Path,
                        help='New directory for bounded completed-observation RF recording')
    parser.add_argument('--record-rf-frames', type=int,
                        help='Completed RF frames to save; 0 saves all in a bounded run')
    parser.add_argument('--record-rf-skip', type=int,
                        help='Number of completed warm-up frames to skip before saving')
    parser.add_argument('--no-display', action='store_true', help='Live GPU reconstruction without a window')
    parser.add_argument('--pretty', action='store_true',
                        help='Use the full-screen clinical viewer')
    parser.add_argument('--process', action='store_true', help='Also reconstruct simulated RF; never display it')
    parser.add_argument('--mimicknet', action='store_true',
                        help='Apply local TensorRT MimickNet after reconstruction for display')
    parser.add_argument('--hololink', default='192.168.0.2')
    parser.add_argument('--ibv-name')
    parser.add_argument('--report', type=Path)
    parser.add_argument('--perf', type=Path, help='New directory for CPU/GPU block timings')
    parser.add_argument('--perf-warmup', type=float, default=2.)
    args = parser.parse_args(argv)
    if not math.isfinite(args.perf_warmup) or not 0 <= args.perf_warmup <= 120:
        parser.error('perf-warmup must be finite and in [0, 120] seconds')
    if args.perf:
        if not (args.simulate or args.commissioning):
            parser.error('--perf requires --simulate or --commissioning')
        if args.perf.exists() or not args.perf.parent.is_dir():
            parser.error('--perf must name a new directory in an existing directory')
    if (not hasattr(cpp, 'PolicyExecutor')
            or not hasattr(cpp.PolicyLimits(), 'continuous')):
        parser.error('Rebuild the C++ extension and use NVUS_USE_INSTALLED=1 with that environment')
    if (args.commissioning
            and (not hasattr(cpp, 'HsbExecutionConfig')
                 or not hasattr(cpp.HsbExecutionConfig(), 'allow_sequence_wrap')
                 or not hasattr(cpp, 'HololinkTransportConfig')
                 or not hasattr(cpp.HololinkTransportConfig(), 'rx_arm_delay_s'))):
        parser.error('Rebuild the SDK-enabled C++ extension and use NVUS_USE_INSTALLED=1')
    if args.continuous:
        args.frame_limit = 0
        args.max_seconds = 0. if args.max_seconds is None else args.max_seconds
        if (not math.isfinite(args.max_seconds)
                or not 0 <= args.max_seconds <= 120):
            parser.error('Continuous max-seconds must be finite and in [0, 120]')
    else:
        args.max_seconds = 120. if args.max_seconds is None else args.max_seconds
        if (not 1 <= args.frame_limit <= 1024
                or not math.isfinite(args.max_seconds)
                or not 0 < args.max_seconds <= 120):
            parser.error('Require 1..1024 frames and 0 < max-seconds <= 120')
    if (not math.isfinite(args.fpga_auto_sync_guard_us)
            or not 0 <= args.fpga_auto_sync_guard_us <= 1_000_000):
        parser.error('FPGA auto-sync guard must be finite and in [0, 1000000] us')
    if (not math.isfinite(args.fpga_auto_sync_pri_us)
            or not 0 <= args.fpga_auto_sync_pri_us <= 1_000_000):
        parser.error('FPGA auto-sync PRI must be finite and in [0, 1000000] us')
    if (not math.isfinite(args.rx_arm_delay_s) or not 0 <= args.rx_arm_delay_s <= 30):
        parser.error('RX arm delay must be finite and in [0, 30] s')
    if (not math.isfinite(args.fpga_tx_release_lead_us)
            or not 0 <= args.fpga_tx_release_lead_us <= 1_000_000):
        parser.error('FPGA TX release lead must be finite and in [0, 1000000] us')
    if args.tx_dual_bank and not args.fpga_auto_sync_start:
        parser.error('--tx-dual-bank requires --fpga-auto-sync-start')
    if args.tx_dtgc_enable and args.rx_atten_code is not None:
        parser.error('--tx-dtgc-enable and --rx-atten-code are mutually exclusive')
    if args.process and not args.simulate:
        parser.error('--process requires --simulate')
    if args.mimicknet and not (args.commissioning or (args.simulate and args.process)):
        parser.error('--mimicknet requires --commissioning or --simulate --process')
    recording_values = (args.record_rf_dir, args.record_rf_frames, args.record_rf_skip)
    if any(value is not None for value in recording_values):
        if any(value is None for value in recording_values):
            parser.error('record-rf-dir, record-rf-frames, and record-rf-skip are required together')
        if args.record_rf_frames < 0 or args.record_rf_skip < 0:
            parser.error('record-rf-frames and record-rf-skip must be nonnegative')
        if args.record_rf_frames == 0 and args.continuous and not args.max_seconds:
            parser.error('Recording all frames requires --frames or --duration')
        if (not args.continuous
                and args.record_rf_skip + args.record_rf_frames > args.frame_limit):
            parser.error('recorded frames plus skipped frames exceed frame-limit')
        if args.record_rf_dir.exists():
            parser.error('record-rf-dir must not already exist')
        if not (args.simulate or args.commissioning):
            parser.error('RF recording requires --simulate or --commissioning')
    if args.report and (args.report.exists() or not args.report.parent.is_dir()):
        parser.error('report must be a new file in an existing directory')
    if args.commissioning and not cpp.sdk_available:
        parser.error('SDK-enabled C++ build required')
    return args


def print_result(result):
    def rate(value):
        return f'{value:.1f}' if value is not None else 'n/a'
    cadence = result['cadence']
    shown = result['display']
    if result.get('enhancement'):
        state = 'ON' if shown.get('mimicknet_enabled') else 'OFF'
        print(f"MimickNet engine ready | final state {state} | "
              f"viewer toggles {shown.get('mimicknet_toggles', 0)}")
    print(f"Complete: {result['frames']} consumed frames / "
          f"{result['completed_logical_transmits']} logical transmits / "
          f"{result['received_events']} physical acquisitions; {result['completion']}; clean shutdown")
    print(f"RF frame-start rate {rate(cadence['acquisition_fps'])} frames/s | "
          f"Reconstructed images {rate(cadence['reconstruction_fps'])} images/s")
    if shown['enabled']:
        print(f"Images submitted to viewer {rate(cadence['pipeline_fps'])} images/s | "
              f"Fresh images displayed {rate(shown.get('new_image_fps'))} images/s")
        print(f"Viewer redraw rate {rate(shown.get('redraw_hz'))} Hz | "
              f"screen {shown.get('screen_hz')} Hz")


def write_report(path, summary):
    if path is None:
        return
    with path.open('x') as output:
        json.dump(summary, output, indent=2, allow_nan=False)
        output.write('\n')


def plane_wave_config(args):
    config = cpp.PlaneWaveConfig()
    # Full 4-cm f/1 aperture, +/-7.75 degrees, calibrated onset and FIR31
    # support plus rounding allowance. Geometry/calibration changes require
    # recomputing this bound; it is not a generic depth-to-samples formula.
    config.capture_samples = PW4CM.capture_samples
    return config


def main(argv=None):
    args = parse_args(argv)
    environment = verify_installed_python()
    angles = [-7.75 + .5*index for index in range(32)]
    board = BoardConfig(
        receive_attenuation_code=(BoardConfig().receive_attenuation_code
                                  if args.rx_atten_code is None else args.rx_atten_code),
        receive_source_ohms=args.rx_source_ohms,
        receive_dtgc_start_db=(args.tx_dtgc_start_db if args.tx_dtgc_enable else None),
        receive_dtgc_start_us=args.tx_dtgc_start_us,
        receive_dtgc_ramp_us=args.tx_dtgc_ramp_us)
    initial = prepared_view(cpp.compile_plane_waves(angles, plane_wave_config(args)), board)
    summary = dict(policy=f'C++ PW4cm rollout_length={PW4CM.rollout_length}',
                   pipeline=vars(PW4CM),
                   queue_capacity=PW4CM.queue_capacity,
                   environment=environment, repository=repository_metadata(),
                   timing=inspect_timing(initial), live_validated=False)
    recording = None
    performance = None
    error = None
    try:
        if args.perf:
            excluded = {'perf', 'perf_warmup', 'report', 'record_rf_dir'}
            workload = {key: value for key, value in vars(args).items() if key not in excluded}
            if args.mimicknet:
                engine = Path(os.environ.get('MIMICKNET_ENGINE_PATH',
                                             REPOSITORY / '.runtime/mimicknet.engine'))
                workload['mimicknet_engine_sha256'] = file_sha256(engine)
            performance = perf.Recording(args.perf, dict(
                workload=dict(kind='pw4cm_live' if args.commissioning else 'pw4cm_simulation',
                              args=workload),
                provenance=dict(repository=repository_metadata(), installed=environment,
                                native_source_sha256=cpp.native_source_sha256)),
                warmup_seconds=args.perf_warmup, use_gpu=args.commissioning or args.process,
                defer=True)
        if args.record_rf_dir is not None:
            recording = RfRecording(args, initial, environment)
        if args.simulate or args.commissioning:
            with ownership() if args.commissioning else nullcontext():
                result = summary['result'] = acquire(args, initial, recording, performance, summary)
            summary['live_validated'] = args.commissioning
            print_result(result)
        else:
            print(json.dumps(summary, indent=2, allow_nan=False))
            print('Offline inspection only. --simulate exercises the C++ loop without hardware.')
    except BaseException as exc:
        error = exc
        summary['error'] = f'{type(exc).__name__}: {exc}'
        raise
    finally:
        try:
            if recording is not None:
                recording.finalize(args, initial, summary, error)
            write_report(args.report, summary)
        finally:
            if performance is not None:
                performance.close(summary.get('result'), error or sys.exc_info()[1])
    return summary


if __name__ == '__main__':
    main()
