// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0
#include "nvus/perf.hpp"
#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <limits>
#include <map>
#include <mutex>
#include <stdexcept>
#include <thread>
#include <utility>
#include <vector>
#ifdef NVUS_WITH_CUDA
#include <cuda.h>
#endif

namespace nvus::perf {
namespace {
using Clock = std::chrono::steady_clock;
constexpr size_t gpu_capacity = 256;
constexpr size_t block_capacity = 256;
enum class Domain { Cpu, Gpu };
const char *name(Domain domain) { return domain == Domain::Cpu ? "cpu" : "gpu"; }
struct Sample {
  char block[96]{};
  Domain domain = Domain::Cpu;
  uint64_t correlation = 0, start_ns = 0, duration_ns = 0;
};
bool label(char (&target)[96], const char *source) noexcept {
  if (!source || !*source)
    return false;
  size_t i = 0;
  for (; source[i] && i < sizeof(target) - 1; ++i) {
    const char c = source[i];
    if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
          (c >= '0' && c <= '9') || c == '_' || c == '.' || c == '/' ||
          c == ':' || c == '-'))
      return false;
    target[i] = c;
  }
  target[i] = '\0';
  return source[i] == '\0';
}
struct Stats {
  uint64_t count = 0, warmup_count = 0, min = UINT64_MAX, max = 0;
  long double mean = 0, m2 = 0;
  void add(uint64_t duration) {
    ++count;
    min = std::min(min, duration);
    max = std::max(max, duration);
    const long double delta = duration - mean;
    mean += delta / count;
    m2 += delta * (duration - mean);
  }
};
std::shared_ptr<Session> active;
std::atomic<bool> active_hint{false};
std::mutex lifecycle;
#ifdef NVUS_WITH_CUDA
void check(CUresult result, const char *operation) {
  if (result == CUDA_SUCCESS)
    return;
  const char *message = nullptr;
  cuGetErrorString(result, &message);
  throw std::runtime_error(std::string(operation) + ": " +
                           (message ? message : "CUDA error"));
}
enum SlotState { Free, Recording, Pending, Abandoned };
struct Slot {
  std::atomic<int> state{Free};
  CUevent begin = nullptr, end = nullptr;
  Sample sample;
};
#endif
} // namespace

