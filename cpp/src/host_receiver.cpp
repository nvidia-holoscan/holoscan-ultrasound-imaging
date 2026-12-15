// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0
#include "nvus/host_receiver.hpp"
#include <array>
#include <arpa/inet.h>
#include <cerrno>
#include <cstring>
#include <poll.h>
#include <stdexcept>
#include <thread>
#include <unistd.h>

namespace nvus {
namespace {
void need(bool ok, const char *message) {
  if (!ok) throw std::runtime_error(message);
}
void check(CUresult status) {
  if (status != CUDA_SUCCESS)
    throw std::runtime_error("Receiver CUDA failure: " + std::to_string(status));
}
bool valid_id(uint64_t id) { return id == 1 || (id >= 0x1000 && id < 0x2000); }
}
void HostMetadataReceiver::copy_metadata_to_host(uint32_t page, void *destination, CUevent event) {
  need(page < pages_, "Metadata requires a valid RX page");
  if (!host_buffer_) {
    // Device-memory ring (discrete GPU): the NIC wrote through DMA-BUF, so the
    // CUDA read below needs the driver's write-visibility fence first.
    if (flush_writes_)
      check(cuFlushGPUDirectRDMAWrites(CU_FLUSH_GPU_DIRECT_RDMA_WRITES_TARGET_CURRENT_CTX,
                                       CU_FLUSH_GPU_DIRECT_RDMA_WRITES_TO_OWNER));
    RoceReceiver::copy_metadata_to_host(page, destination, event);
    check(cuEventSynchronize(event));
    ++copies;
    return;
  }
  const auto offset = cu_page_size_ * page + metadata_offset_;
  need(offset <= cu_buffer_size_ && hololink::METADATA_SIZE <= cu_buffer_size_ - offset,
       "Host metadata lies outside the RX allocation");
  // Called after successful RDMA completion. Only registered host memory is
  // eligible: its CPU visibility does not require a GPU read or CUDA fence.
  std::atomic_thread_fence(std::memory_order_acquire);
  std::array<uint8_t, hololink::METADATA_SIZE> snapshot;
  std::memcpy(snapshot.data(), static_cast<const uint8_t *>(host_buffer_) + offset,
              snapshot.size());
  if (copies < 256 || copies % 1024 == 0) {
    RoceReceiver::copy_metadata_to_host(page, destination, event);
    check(cuEventSynchronize(event));
    need(std::memcmp(snapshot.data(), destination, snapshot.size()) == 0,
         "Host metadata differs from the CUDA reference copy");
    ++verified;
  } else {
    std::memcpy(destination, snapshot.data(), snapshot.size());
  }
  ++copies;
}
const hololink::Hololink::FrameMetadata HostMetadataReceiver::get_frame_metadata(void *buffer, CUevent) {
  return hololink::Hololink::deserialize_metadata(
      static_cast<const uint8_t *>(buffer), hololink::METADATA_SIZE);
}

void PollingHostReceiver::start_polling() {
  need(!attempted_ && !closed_, "Direct receiver cannot restart");
  if (!host_buffer_) {
    CUdevice device;
    int ordering = 0, options = 0;
    check(cuCtxGetDevice(&device));
    check(cuDeviceGetAttribute(&ordering,
        CU_DEVICE_ATTRIBUTE_GPU_DIRECT_RDMA_WRITES_ORDERING, device));
    if (ordering < CU_GPU_DIRECT_RDMA_WRITES_ORDERING_OWNER) {
      check(cuDeviceGetAttribute(&options,
          CU_DEVICE_ATTRIBUTE_GPU_DIRECT_RDMA_FLUSH_WRITES_OPTIONS, device));
      need(options & CU_FLUSH_GPU_DIRECT_RDMA_WRITES_OPTION_HOST,
           "GPU RDMA writes require an unsupported visibility fence");
      flush_writes_ = true;
    }
  }
  attempted_ = true;
  check(cuMemHostAlloc(&metadata_, hololink::METADATA_SIZE, CU_MEMHOSTALLOC_PORTABLE));
  check(cuEventCreate(&metadata_event_, CU_EVENT_DISABLE_TIMING));
  // The installed start() posts 4096 receive WRs, IDs 0x1000 through 0x1fff.
  // Its failure cleanup is unchecked, so failed startup must be quarantined.
  need(RoceReceiver::start(), "Direct receiver startup failed; cleanup unproven");
  posted_ = 4096;
  started_ = true;
}

void PollingHostReceiver::drain_async() {
  if (!ib_context_) return;
  for (unsigned batch = 0; batch < 100; ++batch) {
    check_async_events();
    pollfd fd{ib_context_->async_fd, POLLIN, 0};
    const int result = poll(&fd, 1, 0);
    if (result < 0 && errno == EINTR) continue;
    need(result >= 0 && !(fd.revents & (POLLERR | POLLHUP | POLLNVAL)),
         "Direct receiver asynchronous event channel failed");
    if (!result) return;
  }
  throw std::runtime_error("Direct receiver asynchronous events did not quiesce");
}

bool PollingHostReceiver::next(std::chrono::steady_clock::time_point deadline,
    const std::atomic_bool &cancelled, hololink::operators::RoceReceiverMetadata &out) {
  using Clock = std::chrono::steady_clock;
  need(started_ && !closed_ && !done_, "Direct receiver is not open");
  try {
    check_async_events();
    need(!receive_path_failed(), "Direct receiver asynchronous failure");
    unsigned polls = 0;
    const auto begin = Clock::now();
    while (!cancelled && Clock::now() < deadline) {
      ibv_wc wc{};
      const int count = ibv_poll_cq(ib_cq_, 1, &wc);
      need(count >= 0, "Direct receiver CQ poll failed");
      if (!count) {
        if (++polls % 256 == 0) {
          check_async_events();
          need(!receive_path_failed(), "Direct receiver asynchronous failure");
          if (Clock::now() - begin > std::chrono::milliseconds(1)) std::this_thread::yield();
        }
        continue;
      }
      need(posted_ > 0, "Direct receiver received an unposted completion");
      --posted_;
      need(wc.status == IBV_WC_SUCCESS, "Direct receiver completion failed");
      need(wc.opcode == IBV_WC_RECV_RDMA_WITH_IMM && (wc.wc_flags & IBV_WC_WITH_IMM) &&
           wc.qp_num == qp_number_ && valid_id(wc.wr_id), "Unexpected direct receive completion");
      const uint32_t immediate = ntohl(wc.imm_data);
      const uint32_t page = page_from_imm(immediate);
      need(page < pages_, "Direct receiver page outside registered ring");
      timespec received{};
      need(clock_gettime(CLOCK_MONOTONIC, &received) == 0, "Receiver clock failed");
      copy_metadata_to_host(page, metadata_, metadata_event_);
      const auto metadata = get_frame_metadata(metadata_, metadata_event_);
      need(same_psn(metadata.psn, psn_from_imm(immediate)), "Direct receiver metadata PSN mismatch");
      out.received_frame_number = ++completions_;
      out.imm_data = immediate;
      out.received_s = received.tv_sec;
      out.received_ns = received.tv_nsec;
      out.frame_memory = cu_buffer_ + cu_page_size_ * page;
      out.metadata_memory = out.frame_memory + metadata_offset_;
      out.dropped = 0;
      out.frame_metadata = metadata;
      out.frame_number = frame_number_.update(metadata.frame_number);
      ibv_recv_wr wr{};
      wr.wr_id = 1;
      ibv_recv_wr *bad = nullptr;
      need(ibv_post_recv(ib_qp_, &wr, &bad) == 0, "Direct receiver repost failed");
      ++posted_;
      return true;
    }
    return false;
  } catch (...) {
    receive_path_failed_ = true;
    throw;
  }
}

void PollingHostReceiver::close_polling() {
  if (closed_) return;
  need(!attempted_ || started_, "Direct receiver startup cleanup unproven");
  done_ = true;
  if (ib_qp_) {
    drain_async();
    ibv_qp_attr attr{};
    attr.qp_state = IBV_QPS_ERR;
    need(ibv_modify_qp(ib_qp_, &attr, IBV_QP_STATE) == 0, "Direct receiver QP stop failed");
    const auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(2);
    while (posted_) {
      ibv_wc wc{};
      const int count = ibv_poll_cq(ib_cq_, 1, &wc);
      need(count >= 0, "Direct receiver cleanup CQ poll failed");
      if (count) {
        need(valid_id(wc.wr_id) && wc.qp_num == qp_number_, "Unexpected cleanup completion");
        // A fault WC also retires its WR. Preserve the run failure, but still
        // account for it so teardown can prove that DMA work has stopped.
        if (wc.status != IBV_WC_SUCCESS && wc.status != IBV_WC_WR_FLUSH_ERR)
          receive_path_failed_ = true;
        --posted_;
      } else {
        drain_async();
        need(std::chrono::steady_clock::now() < deadline, "Direct receiver WR drain timed out");
        std::this_thread::yield();
      }
    }
    drain_async();
    need(ibv_destroy_qp(ib_qp_) == 0, "Direct receiver QP destruction failed");
    ib_qp_ = nullptr;
  }
  if (ib_mr_) {
    need(ibv_dereg_mr(ib_mr_) == 0, "Direct receiver MR deregistration failed");
    ib_mr_ = nullptr;
  }
  if (dmabuf_fd_ >= 0) {
    const int fd = dmabuf_fd_;
    dmabuf_fd_ = -1;
    need(::close(fd) == 0, "Direct receiver DMA-BUF close failed");
  }
  if (ib_cq_) {
    drain_async();
    need(ibv_destroy_cq(ib_cq_) == 0, "Direct receiver CQ destruction failed");
    ib_cq_ = nullptr;
  }
  // This mode never requests CQ notification, so there are no completion-
  // channel events to acknowledge. Asynchronous device events are drained above.
  if (ib_completion_channel_) {
    need(ibv_destroy_comp_channel(ib_completion_channel_) == 0, "Receiver channel destruction failed");
    ib_completion_channel_ = nullptr;
  }
  if (ib_pd_) {
    need(ibv_dealloc_pd(ib_pd_) == 0, "Receiver PD destruction failed");
    ib_pd_ = nullptr;
  }
  if (ib_context_) {
    drain_async();
    need(ibv_close_device(ib_context_) == 0, "Receiver device close failed");
    ib_context_ = nullptr;
  }
  if (metadata_event_) {
    check(cuEventSynchronize(metadata_event_));
    check(cuEventDestroy(metadata_event_));
    metadata_event_ = nullptr;
  }
  if (metadata_) { check(cuMemFreeHost(metadata_)); metadata_ = nullptr; }
  for (auto *fd : {&control_r_, &control_w_}) {
    if (*fd >= 0) {
      const auto old = *fd;
      *fd = -1;
      need(::close(old) == 0, "Receiver control pipe close failed");
    }
  }
  closed_ = true;
}
} // namespace nvus
