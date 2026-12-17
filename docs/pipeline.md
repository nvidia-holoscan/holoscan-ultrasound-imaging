# PW4cm pipeline

For each shot, the host sends a TX-update packet through the fast RoCE path.
Once the FPGA has applied the update, it generates the transmit and capture
timing. No separate host trigger command is needed.

The board transmits ultrasound, captures the returning echoes and sends the
channel samples (RF) back over Ethernet. The host supplies packets for 32
plane-wave angles, with two shots per angle to capture both receive halves.
Reconstruct aligns and sums the echoes from those 64 captures on the GPU to
form an image at 4 cm depth. Post-process converts echo strength to B-mode
intensity. Display maps that intensity to grayscale and sends pixels to a
separate viewer.

The stage names below are used throughout this guide. Python → GPU means
Python launches GPU work, not CPU signal processing.
Use [performance recording](performance.md) to measure these stages.

HSDK 5 schedules acquisition; a direct CUDA graph replays reconstruction. Each shot uses
3,236 samples at 50 MSPS and a 100 µs interval. On the commissioned DGX Spark,
the v0.2.0 release reached approximately 156 fps completion cadence without MimickNet or RF
recording; this excludes initialization and cleanup. Display refreshes separately.
See [the reconstruction equations](reconstruction.md).

```mermaid
flowchart TB
    plan["Plan: choose logical transmits<br/>CPU · C++"]
    compile["Compile: prepare physical shots<br/>CPU · C++"]
    acquire["Acquire: TX update → FPGA timing → collect RF<br/>CPU · C++ ↔ FPGA · SystemVerilog<br/>TX / AFE chips; CUDA buffer copies"]
    group["Group: assemble one image observation<br/>CPU · C++"]
    reconstruct["Reconstruct: RF → IQ → complex image<br/>CPU · Python → GPU · CUDA graph"]
    postprocess["Post-process: complex image → B-mode<br/>CPU · Python → GPU · CuPy / TensorRT"]
    display["Display: grayscale → host pixels → viewer<br/>GPU · CuPy → CPU · Python / SDL"]

    plan --> compile --> acquire
    acquire -. completed batch .-> plan
    acquire --> group
    group -->|bounded queue; GPU RF lease| reconstruct
    reconstruct --> postprocess --> display
```

## Translate the names into code

| Name | Meaning in PW4cm | C++ type |
| --- | --- | --- |
| Logical transmit | One requested plane-wave angle. | [`TransmitEvent`](../cpp/include/nvus/policy.hpp) |
| Physical shot | One transmit and capture of one receive half; two shots per logical transmit. | [`Event`](../cpp/include/nvus/runtime.hpp) |
| Batch | One PW4cm policy decision: 32 logical transmits, compiled into 64 shots. | `PolicyExecutor::Batch` → [`PlaneWaveAction`](../cpp/include/nvus/sequence.hpp) |
| Image observation | RF and metadata for all 32 angles / 64 shots, not yet pixels. | [`ObservationGroup`](../cpp/include/nvus/policy.hpp) |

An `Observation` holds RF buffers and records: `Run` produces a batch observation;
`ObservationGroup.observation` contains the assembled image observation. Each logical transmit uses two physical shots.

## Follow the implementation

This is the current [`./nvus run pw4cm` path](../python/nvus/run.py):
`HsbExecutionConfig.fpga_auto_start=true` and `tx_dual_bank=true`.
Every physical shot is driven by a host-supplied TX-update packet.

[`cpp_policy_run()`](../examples/scanner_cpp_live.py) sets up the HSDK-backed C++ executor;
[`_HsbSession`](../python/nvus/scanner_hardware.py) handles Python-side hardware
initialization/restoration. After setup, C++ owns the per-shot loop.

