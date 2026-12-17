// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0
#pragma once
#include <cstddef>
#include <cstdint>
#include <memory>
#include <string>

namespace nvus::perf {
class Session;

// Creates a new directory; metadata_json must be a JSON object. gpu_device < 0
// records CPU spans only. GPU spans require this device's current primary context.
void start(const std::string &directory, const std::string &metadata_json = "{}",
           double warmup_seconds = 0, size_t capacity = 8192,
           int gpu_device = -1);
// Flushes and joins the writer. Throws for incomplete/dropped records or errors.
// Stop producers first; outstanding spans have a bounded ten-second drain window.
void stop();
bool enabled() noexcept;

class Span {
public:
  // Stable labels: 1-95 ASCII letters/digits or _ . / : -. At most 256 distinct
  // (label, domain) pairs per session. Invalid/overflow samples invalidate it.
  explicit Span(const char *block, uint64_t correlation = 0) noexcept;
  static Span gpu(const char *block, uintptr_t stream,
                  uint64_t correlation = 0) noexcept;
  ~Span() noexcept;
  Span(Span &&other) noexcept;
  Span &operator=(Span &&other) noexcept;
  Span(const Span &) = delete;
  Span &operator=(const Span &) = delete;
  void stop() noexcept;

private:
  Span() noexcept = default;
  std::shared_ptr<Session> session_;
  char block_[96]{};
  uint64_t correlation_ = 0;
  uint64_t start_ns_ = 0;
  uintptr_t stream_ = 0;
  int gpu_slot_ = -1;
};
} // namespace nvus::perf