class Session {
public:
  Session(const std::string &directory, const std::string &metadata,
          double warmup, size_t capacity, int gpu_device)
      : directory_(directory), warmup_(warmup) {
    if (directory.empty() || capacity == 0 || capacity > 1000000 ||
        !std::isfinite(warmup) || warmup < 0 || warmup > 86400)
      throw std::invalid_argument("invalid performance recorder configuration");
    queue_.resize(capacity);
    batch_.resize(capacity);
    if (!std::filesystem::create_directories(directory_))
      throw std::runtime_error("performance output directory already exists: " +
                               directory);
    std::ofstream info(directory_ / "metadata.json");
    info.exceptions(std::ios::failbit | std::ios::badbit);
    info << metadata << '\n';
    info.close();
    csv_.exceptions(std::ios::failbit | std::ios::badbit);
    csv_.open(directory_ / "samples.csv");
    csv_ << "block,domain,correlation,start_ns,duration_ns\n";
    csv_.flush();
    // A file exists even if startup or the process fails before graceful close.
    summary(false);
    try {
#ifdef NVUS_WITH_CUDA
      if (gpu_device >= 0) {
        check(cuInit(0), "initialize performance CUDA events");
        check(cuDeviceGet(&device_, gpu_device), "performance GPU device");
        check(cuDevicePrimaryCtxRetain(&context_, device_),
              "retain performance CUDA context");
        check(cuCtxPushCurrent(context_), "enter performance CUDA context");
        try {
          for (auto &slot : slots_) {
            check(cuEventCreate(&slot.begin, CU_EVENT_DEFAULT), "create begin event");
            check(cuEventCreate(&slot.end, CU_EVENT_DEFAULT), "create end event");
          }
        } catch (...) {
          CUcontext previous;
          cuCtxPopCurrent(&previous);
          throw;
        }
        CUcontext previous;
        check(cuCtxPopCurrent(&previous), "leave performance CUDA context");
      }
#else
      if (gpu_device >= 0)
        throw std::runtime_error("GPU profiling requires NVUS_WITH_CUDA");
#endif
      epoch_ = Clock::now();
      worker_ = std::thread([this] { run(); });
    } catch (...) {
      release_gpu();
      throw;
    }
  }
  ~Session() noexcept {
    close();
    release_gpu();
  }
  uint64_t now() const noexcept {
    return std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now() - epoch_)
        .count();
  }
  bool begin() noexcept {
    outstanding_.fetch_add(1, std::memory_order_acq_rel);
    if (accepting_.load(std::memory_order_acquire))
      return true;
    outstanding_.fetch_sub(1, std::memory_order_release);
    return false;
  }
  void finish() noexcept {
    outstanding_.fetch_sub(1, std::memory_order_release);
    wake_.notify_one();
  }
  void drop(Domain domain) noexcept {
    (domain == Domain::Cpu ? dropped_cpu_ : dropped_gpu_).fetch_add(
        1, std::memory_order_relaxed);
  }
  void record(const char *block, uint64_t correlation, uint64_t start) noexcept {
    Sample sample;
    std::memcpy(sample.block, block, sizeof(sample.block));
    sample.correlation = correlation;
    sample.start_ns = start;
    sample.duration_ns = now() - start;
    // Only fixed-size copies / buffer swaps run under this mutex. Disk I/O and
    // CUDA polling never hold it; producers never wait for queue space.
    try {
      std::unique_lock<std::mutex> lock(queue_mutex_);
      if (closed_.load(std::memory_order_acquire) || size_ == queue_.size()) {
        drop(Domain::Cpu);
        return;
      }
      queue_[size_] = sample;
      ++size_;
      lock.unlock();
      wake_.notify_one();
    } catch (...) {
      drop(Domain::Cpu);
    }
  }
  int gpu_begin(const char *block, uintptr_t stream, uint64_t correlation,
                uint64_t start) noexcept {
#ifdef NVUS_WITH_CUDA
    CUcontext current = nullptr;
    if (!context_ || cuCtxGetCurrent(&current) != CUDA_SUCCESS || current != context_) {
      gpu_error(CUDA_ERROR_INVALID_CONTEXT);
      return -1;
    }
    const auto first = cursor_.fetch_add(1, std::memory_order_relaxed);
    for (size_t i = 0; i < slots_.size(); ++i) {
      const auto index = (first + i) % slots_.size();
      auto &slot = slots_[index];
      int free = Free;
      if (!slot.state.compare_exchange_strong(free, Recording,
                                             std::memory_order_acq_rel))
        continue;
      std::memcpy(slot.sample.block, block, sizeof(slot.sample.block));
      slot.sample.domain = Domain::Gpu;
      slot.sample.correlation = correlation;
      slot.sample.start_ns = start;
      const auto result = cuEventRecord(slot.begin, reinterpret_cast<CUstream>(stream));
      if (result == CUDA_SUCCESS)
        return static_cast<int>(index);
      gpu_error(result);
      slot.state.store(Abandoned, std::memory_order_release);
      return -1;
    }
    drop(Domain::Gpu);
#else
    (void)block; (void)stream; (void)correlation; (void)start;
    gpu_errors_.fetch_add(1, std::memory_order_relaxed);
    cuda_error_.store(-1, std::memory_order_relaxed);
#endif
    return -1;
  }
  void gpu_end(int index, uintptr_t stream) noexcept {
#ifdef NVUS_WITH_CUDA
    auto &slot = slots_[static_cast<size_t>(index)];
    CUcontext current = nullptr;
    CUresult result = cuCtxGetCurrent(&current);
    if (result == CUDA_SUCCESS && current != context_)
      result = CUDA_ERROR_INVALID_CONTEXT;
    if (result == CUDA_SUCCESS && !closed_.load(std::memory_order_acquire))
      result = cuEventRecord(slot.end, reinterpret_cast<CUstream>(stream));
    else if (result == CUDA_SUCCESS)
      result = CUDA_ERROR_NOT_READY;
    if (result == CUDA_SUCCESS)
      slot.state.store(Pending, std::memory_order_release);
    else {
      gpu_error(result);
      slot.state.store(Abandoned, std::memory_order_release);
    }
#else
    (void)index; (void)stream;
#endif
  }
  void close() noexcept {
    accepting_.store(false, std::memory_order_release);
    closing_.store(true, std::memory_order_release);
    wake_.notify_one();
    if (worker_.joinable())
      worker_.join();
  }
  void result() const {
    if (!failure_.empty())
      throw std::runtime_error("performance recorder: " + failure_);
    if (timed_out_)
      throw std::runtime_error("performance recorder: outstanding spans/GPU work timed out");
    if (gpu_errors_.load())
      throw std::runtime_error("performance recorder: CUDA timing failed (error " +
                               std::to_string(cuda_error_.load()) + ")");
    if (dropped_cpu_.load() || dropped_gpu_.load())
      throw std::runtime_error("performance recorder: timing samples dropped; see summary.json");
  }

