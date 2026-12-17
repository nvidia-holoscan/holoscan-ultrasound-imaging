// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0
#include "nvus/host_tx.hpp"
#include <arpa/inet.h>
#include <cerrno>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <infiniband/verbs.h>
#include <limits>
#include <poll.h>
#include <sys/eventfd.h>
#include <unistd.h>

namespace nvus {
namespace {
std::atomic_bool cleanup_unproven{false};
void need(bool ok, const char *message) {
  if (!ok) throw std::runtime_error(std::string(message) + ": " + std::strerror(errno));
}
void modify(ibv_qp *qp, ibv_qp_attr &attributes, int mask) {
  const int error = ibv_modify_qp(qp, &attributes, mask);
  if (error) throw std::runtime_error("Host TX QP transition failed: " +
                                    std::string(std::strerror(error)));
}
}

struct HostTxSender::Impl {
  ibv_context *context = nullptr;
  ibv_pd *pd = nullptr;
  ibv_cq *cq = nullptr;
  ibv_qp *qp = nullptr;
  ibv_mr *mr = nullptr;
  void *storage = nullptr;
  uint64_t sent = 0, retired = 0;
  bool pending = false, closed = false, cleanup_failed = false;
  std::atomic_bool failed{false};
  std::atomic_bool monitor_stop{false};
  std::atomic_uint64_t acknowledged_events{0};
  std::thread monitor;
  int wake = -1;

  void start_monitor() {
    const int flags = fcntl(context->async_fd, F_GETFL);
    need(flags >= 0 && fcntl(context->async_fd, F_SETFL, flags | O_NONBLOCK) == 0,
         "Host TX async channel setup failed");
    wake = eventfd(0, EFD_CLOEXEC | EFD_NONBLOCK);
    need(wake >= 0, "Host TX monitor wake setup failed");
    monitor = std::thread([this] {
      while (!monitor_stop) {
        pollfd fds[2]{{context->async_fd, POLLIN, 0}, {wake, POLLIN, 0}};
        const int count = poll(fds, 2, 100);
        if (count < 0 && errno == EINTR) continue;
        if (count < 0 || (fds[0].revents & (POLLERR | POLLHUP | POLLNVAL))) {
          failed = true;
          return;
        }
        if (fds[1].revents || monitor_stop) return;
        if (!(fds[0].revents & POLLIN)) continue;
        ibv_async_event event{};
        if (ibv_get_async_event(context, &event)) {
          if (errno == EINTR || errno == EAGAIN) continue;
          failed = true;
          return;
        }
        // This context is private to the sender. An unexpected device, port,
        // QP or CQ event fails the run conservatively, but must still be acked.
        // Keep acknowledging during QP/CQ destruction: draining only before
        // destroy leaves a race with a new event that makes destroy block.
        failed = true;
        ibv_ack_async_event(&event);
        ++acknowledged_events;
      }
    });
  }

  void stop_monitor() {
    monitor_stop = true;
    if (wake >= 0) {
      const uint64_t one = 1;
      const auto ignored = write(wake, &one, sizeof(one));
      (void)ignored; // poll's bounded timeout also releases the monitor.
    }
    if (monitor.joinable()) monitor.join();
    if (wake >= 0) { ::close(wake); wake = -1; }
  }

  bool poll_completion(bool stopping) {
    ibv_wc completion{};
    const int count = ibv_poll_cq(cq, 1, &completion);
    if (count < 0) { failed = true; throw std::runtime_error("Host TX CQ poll failed"); }
    if (!count) return false;
    // Failed WCs only guarantee identity/status fields; opcode is undefined.
    if (!pending || completion.wr_id != retired || completion.qp_num != qp->qp_num) {
      failed = true;
      throw std::runtime_error("Host TX completion identity differs from pending work");
    }
    ++retired;
    pending = false;
    if (stopping && completion.status == IBV_WC_WR_FLUSH_ERR) return true;
    if (completion.status != IBV_WC_SUCCESS || completion.opcode != IBV_WC_SEND) {
      failed = true;
      if (!stopping) throw std::runtime_error("Host TX completion failed");
    }
    return true;
  }

