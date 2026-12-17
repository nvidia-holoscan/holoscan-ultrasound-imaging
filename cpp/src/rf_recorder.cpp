// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0
#include "nvus/rf_recorder.hpp"
#include <algorithm>
#include <array>
#include <cerrno>
#include <cstring>
#include <cstdlib>
#include <filesystem>
#include <fcntl.h>
#include <openssl/sha.h>
#include <sstream>
#include <system_error>
#include <unistd.h>
#ifdef NVUS_WITH_CUDA
#include <cuda.h>
#endif

namespace nvus {
namespace {
uint64_t ns(Clock::time_point start) {
  return std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now()-start).count();
}
void io_error(const char *operation) { throw std::system_error(errno, std::generic_category(), operation); }
struct File {
  int fd;
  File(const std::filesystem::path &path, int flags) : fd(::open(path.c_str(), flags, 0600)) {
    if (fd < 0)
      io_error(errno == EINVAL && (flags & O_DIRECT)
                   ? "open recording file (O_DIRECT unsupported on this filesystem; use a local disk, not tmpfs)"
                   : "open recording file");
  }
  ~File() { if (fd >= 0) ::close(fd); }
  void sync() { if (::fsync(fd)) io_error("fsync recording file"); }
  void write(const void *data, size_t bytes) {
    auto p = static_cast<const char *>(data);
    while (bytes) {
      auto n = ::write(fd, p, bytes);
      if (n < 0 && errno == EINTR) continue;
      if (n <= 0) io_error("write recording file");
      p += n; bytes -= size_t(n);
    }
  }
};
#ifdef NVUS_WITH_CUDA
void cuda_check(CUresult result) {
  if (result != CUDA_SUCCESS) throw std::runtime_error("RF recording CUDA error " + std::to_string(result));
}
struct Context {
  CUdevice device;
  CUcontext value;
  explicit Context(int ordinal) {
    cuda_check(cuInit(0)); cuda_check(cuDeviceGet(&device, ordinal));
    cuda_check(cuDevicePrimaryCtxRetain(&value, device));
  }
  ~Context() { cuDevicePrimaryCtxRelease(device); }
};
struct Current {
  explicit Current(CUcontext context) { cuda_check(cuCtxPushCurrent(context)); }
  ~Current() { CUcontext previous; cuCtxPopCurrent(&previous); }
};
#endif
}
struct RfRecorder::Impl {
  struct Slot {
    std::shared_ptr<void> memory;
    std::string name, metadata;
    std::vector<size_t> sizes;
  };
  std::filesystem::path directory;
  size_t frame_bytes = 0;
  int device = -1;
  std::array<Slot, 16> slots;
  std::deque<size_t> free, queued;
  std::vector<std::thread> workers;
  mutable std::mutex mutex;
  std::condition_variable changed;
  bool closing = false;
  std::exception_ptr failure;
  uint64_t submitted = 0, written = 0, peak = 0, wait_ns = 0, staging_ns = 0, writer_ns = 0, elapsed_ns = 0;
  uint64_t checksum_ns = 0, write_ns = 0, sync_ns = 0;
  Clock::time_point started{};
#ifdef NVUS_WITH_CUDA
  std::shared_ptr<Context> context;
  CUstream stream = nullptr;
#endif
  ~Impl() {
    try { close(); } catch (...) {}
#ifdef NVUS_WITH_CUDA
    if (stream && cuCtxPushCurrent(context->value) == CUDA_SUCCESS) {
      cuStreamDestroy(stream); CUcontext previous; cuCtxPopCurrent(&previous);
    }
#endif
  }
  void initialize(std::string path, size_t bytes, int ordinal) {
    if (!bytes || bytes > (size_t{1} << 28) || ordinal < -1)
      throw std::invalid_argument("RF recorder requires a positive frame size <=256 MiB and device >=-1");
    directory = std::move(path); frame_bytes = bytes; device = ordinal;
    if (!std::filesystem::create_directory(directory))
      throw std::invalid_argument("RF recording directory must be new");
#ifdef NVUS_WITH_CUDA
    if (device >= 0) {
      context = std::make_shared<Context>(device);
      Current current(context->value);
      cuda_check(cuStreamCreate(&stream, CU_STREAM_NON_BLOCKING));
    }
#else
    if (device >= 0) throw std::invalid_argument("CUDA recording is not compiled");
#endif
    for (size_t i = 0; i < slots.size(); ++i) {
#ifdef NVUS_WITH_CUDA
      if (context) {
        Current current(context->value);
        void *memory = nullptr; cuda_check(cuMemAllocHost(&memory, bytes));
        slots[i].memory = std::shared_ptr<void>(memory, [owner=context](void *p) {
          if (cuCtxPushCurrent(owner->value) == CUDA_SUCCESS) {
            cuMemFreeHost(p); CUcontext previous; cuCtxPopCurrent(&previous);
          }
        });
      } else
#endif
      {
        void *memory = std::aligned_alloc(4096, (bytes + 4095) & ~size_t{4095});
        if (!memory) throw std::bad_alloc();
        slots[i].memory = std::shared_ptr<void>(memory, std::free);
      }
      free.push_back(i);
    }
    for (unsigned i = 0; i < 8; ++i) workers.emplace_back([this] { work(); });
  }
  std::array<uint64_t, 3> persist(Slot &slot) {
    auto path = directory / slot.name;
    if (!std::filesystem::create_directory(path)) throw std::runtime_error("RF frame already exists");
    auto data = static_cast<const uint8_t *>(slot.memory.get());
    std::ostringstream metadata;
    metadata << "{\"sha256\":[";
    size_t offset = 0;
    auto start = Clock::now();
    constexpr char hex[] = "0123456789abcdef";
    for (size_t i = 0; i < slot.sizes.size(); ++i) {
      unsigned char hash[SHA256_DIGEST_LENGTH];
      if (!SHA256(data + offset, slot.sizes[i], hash)) throw std::runtime_error("RF checksum failed");
      if (i) metadata << ',';
      metadata << '"';
      for (auto byte : hash) metadata << hex[byte >> 4] << hex[byte & 15];
      metadata << '"'; offset += slot.sizes[i];
    }
    metadata << "]," << slot.metadata.substr(1) << '\n';
    const auto checksum_time = ns(start);
    start = Clock::now();
    // Full PW frames and page-aligned staging can bypass the filesystem cache.
    const int direct = frame_bytes % 4096 == 0 && reinterpret_cast<uintptr_t>(data) % 4096 == 0 ? O_DIRECT : 0;
    File rf(path / "rf.bin", O_CREAT | O_EXCL | O_WRONLY | direct);
    rf.write(data, frame_bytes);
    const auto text = metadata.str();
    File index(path / "observation.json", O_CREAT | O_EXCL | O_WRONLY);
    index.write(text.data(), text.size());
    const auto write_time = ns(start);
    start = Clock::now();
    rf.sync(); index.sync();
    File folder(path, O_RDONLY | O_DIRECTORY); folder.sync();
    File parent(directory, O_RDONLY | O_DIRECTORY); parent.sync();
    return {checksum_time, write_time, ns(start)};
  }
  void work() noexcept {
    try {
      for (;;) {
        size_t index;
        {
          std::unique_lock<std::mutex> lock(mutex);
          changed.wait(lock, [&] { return closing || failure || !queued.empty(); });
          if (failure || (closing && queued.empty())) return;
          index = queued.front(); queued.pop_front();
        }
        auto start = Clock::now(); const auto timing = persist(slots[index]);
        {
          std::lock_guard<std::mutex> lock(mutex);
          ++written; writer_ns += ns(start); elapsed_ns = ns(started); free.push_back(index);
          checksum_ns += timing[0]; write_ns += timing[1]; sync_ns += timing[2];
        }
        changed.notify_all();
      }
    } catch (...) {
      { std::lock_guard<std::mutex> lock(mutex); if (!failure) failure = std::current_exception(); }
      changed.notify_all();
    }
  }
  void close() {
    { std::lock_guard<std::mutex> lock(mutex); closing = true; }
    changed.notify_all();
    for (auto &worker : workers) if (worker.joinable()) worker.join();
    if (failure) std::rethrow_exception(failure);
    if (written != submitted) throw std::runtime_error("RF writer did not drain every submitted frame");
  }
};
RfRecorder::RfRecorder(std::string path, size_t bytes, int device) : impl_(std::make_unique<Impl>()) {
  impl_->initialize(std::move(path), bytes, device);
}
RfRecorder::~RfRecorder() = default;
void RfRecorder::submit(const Observation &observation, const std::string &metadata) {
  auto &s = *impl_;
  if (!observation.complete || observation.buffers.empty() || observation.buffers.size() != observation.events.size()
      || metadata.size() < 2 || metadata.front() != '{' || metadata.back() != '}')
    throw std::invalid_argument("RF recording requires a complete observation and JSON metadata object");
  size_t total = 0;
  for (size_t i = 0; i < observation.buffers.size(); ++i) {
    const auto &buffer = observation.buffers[i];
    if (!buffer.owner || !buffer.data || buffer.size != size_t(observation.events[i].samples)*96
        || (buffer.kind == MemoryKind::Cuda && buffer.device != s.device))
      throw std::invalid_argument("RF recording buffer differs from event geometry/device");
    if (buffer.size > s.frame_bytes - total) throw std::invalid_argument("RF frame exceeds staging slot");
    total += buffer.size;
  }
  if (total != s.frame_bytes) throw std::invalid_argument("RF frame size changed");
  const auto entered = Clock::now();
  size_t index;
  {
    std::unique_lock<std::mutex> lock(s.mutex);
    if (s.started == Clock::time_point{}) s.started = entered;
    s.changed.wait(lock, [&] { return s.closing || s.failure || !s.free.empty(); });
    if (s.failure) std::rethrow_exception(s.failure);
    if (s.closing) throw std::runtime_error("RF recorder is closed");
    index = s.free.front(); s.free.pop_front(); s.wait_ns += ns(entered);
    s.peak = std::max<uint64_t>(s.peak, s.slots.size()-s.free.size());
  }
  auto start = Clock::now(); auto &slot = s.slots[index];
  try {
    slot.name = "observation_" + std::to_string(observation.run_id) + "_" + std::to_string(observation.observation_id);
    slot.metadata = metadata; slot.sizes.clear();
    auto destination = static_cast<uint8_t *>(slot.memory.get());
#ifdef NVUS_WITH_CUDA
    std::unique_ptr<Current> current;
    if (s.context) current = std::make_unique<Current>(s.context->value);
#endif
    for (const auto &buffer : observation.buffers) {
      if (buffer.wait_ready) buffer.wait_ready();
#ifdef NVUS_WITH_CUDA
      if (buffer.kind == MemoryKind::Cuda)
        cuda_check(cuMemcpyDtoHAsync(destination, buffer.data, buffer.size, s.stream));
      else
#endif
        std::memcpy(destination, reinterpret_cast<const void *>(buffer.data), buffer.size);
      destination += buffer.size; slot.sizes.push_back(buffer.size);
    }
#ifdef NVUS_WITH_CUDA
    if (s.stream) cuda_check(cuStreamSynchronize(s.stream));
#endif
    { std::lock_guard<std::mutex> lock(s.mutex); ++s.submitted; s.staging_ns += ns(start); s.queued.push_back(index); }
    s.changed.notify_all();
  } catch (...) {
#ifdef NVUS_WITH_CUDA
    if (s.context) {
      bool synchronized = false;
      if (cuCtxPushCurrent(s.context->value) == CUDA_SUCCESS) {
        synchronized = cuStreamSynchronize(s.stream) == CUDA_SUCCESS;
        CUcontext previous; cuCtxPopCurrent(&previous);
      }
      if (!synchronized) {
        // A failed fence cannot release either side of a potentially active DMA.
        (void)new std::vector<Buffer>(observation.buffers);
        (void)new std::shared_ptr<void>(slot.memory);
      }
    }
#endif
    { std::lock_guard<std::mutex> lock(s.mutex); if (!s.failure) s.failure = std::current_exception(); }
    s.changed.notify_all(); throw;
  }
}
void RfRecorder::close() { impl_->close(); }
std::map<std::string, uint64_t> RfRecorder::statistics() const {
  auto &s = *impl_; std::lock_guard<std::mutex> lock(s.mutex);
  return {{"submitted", s.submitted}, {"written", s.written}, {"slot_capacity", s.slots.size()},
    {"peak_slots", s.peak}, {"bytes_written", s.written*s.frame_bytes}, {"producer_wait_ns", s.wait_ns},
    {"staging_ns", s.staging_ns}, {"worker_total_ns", s.writer_ns}, {"durable_elapsed_ns", s.elapsed_ns},
    {"checksum_ns", s.checksum_ns}, {"write_ns", s.write_ns}, {"sync_ns", s.sync_ns}};
}
}