private:
  void consume(const Sample &sample) {
    const auto key = std::make_pair(std::string(sample.block), sample.domain);
    auto found = stats_.find(key);
    if (found == stats_.end()) {
      if (stats_.size() == block_capacity) {
        drop(sample.domain);
        return;
      }
      found = stats_.emplace(key, Stats{}).first;
    }
    csv_ << sample.block << ',' << name(sample.domain) << ',' << sample.correlation
         << ',' << sample.start_ns << ',' << sample.duration_ns << '\n';
    auto &stats = found->second;
    if (static_cast<long double>(sample.start_ns) < warmup_ * 1e9L) {
      ++stats.warmup_count;
      ++warmup_count_;
    } else {
      stats.add(sample.duration_ns);
      ++retained_count_;
    }
  }
  void drain_cpu() {
    size_t count;
    {
      std::lock_guard<std::mutex> lock(queue_mutex_);
      count = size_;
      queue_.swap(batch_);
      size_ = 0;
    }
    for (size_t i = 0; i < count; ++i)
      consume(batch_[i]);
  }
  bool drain_gpu() {
    bool pending = false;
#ifdef NVUS_WITH_CUDA
    for (auto &slot : slots_) {
      if (slot.state.load(std::memory_order_acquire) != Pending)
        continue;
      const auto result = cuEventQuery(slot.end);
      if (result == CUDA_ERROR_NOT_READY) {
        pending = true;
        continue;
      }
      float milliseconds = 0;
      const auto elapsed = result == CUDA_SUCCESS
                               ? cuEventElapsedTime(&milliseconds, slot.begin, slot.end)
                               : result;
      if (elapsed != CUDA_SUCCESS || !std::isfinite(milliseconds) || milliseconds < 0 ||
          static_cast<long double>(milliseconds) * 1e6L >
              std::numeric_limits<uint64_t>::max()) {
        gpu_error(elapsed == CUDA_SUCCESS ? CUDA_ERROR_INVALID_VALUE : elapsed);
        slot.state.store(Abandoned, std::memory_order_release);
        continue;
      }
      slot.sample.duration_ns = static_cast<uint64_t>(milliseconds * 1e6);
      consume(slot.sample);
      slot.state.store(Free, std::memory_order_release);
    }
#endif
    return pending;
  }
  void run() noexcept {
    bool entered = false;
    try {
#ifdef NVUS_WITH_CUDA
      if (context_) {
        check(cuCtxPushCurrent(context_), "enter performance writer CUDA context");
        entered = true;
      }
#endif
      auto last_flush = Clock::now();
      auto deadline = Clock::time_point::max();
      for (;;) {
        drain_cpu();
        const bool pending = drain_gpu();
        const auto now = Clock::now();
        if (now - last_flush >= std::chrono::seconds(1)) {
          csv_.flush();
          last_flush = now;
        }
        if (closing_.load(std::memory_order_acquire)) {
          if (deadline == Clock::time_point::max())
            deadline = now + std::chrono::seconds(10);
          if (outstanding_.load(std::memory_order_acquire) == 0 && !pending) {
            // A producer may have queued its final sample after drain_cpu().
            drain_cpu();
            if (!drain_gpu())
              break;
          }
          if (now >= deadline) {
            timed_out_ = true;
            break;
          }
        }
        std::unique_lock<std::mutex> lock(queue_mutex_);
        if (!size_)
          wake_.wait_for(lock, std::chrono::milliseconds(2));
      }
      closed_.store(true, std::memory_order_release);
      csv_.flush();
      csv_.close();
    } catch (const std::exception &error) {
      failure_ = error.what();
      accepting_.store(false, std::memory_order_release);
      closed_.store(true, std::memory_order_release);
    } catch (...) {
      failure_ = "unknown writer failure";
      accepting_.store(false, std::memory_order_release);
      closed_.store(true, std::memory_order_release);
    }
#ifdef NVUS_WITH_CUDA
    if (entered) {
      CUcontext previous;
      const auto result = cuCtxPopCurrent(&previous);
      if (result != CUDA_SUCCESS)
        gpu_error(result);
    }
#else
    (void)entered;
#endif
    try {
      summary(failure_.empty() && !timed_out_ && !gpu_errors_.load() &&
              !dropped_cpu_.load() && !dropped_gpu_.load());
    } catch (const std::exception &error) {
      failure_ = error.what();
    } catch (...) {
      failure_ = "unable to write summary";
    }
  }
  void summary(bool complete) {
    std::ofstream output(directory_ / "summary.json");
    output.exceptions(std::ios::failbit | std::ios::badbit);
    output << std::setprecision(17)
           << "{\n  \"schema\": \"nvus.perf.v1\",\n  \"complete\": "
           << (complete ? "true" : "false")
           << ",\n  \"warmup_seconds\": " << warmup_
           << ",\n  \"retained_count\": " << retained_count_
           << ",\n  \"warmup_count\": " << warmup_count_
           << ",\n  \"dropped_cpu\": " << dropped_cpu_.load()
           << ",\n  \"dropped_gpu\": " << dropped_gpu_.load()
           << ",\n  \"gpu_errors\": " << gpu_errors_.load()
           << ",\n  \"cpu_queue_capacity\": " << queue_.size()
           << ",\n  \"gpu_slot_capacity\": " << gpu_capacity
           << ",\n  \"block_capacity\": " << block_capacity
           << ",\n  \"cuda_error_code\": " << cuda_error_.load()
           << ",\n  \"writer_error\": " << (failure_.empty() ? "false" : "true")
           << ",\n  \"timed_out\": " << (timed_out_ ? "true" : "false")
           << ",\n  \"gpu_start_clock\": \"host span begin; duration uses CUDA events\","
           << "\n  \"blocks\": [";
    bool first = true;
    for (const auto &[key, stats] : stats_) {
      const auto stddev = stats.count > 1
          ? std::sqrt(std::max(0.0L, stats.m2 / (stats.count - 1))) : 0.0L;
      output << (first ? "\n" : ",\n") << "    {\"block\": \"" << key.first
             << "\", \"domain\": \"" << name(key.second) << "\", \"count\": "
             << stats.count << ", \"warmup_count\": " << stats.warmup_count
             << ", \"min_ns\": " << (stats.count ? stats.min : 0)
             << ", \"max_ns\": " << stats.max << ", \"mean_ns\": " << stats.mean
             << ", \"stddev_ns\": " << stddev << '}';
      first = false;
    }
    output << "\n  ]\n}\n";
    output.close();
  }
