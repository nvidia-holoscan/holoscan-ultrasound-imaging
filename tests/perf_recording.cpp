// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0
// Runnable offline acquisition + recording example; never opens ultrasound hardware.
#include "nvus/perf.hpp"
#include "nvus/policy.hpp"
#include "native_simulated_transport.hpp"
#include <algorithm>
#include <filesystem>
#include <fstream>
#include <future>
#include <iostream>
#include <sstream>
#ifdef NVUS_WITH_CUDA
#include <cuda.h>
#endif
#ifdef __linux__
#include <csignal>
#include <sys/resource.h>
#endif

namespace {
void require(bool condition, const char *message) {
  if (!condition) throw std::runtime_error(message);
}

void acquire(std::shared_ptr<nvus::Hardware> hardware) {
  std::vector<double> angles(32);
  for (size_t index = 0; index < angles.size(); ++index) angles[index] = -7.75 + .5 * index;
  auto policy = std::make_shared<nvus::Pw4cmPolicy>(angles);
  nvus::PolicyLimits limits;
  limits.groups = 2;
  limits.max_duration_ms = 10000;
  limits.host_pacing = false;
  nvus::PolicyExecutor executor(std::move(hardware), policy, 32, limits);
  executor.start();
  uint64_t groups = 0;
  while (auto group = executor.next()) {
    nvus::perf::Span span("check.consume", groups);
    require(group->observation.complete && group->observation.buffers.size() == 64,
            "Incomplete simulated observation");
    for (const auto &buffer : group->observation.buffers)
      require(!buffer.copy_host().empty(), "Missing simulated RF buffer");
    ++groups;
  }
  require(executor.wait(), "Executor did not finish");
  const auto status = executor.status();
  require(groups == 2 && status.received_events == 128 && status.state == nvus::State::Idle &&
              status.completion == nvus::Completion::Repetitions && status.cleanup_error.empty(),
          "Simulated policy execution/restoration failed");
}

#ifdef NVUS_WITH_CUDA
void cuda_check(CUresult result) {
  if (result == CUDA_SUCCESS) return;
  const char *message = nullptr;
  cuGetErrorString(result, &message);
  throw std::runtime_error(message ? message : "CUDA failure");
}

struct Gpu {
  CUdevice device = 0;
  CUcontext context = nullptr;
  CUstream stream = nullptr;
  CUdeviceptr data = 0;
  static constexpr size_t bytes = 4 * 1024 * 1024;
  Gpu() {
    try {
      cuda_check(cuInit(0));
      cuda_check(cuDeviceGet(&device, 0));
      cuda_check(cuDevicePrimaryCtxRetain(&context, device));
      cuda_check(cuCtxSetCurrent(context));
      cuda_check(cuStreamCreate(&stream, CU_STREAM_NON_BLOCKING));
      cuda_check(cuMemAlloc(&data, bytes));
    } catch (...) {
      release();
      throw;
    }
  }
  ~Gpu() { release(); }
  void release() noexcept {
    if (stream) cuStreamSynchronize(stream);
    if (data) cuMemFree(data);
    if (stream) cuStreamDestroy(stream);
    if (context) cuDevicePrimaryCtxRelease(device);
  }
  void run() {
    for (uint64_t iteration = 0; iteration < 16; ++iteration) {
      nvus::perf::Span launch("check.gpu_launch", iteration);
      auto span = nvus::perf::Span::gpu("check.memset", reinterpret_cast<uintptr_t>(stream), iteration);
      for (size_t repeat = 0; repeat < 16; ++repeat)
        cuda_check(cuMemsetD8Async(data, 0x5a, bytes, stream));
    }
    cuda_check(cuStreamSynchronize(stream));
    std::vector<uint8_t> actual(bytes);
    cuda_check(cuMemcpyDtoH(actual.data(), data, bytes));
    require(std::all_of(actual.begin(), actual.end(), [](uint8_t value) { return value == 0x5a; }),
            "Asynchronous CUDA output checksum mismatch");
  }
};
#endif

void verify_csv(const std::string &directory, bool gpu) {
  std::ifstream stream(directory + "/samples.csv");
  require(bool(stream), "Missing streamed samples");
  std::string line;
  std::getline(stream, line);
  require(line == "block,domain,correlation,start_ns,duration_ns", "Unexpected CSV columns");
  size_t producer_count = 0, consumer_count = 0, gpu_count = 0, drain_count = 0, gpu_drain_count = 0;
  while (std::getline(stream, line)) {
    std::istringstream row(line);
    std::string block, domain, correlation, start, duration;
    require(bool(std::getline(row, block, ',') && std::getline(row, domain, ',') &&
                 std::getline(row, correlation, ',') && std::getline(row, start, ',') &&
                 std::getline(row, duration)), "Incomplete streamed CSV row");
    if (block == "check.producer") ++producer_count;
    if (block == "check.consume") ++consumer_count;
    if (block == "check.close_overlap") ++drain_count;
    if (block == "check.gpu_close_overlap") ++gpu_drain_count;
    if (block == "check.memset") {
      require(domain == "gpu" && std::stoull(duration) > 0, "Invalid GPU event interval");
      ++gpu_count;
    }
  }
  require(producer_count == 512 && consumer_count == 4, "CPU recording lost samples");
  require(drain_count == 1, "Recorder did not drain an outstanding CPU span on close");
  require(gpu_count == (gpu ? 16u : 0u), "GPU recording lost samples");
  require(gpu_drain_count == (gpu ? 1u : 0u), "Recorder did not drain an outstanding GPU span on close");
}

#ifdef __linux__
// Only this offline process is limited; no production recorder fault hooks.
struct FileLimit {
  rlimit original{};
  void (*handler)(int) = SIG_DFL;
  explicit FileLimit(bool enabled) {
    if (!enabled) return;
    require(getrlimit(RLIMIT_FSIZE, &original) == 0, "Cannot read file size limit");
    handler = std::signal(SIGXFSZ, SIG_IGN);
    auto limit = original;
    limit.rlim_cur = 4096;
    if (setrlimit(RLIMIT_FSIZE, &limit) != 0) {
      std::signal(SIGXFSZ, handler);
      throw std::runtime_error("Cannot set file size limit");
    }
    active = true;
  }
  ~FileLimit() {
    if (active) {
      setrlimit(RLIMIT_FSIZE, &original);
      std::signal(SIGXFSZ, handler);
    }
  }
  bool active = false;
};
#endif

int run(int argc, char **argv) {
  if (argc < 3 || std::string(argv[1]) != "--output")
    throw std::invalid_argument("Usage: perf_recording --output NEW_DIRECTORY [--gpu|--overflow|--io-failure]");
  const std::string directory = argv[2];
  const std::string mode = argc == 4 ? argv[3] : "";
  require(argc <= 4 && (mode.empty() || mode == "--gpu" || mode == "--overflow" || mode == "--io-failure"),
          "Unknown recording check option");
  const bool gpu = mode == "--gpu", overflow = mode == "--overflow", io_failure = mode == "--io-failure";
#ifdef NVUS_WITH_CUDA
  std::unique_ptr<Gpu> device = gpu ? std::make_unique<Gpu>() : nullptr;
#else
  require(!gpu, "Rebuild with NVUS_WITH_CUDA=ON for the GPU check");
#endif
#ifdef __linux__
  FileLimit limit(io_failure);
#else
  require(!io_failure, "The disk-failure check requires Linux");
#endif
  const auto metadata = std::string(R"({"schema":"nvus.perf.v1","workload":{"kind":"offline-check","gpu":)") +
      (gpu ? "true" : "false") + R"(},"environment":{"fixture":"perf_recording"},"warmup_seconds":0})";
  nvus::perf::start(directory, metadata, 0, overflow ? 2 : 8192, gpu ? 0 : -1);
  require(nvus::perf::enabled(), "Recorder not enabled");
  if (overflow || io_failure) {
    for (uint64_t index = 0; index < 100000; ++index) {
      nvus::perf::Span span("check.flood", index);
    }
    bool failed = false;
    try { nvus::perf::stop(); }
    catch (const std::exception &) { failed = true; }
    require(failed, "Recorder failed to report intentionally invalid recording");
    if (io_failure)
      require(std::filesystem::file_size(directory + "/samples.csv") == 4096,
              "Disk-failure check did not reach the file-size limit");
    std::cout << "PASS: " << mode << " rejected; no ultrasound hardware opened\n";
    return 0;
  }
  std::vector<std::thread> producers;
  try {
    for (uint64_t producer = 0; producer < 4; ++producer) {
      producers.emplace_back([producer] {
        for (uint64_t index = 0; index < 128; ++index) {
          {
            nvus::perf::Span span("check.producer", producer * 128 + index);
            std::this_thread::sleep_for(std::chrono::microseconds(50));
          }
        }
      });
    }
  } catch (...) {
    for (auto &producer : producers) producer.join();
    throw;
  }
  // Join before entering code that may throw, avoiding thread-destructor termination.
  for (auto &producer : producers) producer.join();
  acquire(std::make_shared<nvus::FakeHardware>());
  acquire(std::make_shared<nvus::HsbBackend>(std::make_shared<SimulatedTransport>()));
#ifdef NVUS_WITH_CUDA
  if (device) device->run();
  std::optional<nvus::perf::Span> pending_gpu;
  if (device) {
    pending_gpu.emplace(nvus::perf::Span::gpu("check.gpu_close_overlap",
                                             reinterpret_cast<uintptr_t>(device->stream)));
    cuda_check(cuMemsetD8Async(device->data, 0x5a, Gpu::bytes, device->stream));
  }
#endif
  std::promise<void> active;
  auto started = active.get_future();
  std::thread finishing([&] {
    nvus::perf::Span span("check.close_overlap");
    active.set_value();
    std::this_thread::sleep_for(std::chrono::milliseconds(20));
  });
  started.wait();
  try {
#ifdef NVUS_WITH_CUDA
    if (device) {
      auto closing = std::async(std::launch::async, [] { nvus::perf::stop(); });
      std::this_thread::sleep_for(std::chrono::milliseconds(20));
      pending_gpu->stop();
      closing.get();
    } else
#endif
      nvus::perf::stop();
  }
  catch (...) { finishing.join(); throw; }
  finishing.join();
  require(!nvus::perf::enabled(), "Recorder still enabled after stop");
  verify_csv(directory, gpu);
  std::cout << "PASS: concurrent CPU recording, native simulated acquisition"
            << (gpu ? ", asynchronous CUDA intervals and checksum" : "")
            << "; no ultrasound hardware opened\n";
  return 0;
}
} // namespace

int main(int argc, char **argv) {
  try { return run(argc, argv); }
  catch (const std::exception &error) {
    try { nvus::perf::stop(); } catch (...) {}
    std::cerr << error.what() << '\n';
    return 1;
  }
}