| Stage | Implementation |
| --- | --- |
| Plan | [`Pw4cmPolicy::next()`](../cpp/src/policy.cpp) returns the next logical transmits from a fixed angle list. It uses the stream cursor, not RF or image feedback. |
| Compile | [`PolicyExecutor::compile_next()`](../cpp/src/policy_executor.cpp) calls [`compile_plane_waves()`](../cpp/src/sequence.cpp): angles become delays, TX-update packets and a `PreparedSequence` of physical shots. Within a batch, all first-half shots precede all second-half shots. |
| Acquire | [`Run::execute()`](../cpp/src/runtime.cpp) calls [`HsbBackend::acquire()`](../cpp/src/hsb_backend.cpp) once per physical shot. It submits TX-update packets and collects RF; one future update can already be queued. The FPGA controls shot timing. See the per-shot steps below. |
| Group | [`PolicyExecutor::observe()` / `accept()` / `publish()`](../cpp/src/policy_executor.cpp) pair receive halves and collect all angles into an `ObservationGroup`; Python [`observation_view()`](../python/nvus/native_observation.py) exposes its RF and geometry to reconstruction. |
| Reconstruct | [`Processor`](../python/nvus/scanner_processing.py) submits decode and beamforming kernels to the [CUDA graph](../python/nvus/scanner_processing.py). GPU [`decode_fir31_frame_kernel`](../python/nvus/kernels/decode.cu) unpacks RF, removes DC, demodulates and applies a 31-tap FIR filter to produce complex IQ samples. [`das_kernel` / `reduce_kernel`](../python/nvus/kernels/das.cu) delay-and-sum the channels and coherently combine angles into a complex image. |
| Post-process | [`Processor._finish_image()`](../python/nvus/scanner_processing.py) takes the complex magnitude (envelope) and applies [`log compression`](../python/nvus/recon.py) to form B-mode in dB. Optional [`MimickNet`](../python/nvus/mimicknet.py) enhancement runs on the GPU through TensorRT. |
| Display | [`Display.show()`](../python/nvus/scanner_display.py) maps dB to grayscale on the GPU, copies pixels to a shared host buffer and feeds the separate Python/SDL viewer. |

### Inside Acquire: one physical shot

1. **Submit.** [`HololinkTransport::send_update()`](../cpp/src/hololink_transport.cpp)
   sends the shot's TX-update packet over RoCE TX. `flush_update()` waits for
   NIC completion, not an FPGA acknowledgement.
2. **Apply.** FPGA [`tx_hs_spi_top`](../fpga/rtl/tx_hs_spi/tx_hs_spi_top.sv) validates
   the packet and applies its settings through SPI. `tx_update_ready` signals
   that the update has been applied.
3. **Transmit and capture.** [`sync_ctrl`](../fpga/rtl/sync/sync_ctrl.sv) uses the
   completed update to start phase-aligned TX/capture timing once its interval
   and idle-capture conditions permit. The AFE samples echoes;
   [`lvds_top`](../fpga/rtl/lvds/lvds_top.sv) and
   [`capture_ctrl`](../fpga/rtl/capture/capture_ctrl.sv) collect RF for the HSB RoCE RX path.
4. **Collect.** `HololinkTransport::receive()` snapshots the borrowed receive-ring
   page into [`CudaBufferPool`](../cpp/src/cuda_buffer.cpp). Copy fences are batched
   and drained before ring reuse. `HsbBackend::acquire()` checks size and ordering
   before returning owned RF; consumers wait for the producer fence.

## Scheduling and ownership

- The fixed PW4cm policy can prepare the next frame before the current one finishes.
  Group publishes only complete image observations through a bounded queue.
- Acquire and Group use C++ worker threads. Python `consume_frames()` runs
  Reconstruct and Post-process outside that per-shot loop; Display refreshes
  independently and can skip intermediate images.
- Dual banking lets Acquire queue one future TX update while collecting the
  current shot. The FPGA controls when that update can be applied and started.
- `hololink` is the installed transport dependency. Acquire owns the RF snapshot;
  [`Observation.gpu_rf()`](../python/nvus/scanner.py) lends Python CuPy views, waits
  for the producer and records consumer fences before the memory can be reused.
  RF snapshots and host display copies mean this is not end-to-end zero-copy.

Resource bounds are defined in [pipeline.py](../python/nvus/pipeline.py): 512 RF
slots, a fence every 32 copies, two raw rollouts and one assembled frame queued.
Reconstruction replays `Decode → Beamform → Reduce` on one CUDA stream. The CUDA graph owns intermediate buffers; Python retains RF, calibration
and returned images through CUDA completion. At most two GPU frames are retained;
`close()` drains outstanding work before releasing them.

Live imaging and offline checks use the same
[Processor](../python/nvus/scanner_processing.py): validation, calibration,
[kernel preparation](../python/nvus/live_recon.py), CUDA graph replay and
B-mode conversion.
