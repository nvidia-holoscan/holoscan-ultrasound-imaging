# Reconstruction from the equations

The live path has three CUDA launches: decode/filter, delay-and-sum, and sum
angle chunks. They are captured once and replayed for each frame. The code in
[`decode.cu`](../python/nvus/kernels/decode.cu) and
[`das.cu`](../python/nvus/kernels/das.cu) is the production device code, without
alternate experiment implementations or host launchers.

## RF to complex baseband

For receive element $e$, decode signed 12-bit samples, subtract the session's
channel DC estimate $d_e$, and demodulate at frequency $f_d$:

$$u_e[n] = (r_e[n+n_0]-d_e)\exp(-j2\pi f_d n/f_s).$$

Here $n_0$ is the calibrated onset and $f_s=50$ MHz. A centered 31-tap low-pass
filter gives

$$q_e[n] = \sum_{k=0}^{30} h[k]u_e[n+15-k].$$

Samples beyond the recorded window are zero. The capture spike in the first
eight raw samples is zeroed before DC subtraction. The decoder skips the
all-zero filter tail, so its persistent output buffer is initialized to zero.
The channel permutation follows the physical lane layout; it is not a free
choice of array ordering.

The fused kernel keeps a sample tile and its 15-sample halo in shared memory.
This avoids writing and rereading an intermediate array between demodulation
and filtering. Two shots supply the two 64-element receive halves for each angle.

## Travel time and coherent summation

For pixel $(x,z)$, steering angle $\theta$, element position $x_e$, and sound
speed $c$, the transmit and receive times are

$$t_\theta(x,z)=\frac{x\sin\theta+z\cos\theta}{c}+t_0(\theta),\qquad
  t_e(x,z)=\frac{\sqrt{(x-x_e)^2+z^2}}{c},$$

with $t_0(\theta)=-\min_e(x_e\sin\theta)/c$. Let $\delta_e$ be the half-sample
correction for odd-phase channels, $t_s$ the calibrated sample offset, and
$t_p$ the phase offset. The interpolated sample coordinate is

$$s_{\theta,e}=f_s(t_\theta+t_e+\delta_e+t_s).$$

With linear interpolation $L(q,s)=(1-w)q[\lfloor s\rfloor]+wq[\lfloor s\rfloor+1]$
and $w=s-\lfloor s\rfloor$, the image is

$$I(x,z)=\sum_\theta\sum_{e:\,|x-x_e|\le z/(2F)}
 L(q_{\theta,e},s_{\theta,e})
 \exp\!\left[j2\pi f_d(t_\theta+t_e+\delta_e+t_p)\right].$$

$F$ is the receive f-number. Samples outside the IQ window contribute nothing.
The sample and phase offsets differ when a causal filter introduces group delay;
the live centered FIR introduces none. Their definitions live in
[`timing_offsets`](../python/nvus/recon.py).

The fast kernel factors the exponential into transmit and receive terms.
Receive distance and phase are reused across eight angles. Each block writes a
partial image; the final kernel adds those chunks. This preserves the physical
equation while changing floating-point summation order relative to a simple
angle-by-angle implementation. The retained reference benchmark checks that
numerical difference.

## Image and ownership

The envelope is $A=|I|$. With a session-fixed reference $A_0$, display intensity is
$\min(20\log_{10}(A/A_0+10^{-12}),0)$ dB.

[`Beamformer`](../python/nvus/live_recon.py) prepares coefficients and launch
arguments. [`Processor`](../python/nvus/scanner_processing.py) owns the fixed
IQ/image buffers and captures the three launches through CuPy. Each submission
waits for the previous frame when changing streams, uploads the RF pointer table,
replays the graph on the caller's stream, copies the result to caller-owned
storage, and records a completion event. RF owners and returned images are
retained through completion. This ordering permits caller stream changes without reusing RF or
intermediate storage too early. Closing drains outstanding GPU work.
