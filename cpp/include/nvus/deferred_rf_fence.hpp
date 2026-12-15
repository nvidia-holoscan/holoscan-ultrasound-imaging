// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0
#pragma once
#include "nvus/runtime.hpp"
#include <stdexcept>

namespace nvus {
// The caller keeps the source ring alive and bounds outstanding copies plus
// TX lookahead below its capacity. A batch's last copy orders all earlier
// copies on that same stream. This owner prevents producer-event reuse while
// the wait moves past frame publication and the next TX submissions.
class DeferredRfFence {
public:
  bool pending() const { return bool(last_.owner); }
  void defer(const Buffer &last) {
    if (pending() || !last.owner || !last.wait_ready)
      throw std::logic_error("Deferred RF fence requires one owned producer fence");
    last_ = last;
  }
  void wait() {
    if (!pending()) return;
    last_.wait_ready();
    last_ = {};
  }
private:
  Buffer last_;
};
} // namespace nvus
