# CLI reference

Complete the [setup guide](setup.md) before using hardware commands.
Run commands from the project folder on the host. `./nvus` uses the installed
package inside container `nvus`; no shell activation is needed.


```bash
./nvus version
./nvus doctor
./nvus doctor --format json
./nvus help --format json
```

Version, help and doctor do not open hardware. Doctor checks software, the
board-facing link MTU and whether the viewer's X display exists, not GPU or board
readiness. The viewer uses the host `DISPLAY` (`:1` when unset); `NVUS_DISPLAY`
overrides it. A missing display or board route is a warning; a configured board
link with MTU below 4200 is an error. Exit codes:
`0` success, `1` operation failure, `2` usage error; errors go to stderr.

### Live imaging

PW4cm combines echoes from 32 plane-wave angles (−7.75° to +7.75°) into each
4 cm B-mode image. Each angle uses a 5 MHz two-cycle pulse and two receive-mux
halves: 64 physical acquisitions per image. Reconstruction uses 1,480 m/s sound
speed, 50 MSPS sampling, and 3,236 samples per shot for full-depth filter support.
HSDK 5 schedules acquisition; a direct CUDA graph replays GPU reconstruction. Each policy call prepares
all 32 angles; the host still sends every physical TX update.
See the [pipeline](pipeline.md) for buffer ownership and examples.

Run from the project folder after `./setup`. Preview without hardware:

```bash
./nvus run pw4cm --dry-run
```

This will start the ultrasound hardware:

```bash
# Continuous, full-screen; terminal required. Ctrl+C or viewer exit stops.
./nvus run pw4cm

# No viewer; still transmits. Frames: 1–1024, with a 120s limit.
./nvus run pw4cm --frames 12 --headless

# Timed run (max 2m); final frame may be partial. Don't combine with --frames.
./nvus run pw4cm --duration 30s

# Select the RDMA NIC; replace DEVICE.
./nvus run pw4cm --ibv-name DEVICE

# Enable the prepared MimickNet model.
./nvus run pw4cm --mimicknet
```

Save four completed RF frames after four warm-up frames:

```bash
./nvus run pw4cm --frames 12 --output captures/pw4cm \
  --record-frames 4 --record-skip 4 --format json
```

The directory must be new. Recording stages assembled RF into sixteen bounded host
buffers; eight C++ workers write packed `rf.bin` files and per-event checksums,
offsets and timestamps. Frames share one `observations/prepared.json` manifest.
Page-aligned RF frames use direct disk I/O, bypassing the filesystem cache.
A full queue applies backpressure; it never silently drops recorded frames.
Completion waits for file/directory synchronization and reports writer failures.
The run metadata includes counts, writer timings, hardware readbacks and restoration.
Use `read_native_observation()` for checksum-verified replay of new or older captures.

Save every completed RF frame throughout a bounded run, with B-mode reconstruction
and display active (about 93 GB at 156 fps for 30 seconds):

```bash
./nvus run pw4cm --duration 30s --output captures/pw4cm-full --record-frames all
```

`all` requires `--frames` or `--duration`. At the time limit, acquisition stops
and completed frames drain through the bounded queues. A consumer stall of five
seconds during this drain fails the run. The writer count must match the number
of complete 64-shot frames received, less any `--record-skip`.

Use `--report FILE` for a JSON run summary or `--perf DIR` for
[pipeline timings, comparisons and frame-rate definitions](performance.md).

## Hardware debugging

For FPGA programming, follow the [hardware setup guide](setup.md#5-program-the-fpga).

Use receive-only patterns to check the data path and register access to inspect
or adjust the FPGA, receive AFEs (`rx1`, `rx2`) and transmitters (`tx1`, `tx2`).

After power-up the AFEs and transmitters hold no configuration. The first
`capture` or `hw` command on an idle board resets the AFEs and programs the same
initialization registers as imaging, then reports that it did so. It loads no
waveform and enables no sync. Initialized devices are left untouched, so
register writes persist between commands. FPGA reads never initialize.

### Working with the Hardware

On an idle board with exclusive access:

```bash
# RX-only, no TX. Save 1–4 frames, metadata and PNG to a new directory.
# Restores configuration, not in-flight data or aligner state.
./nvus capture test-pattern dc --count 4 --output captures/dc-test

# Validate all frames; plot the first. Open the printed PNG path.
./nvus capture test-pattern ramp --count 4 --output captures/ramp-test

# JSON results; default output: captures/PATTERN-TIMESTAMP/.
./nvus capture test-pattern dc --format json

# Select NIC and timeout (defaults: first RDMA device, 10s).
./nvus capture test-pattern ramp --ibv-name DEVICE --timeout 5
```

Receiver cleanup errors fail the capture even if every frame arrived. If cleanup
is unproven, the process retains the receive buffers and CUDA context until exit.

### Idle register access

Stop imaging and take exclusive ownership of the rig before register access;
even SPI reads temporarily enable readout.

```bash
# Help only; no hardware access.
./nvus hw
```

Writes require `--expect`, verify readback, and log to `.runtime/hw-writes.jsonl`.
Successful writes persist until explicitly restored. A failed write may have
changed hardware: inspect the result and restore before imaging.
