# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Fused FIR31 and delay-and-sum launches; equations in docs/reconstruction.md."""
import math
import os
import cupy as cp
import numpy as np
from . import perf, recon

# The benchmark retains an unfused reference for each production equation.
# Live imaging compiles only kernels/decode.cu and kernels/das.cu.


def _derive_kernel(src_text, replacements, parent):
    for old, new in replacements:
        if src_text.count(old) != 1:
            raise RuntimeError(f"{parent} drifted; kernel anchor lost: {old!r}")
        src_text = src_text.replace(old, new)
    return src_text


# das_pw_offset: recon's single-angle DAS plus a per-element delay offset
# (tau_e, seconds) - the odd-column half-sample correction applied to BOTH
# the sample index and the carrier phase - and element-major channel-data
# addressing.
DAS_OFFSET_KERNEL = _derive_kernel(recon.DAS_KERNEL, (
    ("das_pw0", "das_pw_offset"),
    ("const float sin_t, const float cos_t,",
     "const float* __restrict__ el_ds,\n    const float sin_t, const float cos_t,"),
    ("const float s = (tau + t_offset) * fs;",
     "const float tau_e = tau + el_ds[e];\n"
     "        const float s = (tau_e + t_offset) * fs;"),
    ("const float ph = two_pi_fd * (tau + t_peak);",
     "const float ph = two_pi_fd * (tau_e + t_peak);"),
    # element-major channel-data layout (n_el, n_ax): the a/b lerp pair becomes two
    # ADJACENT float2s, matching the live compound kernel's gather addressing
    ("// (n_ax, n_el) baseband samples", "// (n_el, n_ax) baseband samples"),
    ("iq[(size_t)i0 * n_el + e]", "iq[(size_t)e * n_ax + i0]"),
    ("iq[(size_t)(i0 + 1) * n_el + e]", "iq[(size_t)e * n_ax + i0 + 1]"),
), "recon.DAS_KERNEL")

# Centered filter: q[n] = sum_k h[k] u[n + 15 - k].
FIR31_KERNEL = r"""
extern "C" __global__ void fir31_complex(
    const float2* __restrict__ x,   // (n, nch) samples, one shot
    const float* __restrict__ taps, // 31 filter taps, centered (zero group delay)
    float2* __restrict__ y,         // (out_nch, n) element-major destination; this
    const int n, const int nch,     // shot's channels land at whole CHANNEL ROWS
    const int col_off)              // col_off..col_off+nch (row offset, not column)
{
    // sample index i is the fast x-dimension so stores stay fully coalesced
    // along n_ax in the element-major channel data; the input reads are
    // 512B-strided per warp, but threads i and i+1 share 30 of 31 tap
    // addresses, so L1 serves them.
    const int i = blockIdx.x * blockDim.x + threadIdx.x;
    const int c = blockIdx.y * blockDim.y + threadIdx.y;
    if (c >= nch || i >= n) return;
    float re = 0.f, im = 0.f;
    for (int k = 0; k < 31; ++k) {
        const int m = i + 15 - k;
        if (m < 0 || m >= n) continue;
        const float t = taps[k];
        const float2 v = x[(size_t)m * nch + c];
        re += t * v.x;
        im += t * v.y;
    }
    y[(size_t)(col_off + c) * n + i] = make_float2(re, im);
}
"""