  void close() {
    if (cleanup_failed) throw std::runtime_error("Host TX cleanup previously failed; resources retained");
    if (closed) return;
    closed = true;
    auto checked = [](int result, const char *name) {
      if (!result) return;
      throw std::runtime_error(std::string("Host TX cleanup failed at ") + name);
    };
    try {
      if (qp) {
        ibv_qp_attr attributes{};
        attributes.qp_state = IBV_QPS_ERR;
        modify(qp, attributes, IBV_QP_STATE);
        const auto deadline = Clock::now() + std::chrono::seconds(2);
        while (pending) {
          if (poll_completion(true)) continue;
          if (Clock::now() >= deadline) throw std::runtime_error("Host TX drain timed out");
          std::this_thread::yield();
        }
        checked(ibv_destroy_qp(qp), "QP"); qp = nullptr;
      }
      if (cq) { checked(ibv_destroy_cq(cq), "CQ"); cq = nullptr; }
      if (mr) { checked(ibv_dereg_mr(mr), "MR"); mr = nullptr; }
      if (pd) { checked(ibv_dealloc_pd(pd), "PD"); pd = nullptr; }
      stop_monitor();
      if (context) { checked(ibv_close_device(context), "context"); context = nullptr; }
      std::free(storage);
      storage = nullptr;
    } catch (...) {
      cleanup_failed = cleanup_unproven = true;
      stop_monitor();
      throw;
    }
  }
};

HostTxSender::HostTxSender(const std::string &device, unsigned port,
                           const std::string &peer_ip, uint32_t peer_qp)
    : impl_(std::make_unique<Impl>()) {
  if (cleanup_unproven) throw std::runtime_error("Prior host TX cleanup requires process restart");
  if (device.empty() || !port || port > 255 || !peer_qp || peer_qp > 0xffffff)
    throw std::invalid_argument("Invalid host TX endpoint");
  ibv_gid destination{};
  destination.raw[10] = destination.raw[11] = 0xff;
  if (inet_pton(AF_INET, peer_ip.c_str(), destination.raw + 12) != 1)
    throw std::invalid_argument("Host TX requires an IPv4 destination");
  try {
    need(ibv_fork_init() == 0, "Host TX fork initialization failed");
    int count = 0;
    auto **devices = ibv_get_device_list(&count);
    need(devices != nullptr, "Cannot enumerate host TX devices");
    for (int i = 0; i < count; ++i)
      if (device == ibv_get_device_name(devices[i])) {
        impl_->context = ibv_open_device(devices[i]);
        break;
      }
    ibv_free_device_list(devices);
    need(impl_->context != nullptr, "Cannot open host TX device");
    impl_->start_monitor();
    ibv_port_attr port_attributes{};
    need(ibv_query_port(impl_->context, port, &port_attributes) == 0,
         "Cannot query host TX port");
    if (port_attributes.state != IBV_PORT_ACTIVE ||
        port_attributes.link_layer != IBV_LINK_LAYER_ETHERNET ||
        port_attributes.active_mtu < IBV_MTU_4096)
      throw std::runtime_error("Host TX requires an active Ethernet port with MTU 4096");
    int gid_index = -1;
    for (int i = 0; i < port_attributes.gid_tbl_len; ++i) {
      ibv_gid_entry entry{};
      if (ibv_query_gid_ex(impl_->context, port, i, &entry, 0)) continue;
      const uint8_t mapped[12] = {0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0xff, 0xff};
      if (entry.gid_type == IBV_GID_TYPE_ROCE_V2 &&
          std::memcmp(entry.gid.raw, mapped, sizeof(mapped)) == 0) {
        gid_index = i;
        break;
      }
    }
    if (gid_index < 0) throw std::runtime_error("No IPv4 RoCE v2 GID on host TX port");
    impl_->pd = ibv_alloc_pd(impl_->context);
    need(impl_->pd != nullptr, "Cannot allocate host TX protection domain");
    impl_->cq = ibv_create_cq(impl_->context, 2, nullptr, nullptr, 0);
    need(impl_->cq != nullptr, "Cannot allocate host TX completion queue");
    impl_->storage = std::aligned_alloc(4096, 4096);
    need(impl_->storage != nullptr, "Cannot allocate host TX staging buffer");
    impl_->mr = ibv_reg_mr(impl_->pd, impl_->storage, 4096, IBV_ACCESS_LOCAL_WRITE);
    need(impl_->mr != nullptr, "Cannot register host TX staging buffer");
    ibv_qp_init_attr init{};
    init.qp_type = IBV_QPT_UC;
    init.send_cq = init.recv_cq = impl_->cq;
    init.cap.max_send_wr = init.cap.max_recv_wr = 2;
    init.cap.max_send_sge = init.cap.max_recv_sge = 1;
    impl_->qp = ibv_create_qp(impl_->pd, &init);
    need(impl_->qp != nullptr, "Cannot create host TX queue pair");
    ibv_qp_attr attributes{};
    attributes.qp_state = IBV_QPS_INIT;
    attributes.port_num = port;
    attributes.qp_access_flags = IBV_ACCESS_LOCAL_WRITE | IBV_ACCESS_REMOTE_WRITE;
    modify(impl_->qp, attributes,
           IBV_QP_STATE | IBV_QP_PKEY_INDEX | IBV_QP_PORT | IBV_QP_ACCESS_FLAGS);
    attributes = {};
    attributes.qp_state = IBV_QPS_RTR;
    attributes.path_mtu = IBV_MTU_4096;
    attributes.dest_qp_num = peer_qp;
    attributes.rq_psn = 0;
    attributes.ah_attr.is_global = 1;
    attributes.ah_attr.port_num = port;
    attributes.ah_attr.grh.dgid = destination;
    attributes.ah_attr.grh.hop_limit = 0xff;
    attributes.ah_attr.grh.sgid_index = gid_index;
    modify(impl_->qp, attributes,
           IBV_QP_STATE | IBV_QP_AV | IBV_QP_PATH_MTU | IBV_QP_DEST_QPN | IBV_QP_RQ_PSN);
    attributes = {};
    attributes.qp_state = IBV_QPS_RTS;
    attributes.sq_psn = 0;
    modify(impl_->qp, attributes, IBV_QP_STATE | IBV_QP_SQ_PSN);
  } catch (...) {
    try { impl_->close(); }
    catch (...) { (void)impl_.release(); }
    throw;
  }
}
HostTxSender::~HostTxSender() {
  try { stop(); }
  catch (...) {
    std::fprintf(stderr, "Host TX resources retained after unproven cleanup; restart process\n");
    (void)impl_.release();
  }
}
void HostTxSender::send(const std::vector<uint8_t> &packet) {
  auto &s = *impl_;
  if (s.closed || s.failed || s.pending || packet.empty() || packet.size() > 4096 ||
      s.sent == std::numeric_limits<uint64_t>::max())
    throw std::logic_error("Host TX unavailable, buffer still pending, or invalid packet size");
  std::memcpy(s.storage, packet.data(), packet.size());
  ibv_sge element{};
  element.addr = reinterpret_cast<uintptr_t>(s.storage);
  element.length = packet.size();
  element.lkey = s.mr->lkey;
  ibv_send_wr request{}, *bad = nullptr;
  request.wr_id = s.sent;
  request.sg_list = &element;
  request.num_sge = 1;
  request.opcode = IBV_WR_SEND;
  request.send_flags = IBV_SEND_SIGNALED;
  const auto error = ibv_post_send(s.qp, &request, &bad);
  if (error) {
    s.failed = true;
    throw std::runtime_error("Host TX send submission failed: " + std::string(std::strerror(error)));
  }
  ++s.sent;
  s.pending = true;
}
bool HostTxSender::flush(Clock::time_point deadline, const std::atomic_bool &cancelled) {
  auto &s = *impl_;
  if (s.closed || s.failed) throw std::logic_error("Host TX is closed or failed");
  unsigned polls = 0;
  while (s.pending && !cancelled && Clock::now() < deadline) {
    if (s.failed) throw std::runtime_error("Host TX asynchronous failure");
    if (!s.poll_completion(false) && ++polls > 256) std::this_thread::yield();
  }
  return !s.pending;
}
void HostTxSender::stop() { if (impl_) impl_->close(); }
uint32_t HostTxSender::qp_number() const { return impl_->qp ? impl_->qp->qp_num : 0; }
uint64_t HostTxSender::submitted() const { return impl_->sent; }
uint64_t HostTxSender::completed() const { return impl_->retired; }
bool HostTxSender::failed() const { return impl_->failed; }
} // namespace nvus
