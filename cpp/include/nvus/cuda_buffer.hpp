// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0
#pragma once
#include "nvus/runtime.hpp"
namespace nvus {
// Primary CUDA context only. The copy's source must remain valid through
// wait_ready(); consumers register their stream before releasing the lease.
Buffer copy_cuda_buffer(uintptr_t source, size_t bytes, int device,
                        uintptr_t stream);
Buffer allocate_cuda_buffer(size_t bytes, int device);
// Fixed capacity; leases and unfinished GPU readers prevent slot reuse.
// Exhaustion fails explicitly rather than overwriting a retained observation.
class CudaBufferPool {
public:
  CudaBufferPool(size_t bytes, int device, size_t slots);
  ~CudaBufferPool();
  Buffer copy(uintptr_t source, uintptr_t stream);
private:
  struct Impl;
  std::unique_ptr<Impl> impl_;
};
} // namespace nvus