# The lane gather inverts unpack's transpose; spike/DC/padding order matters.
DECODE_BB_KERNEL = r"""
extern "C" __global__ void decode_baseband(
    const unsigned char* __restrict__ raw,  // packed frame bytes (2 samples / 3 bytes)
    const float* __restrict__ dc,           // (64) cached per-channel DC
    const float2* __restrict__ demod,       // (n_keep) carrier phasor, contiguous
    float2* __restrict__ iq,                // (n_keep, 64) baseband out
    const int n_keep, const int onset, const int rows_avail)
{
    const int c = threadIdx.x;              // channel: float2 stores coalesce
    const int t = blockIdx.y * blockDim.y + threadIdx.y;
    if (t >= n_keep) return;
    const int g = onset + t;                // source row in the decoded record
    if (g >= rows_avail) {                  // caller pads AFTER the DC subtract,
        iq[(size_t)t * 64 + c] = make_float2(0.f, 0.f);  // so pads are exactly 0
        return;
    }
    float v;
    if (g < 8) {                            // start-of-record capture spike:
        v = 0.f - dc[c];                    // unpack zeroes it BEFORE DC subtract
    } else {
        // out[g,c] with g=2r+i1, c=32*i3+2*i4+i2 reads lane word
        // w = 128r + 64*i1 + 32*i2 + 16*i3 + i4  (inverse of unpack's transpose)
        const int w = (g >> 1) * 128 + (g & 1) * 64 + (c & 1) * 32
                      + (c >> 5) * 16 + ((c & 31) >> 1);
        const int base = 3 * (w >> 1);      // even/odd sample of a 3-byte group
        const int v12 = ((w & 1) == 0)
            ? (raw[base] | ((raw[base + 1] & 0xF) << 8))
            : ((raw[base + 1] >> 4) | (raw[base + 2] << 4));
        v = (float)(v12 >= 2048 ? v12 - 4096 : v12) - dc[c];
    }
    const float2 d = demod[t];              // same f32 op order as (rf-dc)*demod
    iq[(size_t)t * 64 + c] = make_float2(v * d.x, v * d.y);
}
"""

# Tuned kernel compilation and launch parameters; keep geometry and float order fixed.
KERNELS_DIR = os.path.join(os.path.dirname(__file__), "kernels")
DECODE_FLAGS = ("--use_fast_math",)
DAS_FLAGS = ("--use_fast_math", "--maxrregcount=48")
MAX_ANGLES = 64  # das constant-memory angle-table capacity (MAX_ANG in das.cu)
ANGLE_CHUNK = 8  # das angles per grid.z slice (CHUNK in das.cu)
DECODE_TILE, DECODE_BLOCK = 64, 512  # decode.cu defaults (TILE, NTHREADS)


def load_decode_source():
    """Production packed-RF → centered FIR31 IQ kernel."""
    with open(os.path.join(KERNELS_DIR, "decode.cu")) as source:
        return source.read()


def load_das_source(nx, nz, n_el):
    """Specialize the delay-and-sum kernel to the image and aperture."""
    with open(os.path.join(KERNELS_DIR, "das.cu")) as source:
        code = source.read()
    return _derive_kernel(code, (
        ("#define NX 519", f"#define NX {int(nx)}"),
        ("#define NZ 1271", f"#define NZ {int(nz)}"),
        ("#define N_EL 128", f"#define N_EL {int(n_el)}"),
    ), "kernels/das.cu")


