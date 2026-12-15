# PGX SDK image

For installation and updates, follow the [setup guide](../docs/setup.md).
This document describes the SDK build internals.

HSB is an external dependency, pinned to public
[3.0.0](https://github.com/nvidia-holoscan/holoscan-sensor-bridge/releases/tag/3.0.0),
commit `305f21d362433a437ebf8b4c5423d001e4c99921`.
All five [patches](patches/) are required, in filename order:

- `10-roce-receive-failure.patch`: remaining async-error and teardown fixes; fatal-event detection is upstream.
- `20-roce-receive-diagnostics.patch`: completion, metadata and async-event logging.
- `30-roce-receive-queue.patch`: queue depth; early burst retention is upstream.
- `50-ultrasound-fpga-uuid.patch`: additional TI FPGA UUID; default unchanged.
- `60-raw-roce-python.patch`: raw RoCE bindings for bounded receive-only captures,
  plus metadata mapping support for the native transport handoff.

The Dockerfile applies them in filename order during image build only;
already-applied patches are accepted. Incompatible patches fail the build.
The local SDK checkout stays clean; startup never patches it.
Setup updates only clean SDK checkouts and never discards local SDK edits.

The image retains the patches in `/opt/nvus/hsb-patches` and the SDK revision
in its Docker labels. Existing `demo` containers and host environments are not used
or changed. Repeat setup preserves the installation and starts `nvus` if stopped.

Prerequisites: access to the SDK repository, NVIDIA drivers, Docker with BuildKit,
NVIDIA Container Toolkit, NIC/RDMA drivers, and access to NVIDIA's container
and public package repositories. If missing, setup builds `nvus-hsb:COMMIT`
from the pinned HSB `docker/Dockerfile`, selecting PGX's `cuda13` stage and
Holoscan 5.0.0. It does not build or launch the HSB demo.
The build targets PGX/GB10. Setup never transmits; software checks
do not qualify live hardware or display.
