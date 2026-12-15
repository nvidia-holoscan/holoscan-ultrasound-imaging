// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0
#pragma once
#include "nvus/runtime.hpp"

namespace nvus {
// Single acquisition-thread sender. A signaled NIC completion, not an FPGA
// acknowledgement, retires the one registered host staging buffer.
class HostTxSender {
public:
  HostTxSender(const std::string &device, unsigned port,
               const std::string &peer_ip, uint32_t peer_qp);
  ~HostTxSender();
  HostTxSender(const HostTxSender &) = delete;
  HostTxSender &operator=(const HostTxSender &) = delete;
  void send(const std::vector<uint8_t> &packet);
  bool flush(Clock::time_point deadline, const std::atomic_bool &cancelled);
  void stop();
  uint32_t qp_number() const;
  uint64_t submitted() const;
  uint64_t completed() const;
  bool failed() const;
private:
  friend struct HostTxLoopbackAccess;
  struct Impl;
  std::unique_ptr<Impl> impl_;
};
} // namespace nvus