#ifdef NVUS_WITH_CUDA
  void gpu_error(CUresult result) noexcept {
    gpu_errors_.fetch_add(1, std::memory_order_relaxed);
    int expected = 0;
    cuda_error_.compare_exchange_strong(expected, static_cast<int>(result));
  }
#endif
  void release_gpu() noexcept {
#ifdef NVUS_WITH_CUDA
    if (!context_)
      return;
    // A timeout/error cannot prove recorded events or producers are finished.
    // Retain these handles/context until process exit rather than block shutdown.
    if (timed_out_ || gpu_errors_.load() || outstanding_.load() || !failure_.empty())
      return;
    if (cuCtxPushCurrent(context_) != CUDA_SUCCESS)
      return;
    for (auto &slot : slots_) {
      if (slot.begin)
        cuEventDestroy(slot.begin);
      if (slot.end)
        cuEventDestroy(slot.end);
    }
    CUcontext previous;
    cuCtxPopCurrent(&previous);
    cuDevicePrimaryCtxRelease(device_);
    context_ = nullptr;
#endif
  }
  std::filesystem::path directory_;
  double warmup_;
  Clock::time_point epoch_;
  std::vector<Sample> queue_, batch_;
  size_t size_ = 0;
  std::mutex queue_mutex_;
  std::condition_variable wake_;
  std::thread worker_;
  std::atomic<bool> accepting_{true}, closing_{false}, closed_{false};
  std::atomic<uint64_t> outstanding_{0}, dropped_cpu_{0}, dropped_gpu_{0}, gpu_errors_{0};
  std::atomic<int> cuda_error_{0};
  std::ofstream csv_;
  std::map<std::pair<std::string, Domain>, Stats> stats_;
  uint64_t retained_count_ = 0, warmup_count_ = 0;
  bool timed_out_ = false;
  std::string failure_;
