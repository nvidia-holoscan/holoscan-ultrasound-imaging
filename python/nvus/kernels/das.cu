/*
 * SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
 * SPDX-License-Identifier: Apache-2.0
 */

#define NX 519
#define NZ 1271
#define N_EL 128
#define CHUNK 8
#define MAX_ANG 64
#define TWO_PI 6.2831853071795865f

__constant__ float c_el_x[N_EL];
__constant__ float c_sin[MAX_ANG];
__constant__ float c_cos[MAX_ANG];
__constant__ float c_t0[MAX_ANG];
__constant__ float c_seoff[N_EL];
__constant__ float c_uboff[N_EL];

template<int BLKX, int BLKY>
__global__ void __launch_bounds__(BLKX*BLKY, 8) das_kernel(
    const float2* __restrict__ iq,
    const float* __restrict__ px_x,
    const float* __restrict__ px_z,
    float2* __restrict__ part,
    const int n_angles, const int n_ax,
    const float fs, const float fd, const float inv_c,
    const float t_offset, const float t_peak, const float inv_2fnum)
{
    const int px = blockIdx.x * BLKX + threadIdx.x;
    const int pz = blockIdx.y * BLKY + threadIdx.y;
    if (px >= NX || pz >= NZ) return;
    const int ang0 = blockIdx.z * CHUNK;

    const float x = px_x[px];
    const float z = px_z[pz];
    const float zz = z * z;
    const float half_ap = z * inv_2fnum;
    const float inv_c_fs = inv_c * fs;
    const float fd_inv_c = fd * inv_c;
    const int fan = n_ax * N_EL;

    float s_ang[CHUNK];
    int abase[CHUNK];
    #pragma unroll
    for (int k = 0; k < CHUNK; ++k) {
        const int ang = ang0 + k;
        if (ang < n_angles) {
            const float tau = fmaf(inv_c, fmaf(c_sin[ang], x, c_cos[ang] * z), c_t0[ang]);
            s_ang[k] = tau * fs;
            abase[k] = ang * fan;
        } else {
            s_ang[k] = -3.0e38f;
            abase[k] = 0;
        }
    }

    float accR[CHUNK], accI[CHUNK];
    #pragma unroll
    for (int k = 0; k < CHUNK; ++k) { accR[k] = 0.f; accI[k] = 0.f; }

    int ebase = 0;
    for (int e = 0; e < N_EL; ++e, ebase += n_ax) {
        const float dx = x - c_el_x[e];
        if (fabsf(dx) > half_ap) continue;
        const float r = sqrtf(fmaf(dx, dx, zz));
        const float s_e = fmaf(r, inv_c_fs, c_seoff[e]);
        float uB = fmaf(r, fd_inv_c, c_uboff[e]);
        uB -= floorf(uB);
        float sB, cB;
        __sincosf(TWO_PI * uB, &sB, &cB);
        #pragma unroll
        for (int k = 0; k < CHUNK; ++k) {
            const float s = s_ang[k] + s_e;
            const int i0 = __float2int_rd(s);
            if ((unsigned)i0 >= (unsigned)(n_ax - 1)) continue;
            const float w = s - (float)i0;
            const float2* p = iq + (abase[k] + ebase + i0);
            const float2 a = __ldg(p);
            const float2 b = __ldg(p + 1);
            const float sr = fmaf(w, b.x - a.x, a.x);
            const float si = fmaf(w, b.y - a.y, a.y);
            accR[k] = fmaf(sr, cB, fmaf(-si, sB, accR[k]));
            accI[k] = fmaf(sr, sB, fmaf( si, cB, accI[k]));
        }
    }
    float outR = 0.f, outI = 0.f;
    #pragma unroll
    for (int k = 0; k < CHUNK; ++k) {
        const int ang = ang0 + k;
        if (ang >= n_angles) break;
        const float tau = fmaf(inv_c, fmaf(c_sin[ang], x, c_cos[ang] * z), c_t0[ang]);
        float uA = fd * tau;
        uA -= floorf(uA);
        float sA, cA;
        __sincosf(TWO_PI * uA, &sA, &cA);
        outR += accR[k] * cA - accI[k] * sA;
        outI += accR[k] * sA + accI[k] * cA;
    }
    __stcs(part + ((size_t)blockIdx.z * NZ + pz) * NX + px, make_float2(outR, outI));
}

__global__ void reduce_kernel(const float2* __restrict__ part,
                              float2* __restrict__ out, const int nchunks,
                              const int nred)
{
    const int i = blockIdx.x * blockDim.x + threadIdx.x;
    if (i >= nred) return;
    float re = 0.f, im = 0.f;
    for (int c = 0; c < nchunks; ++c) {
        const float2 v = __ldcs(part + (size_t)c * NZ * NX + i);
        re += v.x;
        im += v.y;
    }
    __stcs(out + i, make_float2(re, im));
}
