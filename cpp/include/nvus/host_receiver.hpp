// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0
#pragma once
#include <atomic>
#include <chrono>
#include <hololink/operators/roce_receiver/roce_receiver.hpp>

namespace nvus {
class HostMetadataReceiver : public hololink::operators::RoceReceiver {
public:
  using RoceReceiver::RoceReceiver;
  uint64_t copies = 0, verified = 0;
  void copy_metadata_to_host(uint32_t, void *, CUevent) override;
  const hololink::Hololink::FrameMetadata get_frame_metadata(void *, CUevent) override;
protected:
  bool flush_writes_ = false;
};
// Polling receiver for the installed Hololink receiver ABI. The ring is pinned
// host memory on an integrated GPU and DMA-BUF device memory on a discrete one;
// metadata is read from the host ring when there is one. Calls
// belong to one acquisition thread; cancellation alone may come from another.
class PollingHostReceiver final : public HostMetadataReceiver {
public:
  using HostMetadataReceiver::HostMetadataReceiver;
  void start_polling();
  bool next(std::chrono::steady_clock::time_point, const std::atomic_bool &,
            hololink::operators::RoceReceiverMetadata &);
  void close_polling();
  uint64_t completions() const { return completions_; }
private:
  void drain_async();
  bool attempted_ = false, started_ = false, closed_ = false;
  unsigned posted_ = 0;
  uint64_t completions_ = 0;
  void *metadata_ = nullptr;
  CUevent metadata_event_ = nullptr;
};
} // namespace nvus