#ifdef NVUS_WITH_CUDA
  CUdevice device_ = 0;
  CUcontext context_ = nullptr;
  std::array<Slot, gpu_capacity> slots_;
  std::atomic<size_t> cursor_{0};
#endif
};

void start(const std::string &directory, const std::string &metadata_json,
           double warmup_seconds, size_t capacity, int gpu_device) {
  std::lock_guard<std::mutex> lock(lifecycle);
  if (std::atomic_load(&active))
    throw std::runtime_error("performance recording is already active");
  auto session = std::make_shared<Session>(directory, metadata_json, warmup_seconds,
                                          capacity, gpu_device);
  std::atomic_store(&active, std::move(session));
  active_hint.store(true, std::memory_order_release);
}
void stop() {
  std::lock_guard<std::mutex> lock(lifecycle);
  active_hint.store(false, std::memory_order_release);
  auto session = std::atomic_exchange(&active, std::shared_ptr<Session>{});
  if (session) {
    session->close();
    session->result();
  }
}
bool enabled() noexcept { return active_hint.load(std::memory_order_acquire); }

Span::Span(const char *block, uint64_t correlation) noexcept {
  if (!enabled())
    return;
  auto session = std::atomic_load(&active);
  if (!session || !session->begin())
    return;
  if (!label(block_, block)) {
    session->drop(Domain::Cpu);
    session->finish();
    return;
  }
  start_ns_ = session->now();
  correlation_ = correlation;
  session_ = std::move(session);
}
Span Span::gpu(const char *block, uintptr_t stream, uint64_t correlation) noexcept {
  Span span;
  if (!enabled())
    return span;
  auto session = std::atomic_load(&active);
  if (!session || !session->begin())
    return span;
  if (!label(span.block_, block)) {
    session->drop(Domain::Gpu);
    session->finish();
    return span;
  }
  span.start_ns_ = session->now();
  span.gpu_slot_ = session->gpu_begin(span.block_, stream, correlation, span.start_ns_);
  if (span.gpu_slot_ < 0) {
    session->finish();
    return span;
  }
  span.stream_ = stream;
  span.session_ = std::move(session);
  return span;
}
Span::~Span() noexcept { stop(); }
Span::Span(Span &&other) noexcept { *this = std::move(other); }
Span &Span::operator=(Span &&other) noexcept {
  if (this != &other) {
    stop();
    session_ = std::move(other.session_);
    std::memcpy(block_, other.block_, sizeof(block_));
    correlation_ = other.correlation_;
    start_ns_ = other.start_ns_;
    stream_ = other.stream_;
    gpu_slot_ = other.gpu_slot_;
  }
  return *this;
}
void Span::stop() noexcept {
  if (!session_)
    return;
  if (gpu_slot_ >= 0)
    session_->gpu_end(gpu_slot_, stream_);
  else
    session_->record(block_, correlation_, start_ns_);
  session_->finish();
  session_.reset();
}
} // namespace nvus::perf
