// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0
#pragma once
#include "nvus/runtime.hpp"

namespace nvus {
struct DispatchError : std::runtime_error {
  using std::runtime_error::runtime_error;
};

// Dispatch exactly one acquisition rollout per HSDK activation. The caller
// owns hardware cleanup after this function has joined all SDK activity.
void dispatch_rollouts(const std::function<bool()> &, const std::atomic_bool &,
                    Clock::time_point);
} // namespace nvus
