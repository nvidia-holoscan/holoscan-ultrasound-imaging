# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Finite AFE pattern capture with RX bring-up; TX is touched only by power-up initialization."""
from contextlib import contextmanager, ExitStack
import ipaddress
import json
from pathlib import Path
import time
from threading import Thread

from . import fpga, raw, rf
from .afe import (Afe, AFE_TARGETS, AFE_LEGACY_INIT_WRITES,
                  AFE_READBACK_MASKS, TEST_PAT_BASE, TEST_PAT_PAIRS)
from .bus import BOARD_CTRL_REG
from .hardware import access, ensure_initialized, ownership, require_idle, restore_word

# HSB retains its 12-bit page index across runs, even when the ring shrinks.
# Cover every page so a pattern capture can follow imaging without a board reset.
RECEIVE_PAGES = 4096


@contextmanager
def pattern(bus, mode):
    require_idle(bus, allow_rx_sync=True)
    frontend = fpga.Fpga(bus)
    with ExitStack() as restore:
        registers = [fpga.SYNC_CTRL + offset for offset in
                     (fpga.SYNC_CFG, fpga.SYNC_RX_SYNC_DELAY, fpga.SYNC_RX_SYNC_PULSE,
                      fpga.SYNC_EVENT_MASK, fpga.SYNC_SEQUENCE_COUNT, fpga.SYNC_SEQUENCE_INTERVAL)]
        registers += [fpga.CAPTURE_CTRL + offset for offset in
                      (fpga.CAPTURE_CFG, fpga.CAPTURE_DELAY_RECORDS, fpga.CAPTURE_LENGTH_RECORDS)]
        registers += [BOARD_CTRL_REG, fpga.TOP]
        registers += [base + offset for _, base, _ in fpga.GROUPS for offset in (0, 4, 8, 12)]
        for register in registers:
            restore.callback(restore_word, bus, register, bus.read32(register))
        for target in AFE_TARGETS:
            read, write = restore.enter_context(access(bus, target))
            afe_registers = [reg for reg, _ in AFE_LEGACY_INIT_WRITES]
            afe_registers += list(range(TEST_PAT_BASE, TEST_PAT_BASE + 2 * TEST_PAT_PAIRS))
            for register in afe_registers:
                restore.callback(restore_afe, target, read, write, register, read(register))
        # Stop capture and gate sync before restoring any saved configuration.
        restore.callback(bus.write32, fpga.SYNC_CTRL + fpga.SYNC_CFG, 0)
        restore.callback(bus.write32, fpga.CAPTURE_CTRL, fpga.CAPTURE_CMD_ABORT)
        bus.write32(fpga.SYNC_CTRL + fpga.SYNC_CFG, 0)
        bus.write32(fpga.CAPTURE_CTRL, fpga.CAPTURE_CMD_ABORT)
        # The caller initialized the devices; do not reset the board or touch TX here.
        bus.set_control(rx_spi_lvds_en=0, pdn_standby=0)
        frontend.clear_groups()
        frontend.program_sync_alignment()
        # Legacy RX-only bootstrap precedes sample-phase alignment; no TX events.
        # Imaging retains its separate phase-aligned launch configuration.
        cfg = (fpga.SYNC_CFG_RX_SYNC_INT_ENABLE | fpga.SYNC_CFG_RX_SYNC_EXT_ENABLE
               | fpga.SYNC_CFG_RX_SYNC_ENABLE)
        restore_word(bus, fpga.SYNC_CTRL + fpga.SYNC_CFG, cfg)
        restore_word(bus, fpga.SYNC_CTRL + fpga.SYNC_EVENT_MASK, fpga.SYNC_EVENT_RX_SYNC)
        afe = Afe(bus)
        for target in AFE_TARGETS:
            afe.init(target, mode="legacy")
        afe.set_pattern("dc", *rf.PATTERNS["dc"])
        frontend.configure_groups(*rf.PATTERNS["dc"])
        time.sleep(0.02)
        frontend.start_aligners(0.5)
        if not frontend.frontend_ready():
            raise RuntimeError("Receive frontend failed PLL/DPA readiness after initialization")
        if mode == "ramp":
            afe.set_pattern(mode, *rf.PATTERNS[mode])
        time.sleep(0.05)
        yield frontend


