// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0
#pragma once
#include "nvus/runtime.hpp"
#include <map>
namespace nvus {
// One producer stages complete observations; eight workers persist packed frames.
// Sixteen host slots bound memory/backpressure. submit retires GPU reads before
// returning, so disk latency cannot retain acquisition pool leases.
class RfRecorder {
public:
  RfRecorder(std::string directory, size_t frame_bytes, int device = -1);
  ~RfRecorder();
  void submit(const Observation &, const std::string &metadata_json);
  void close();
  std::map<std::string, uint64_t> statistics() const;
private:
  struct Impl;
  std::unique_ptr<Impl> impl_;
};
}