class Beamformer:
    """Prepare decode → delay-and-sum → angle reduction for a fixed geometry.

    Coefficients, page-pointer table, and partial images keep fixed addresses
    for CUDA graph replay. The decoder skips its zero tail, so the graph owner
    must zero-initialize IQ storage. FIR31 is centered; odd-phase channels get
    a half-sample correction in both delay interpolation and carrier phase.
    """

    def __init__(self, plan):
        from scipy.signal import firwin
        self._plan = plan
        self._ptrs_host = None  # collected page-pointer table (rebuilt per frame)
        self._ptrs_dev = None
        self._rows_avail = None  # frame size is session-fixed; derived once
        self._taps = cp.asarray(
            firwin(31, recon.RX_LPF_CUTOFF_HZ, fs=recon.FS).astype(np.float32))
        n, nch = plan.n_keep, int(plan.el_x.size)
        ds = cp.zeros(nch, cp.float32)
        odd = plan.odd_cols
        ds[odd] = 0.5 / recon.FS  # kernel offset is in seconds (no in-loop divide)
        if nch > 64:
            ds[odd + 64] = 0.5 / recon.FS
        self._el_ds = ds
        self._dc = None  # per-channel DC, measured once per session (like onset)
        self._n = np.int32(n)
        # demod flattened to a contiguous (n,) float2 view: plan.demod is
        # (n_keep, 1) and a strided float2 load would read garbage
        self._demod1d = cp.ascontiguousarray(plan.demod[:n, 0])
        self._init_kernels()

    def _init_kernels(self):
        """Compile kernels and upload fixed geometry before graph capture."""
        plan = self._plan
        decode_mod = cp.RawModule(code=load_decode_source(),
                                  options=DECODE_FLAGS)
        self._decode_kernel = decode_mod.get_function("decode_fir31_frame_kernel")
        das48, das16 = "das_kernel<48, 2>", "das_kernel<16, 8>"
        self._das_mod = cp.RawModule(
            code=load_das_source(plan.nx, plan.nz, int(plan.el_x.size)),
            options=DAS_FLAGS,
            name_expressions=(das48, das16, "reduce_kernel"))
        # Deep workloads (live default n_keep=6675) use 48x2; shorter windows use 16x8.
        name, self._das_block = ((das16, (16, 8)) if plan.n_keep <= 3466
                                 else (das48, (48, 2)))
        self._das_kernel = self._das_mod.get_function(name)
        self._reduce_kernel = self._das_mod.get_function("reduce_kernel")
        sample_offset, phase_offset = recon.timing_offsets(plan, centered_fir=True)
        fs, fd = np.float32(recon.FS), np.float32(plan.fd)
        self._set_das_const("c_el_x", plan.el_x)
        # Sample and phase offsets are stored in samples and carrier cycles.
        self._set_das_const("c_seoff", (self._el_ds + sample_offset) * fs)
        self._set_das_const("c_uboff", fd * (self._el_ds + phase_offset))
        self._das_scalar_tail = (
            fs, fd, np.float32(1.0 / plan.c),
            sample_offset, phase_offset,
            np.float32(1.0 / (2 * plan.f_number)))
        self._angles_key = None  # sequence whose tables sit in constant memory
        self._partials = None
        self._image = cp.empty((plan.nz, plan.nx), cp.complex64)

    def _set_das_const(self, name, values):
        src = cp.asarray(values)
        dst = cp.ndarray(src.shape, src.dtype,
                         memptr=self._das_mod.get_global(name))
        dst[...] = src

    def _prep_raw(self, raw):
        """Device u8 view of the frame + rows available after unpack's two
        floors (whole 3-byte groups, then whole 128-word record pages, 64
        channels per row). First call also measures the session's per-channel
        DC via the slow unpack path - one measurement replaces a per-shot
        GPU sort."""
        if self._dc is None:
            rf = recon.unpack(raw, subtract_dc=False)
            self._dc = cp.ascontiguousarray(cp.median(rf[rf.shape[0] // 2:], axis=0))
        b = (cp.asarray(np.frombuffer(raw, dtype=np.uint8))
             if isinstance(raw, (bytes, bytearray)) else cp.asarray(raw, dtype=cp.uint8))
        words = (b.size - b.size % 3) // 3 * 2
        words -= words % (4 * recon.RECORD_WORDS)
        return b, np.int32(words // recon.N_CH)

    def set_pages(self, raw_pages):
        """Refresh the collected page-pointer table. Kept OUT of baseband_frame so a
        CUDA graph can capture the launches: a pageable host->device copy is
        not capturable, and the table's device address never changes."""
        if self._dc is None or self._rows_avail is None:
            _, self._rows_avail = self._prep_raw(raw_pages[0])
        n_shots = len(raw_pages)
        if self._ptrs_host is None or self._ptrs_host.size != n_shots:
            self._ptrs_host = np.empty(n_shots, np.uint64)
            self._ptrs_dev = cp.empty(n_shots, cp.uint64)
        for i, page in enumerate(raw_pages):
            self._ptrs_host[i] = page.data.ptr
        self._ptrs_dev.set(self._ptrs_host)

    def baseband_frame(self, n_shots, onset, channel_data, n_angles):
        """The whole frame's baseband conversion in ONE launch: grid.z walks
        the collected ring pages via the pointer table (left sub-aperture's
        sequence, then right, in angle order). One launch instead of n_shots
        launches: every extra launch against a busy GPU blocks the host.

        The kernel never writes output rows past rows_avail-onset+15 (they
        are exactly zero): channel_data must be zero-initialized once and
        persist, and the grid skips the all-dead tail blocks."""
        kernel, grid, block, arguments = self.baseband_launch(
            n_shots, onset, channel_data, n_angles)
        with perf.gpu('reconstruct.decode'):
            kernel(grid, block, arguments)

    def baseband_launch(self, n_shots, onset, channel_data, n_angles):
        """The shared launch description for direct launches and CUDA graph capture."""
        n_ax = int(self._n)
        n_eff = max(1, min(n_ax, int(self._rows_avail) - onset + 15))
        return (self._decode_kernel, ((n_eff + DECODE_TILE - 1) // DECODE_TILE, n_shots, 1),
                        (DECODE_BLOCK,),
                        (self._ptrs_dev, self._dc, self._demod1d, self._taps,
                         channel_data, np.int32(onset), self._n,
                         self._rows_avail, np.int32(n_angles)))

    def compound_image(self, channel_data, angles):
        """The compound of all angles over the whole (n_angles, n_el, n_keep)
        element-major channel data: one das launch (each grid.z slice
        compounds its angle chunk into a partial image) plus its reduce over
        the full image. Matches the bench's per-angle reference loop to
        ~4e-3 max rel err (corr ~1.0): the fused kernel reorders the fp32 sum
        and rotates the carrier with fast-math __sincosf. The per-angle
        host math feeding the constant memory is np.float32-identical to
        the reference's."""
        for name, (kernel, grid, block, arguments) in zip(
                ('reconstruct.das', 'reconstruct.compound'),
                self.compound_launches(channel_data, angles)):
            with perf.gpu(name):
                kernel(grid, block, arguments)
        return self._image

    def compound_launches(self, channel_data, angles):
        """Prepare coefficient/workspace storage before a native graph borrows it."""
        plan = self._plan
        n_angles = len(angles)
        if tuple(angles) != self._angles_key:
            if n_angles > MAX_ANGLES:
                raise RuntimeError(
                    f"delay-and-sum kernel holds at most {MAX_ANGLES} angles; "
                    f"sequence has {n_angles}")
            self._set_das_const("c_sin", np.array(
                [np.float32(math.sin(a)) for a in angles], np.float32))
            self._set_das_const("c_cos", np.array(
                [np.float32(math.cos(a)) for a in angles], np.float32))
            self._set_das_const("c_t0", np.array(
                [np.float32(recon._t0_ref(plan.tx_el_x_np, a, plan.c))
                 for a in angles], np.float32))
            self._angles_key = tuple(angles)
        n_chunks = (n_angles + ANGLE_CHUNK - 1) // ANGLE_CHUNK
        if self._partials is None or self._partials.shape[0] != n_chunks:
            # persistent workspace: fixed addresses make this capture-safe
            self._partials = cp.empty((n_chunks, plan.nz, plan.nx), cp.complex64)
        bx, by = self._das_block
        das = (self._das_kernel, ((plan.nx + bx - 1) // bx, (plan.nz + by - 1) // by, n_chunks),
                     self._das_block,
                     (channel_data, plan.px_x, plan.px_z, self._partials,
                      np.int32(n_angles), self._n) + self._das_scalar_tail)
        nred = plan.nz * plan.nx
        reduce = (self._reduce_kernel, ((nred + 255) // 256,), (256,),
                        (self._partials, self._image,
                         np.int32(n_chunks), np.int32(nred)))
        return das, reduce