def restore_afe(target, read, write, register, value):
    write(register, value)
    actual, mask = read(register), AFE_READBACK_MASKS.get(register, 0xFFFF)
    if (actual ^ value) & mask:
        raise RuntimeError(
            f"{target} restoration failed at {register:#x}: expected {value:#06x}, "
            f"read {actual:#06x}, mask {mask:#06x}; inspect board before imaging")


# A failed monitor may leave memory registered with the NIC until process exit.
_QUARANTINED_RECEIVERS = []


def receive(args, channel, frontend, context, manifest):
    import socket
    import cupy as cp
    import cuda.bindings.driver as cuda
    import hololink

    frame_bytes = manifest["frame_bytes"]
    metadata_offset = (frame_bytes + 127) // 128 * 128
    page_size = metadata_offset + 128
    allocation = (page_size * manifest["pages"] + 4095) // 4096 * 4096
    memory = hololink.ReceiverMemoryDescriptor(int(context), allocation)
    receiver = hololink.RoceReceiver(
        args.ibv_name, 1, memory, allocation, frame_bytes, page_size,
        manifest["pages"], metadata_offset, args.ip, manifest["queue_size"])
    monitor_errors = []

    def monitor():
        try:
            (status,) = cuda.cuCtxSetCurrent(context)
            if status != cuda.CUresult.CUDA_SUCCESS:
                raise RuntimeError(f"Cannot set receiver CUDA context: {status}")
            receiver.blocking_monitor()
        except BaseException as error:
            monitor_errors.append(error)

    def quarantine():
        _QUARANTINED_RECEIVERS.append((receiver, memory, context))

    def stop_receiver():
        try:
            try:
                receiver.close()
            finally:
                worker.join()
            # The last frame can precede a failure in the monitor's teardown.
            if monitor_errors:
                raise RuntimeError("RoCE monitor failed") from monitor_errors[0]
            if receiver.receive_path_failed():
                raise RuntimeError("RoCE receive or teardown failed")
        except BaseException as error:
            quarantine()
            raise RuntimeError("Receiver cleanup unproven; restart the process") from error

    with ExitStack() as cleanup:
        data_socket = cleanup.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
        channel.configure_socket(data_socket.fileno())
        try:
            if not receiver.start():
                raise RuntimeError("RoCE receiver start failed")
            worker = Thread(target=monitor, name="nvus-pattern-receiver")
            worker.start()
        except BaseException:
            quarantine()
            raise
        cleanup.callback(stop_receiver)
        cleanup.callback(channel.unconfigure)
        cleanup.callback(frontend._bus.write32, fpga.SYNC_CTRL + fpga.SYNC_CFG, 0)
        cleanup.callback(frontend._bus.write32, fpga.CAPTURE_CTRL, fpga.CAPTURE_CMD_ABORT)
        channel.authenticate(receiver.get_qp_number(), receiver.get_rkey())
        channel.configure_roce(receiver.external_frame_memory(), frame_bytes, page_size,
                               manifest["pages"], 4791)
        deadline = time.monotonic() + args.timeout
        frontend.program_capture(args.records * args.count, 0, 0.02)
        frontend.clear_assembler()
        frontend.start_capture()
        frontend.pulse_sync_start()
        time.sleep(0.5)
        if not frontend.aligners_locked():
            raise RuntimeError("Receive lanes failed alignment after RX sync")
        while len(manifest["frames"]) < args.count:
            if monitor_errors:
                raise RuntimeError("RoCE monitor failed") from monitor_errors[0]
            if receiver.receive_path_failed():
                raise RuntimeError("RoCE receive path failed")
            if time.monotonic() >= deadline:
                raise TimeoutError("Receive pattern capture timed out")
            ok, metadata = receiver.get_next_frame(5)
            if not ok:
                continue
            # Copy the borrowed DMA page before get_next_frame can recycle its descriptor.
            pointer = cp.cuda.MemoryPointer(
                cp.cuda.UnownedMemory(metadata.pop("frame_memory"), frame_bytes, memory), 0)
            data = cp.ndarray((frame_bytes,), dtype=cp.uint8, memptr=pointer).get().tobytes()
            index = len(manifest["frames"])
            name = f"frame_{index:06d}.bin"
            with (Path(args.output) / name).open("xb") as stream:
                stream.write(data)
            manifest["frames"].append(dict(file=name, **metadata))
            if (len(data) != frame_bytes or metadata["bytes_written"] != frame_bytes
                    or rf.check_pattern(data, args.pattern)["pattern_errors"]):
                raise RuntimeError(f"Pattern or size mismatch: {name}")
            if metadata["dropped"]:
                raise RuntimeError(f"Receiver reported dropped frames: {metadata['dropped']}")
            if metadata["metadata_psn"] & 0xfffff != metadata["completion_psn"]:
                raise RuntimeError(f"Receiver reported overwritten frame: {name}")


def execute(args):
    import math
    args.ip = str(ipaddress.IPv4Address(args.ip))
    if not 1 <= args.count <= 4 or not 4 <= args.records <= 65536 or args.records % 4:
        raise ValueError("count must be 1..4 (receive queue limit); records must be 4..65536 and divisible by 4")
    if not math.isfinite(args.timeout) or not 1 <= args.timeout <= 60:
        raise ValueError("timeout must be 1..60 seconds")
    import hololink
    from . import host
    from .bus import Bus
    from .evm import enumeration_strategy
    args.output = args.output or f"captures/{args.pattern}-{time.time_ns()}"
    directory = Path(args.output)
    manifest = dict(schema=rf.SCHEMA, pattern=args.pattern, record_bytes=raw.RECORD_BYTES,
                    frame_bytes=args.records * raw.RECORD_BYTES, requested_count=args.count,
                    ip=args.ip, pages=RECEIVE_PAGES, queue_size=4, frames=[], errors=[], complete=False)
    with ownership():
        if _QUARANTINED_RECEIVERS:
            raise RuntimeError("Prior receiver cleanup failed; restart the process")
        directory.mkdir(parents=True, exist_ok=False)
        try:
            with ExitStack() as resources:
                enumeration_strategy()
                metadata = hololink.Enumerator.find_channel(channel_ip=args.ip)
                hololink.DataChannel.use_sensor(metadata, 0)
                channel = hololink.DataChannel(metadata)
                control = channel.hololink()
                resources.callback(control.stop)
                control.start()
                context, device = host.retain_cuda_context()
                # Keep the original retain on failure; a second retain may itself fail.
                def release_context():
                    if not _QUARANTINED_RECEIVERS:
                        host.release_cuda_context(device)
                resources.callback(release_context)
                args.ibv_name = args.ibv_name or host.default_ibv_name()
                manifest["ibv_name"] = args.ibv_name
                bus = Bus(control)
                require_idle(bus, allow_rx_sync=True)
                # Before pattern() snapshots, so restoration returns to the initialized state.
                manifest["initialized_devices"] = ensure_initialized(control)
                frontend = resources.enter_context(pattern(bus, args.pattern))
                receive(args, channel, frontend, context, manifest)
            manifest["complete"] = len(manifest["frames"]) == args.count
            if not manifest["complete"]:
                raise RuntimeError("Incomplete capture: receive timeout or pipeline failure")
        except (Exception, KeyboardInterrupt) as error:
            while error is not None:
                manifest["errors"].append(str(error) or type(error).__name__)
                error = error.__cause__ or error.__context__
        finally:
            try:
                (directory / "metadata.json").write_text(json.dumps(manifest, indent=2) + "\n")
            except OSError as error:
                manifest["errors"].append(f"Metadata save failed: {error}")
    return dict(rf.finish_capture(directory, manifest),
                initialized_devices=manifest.get("initialized_devices", False))
