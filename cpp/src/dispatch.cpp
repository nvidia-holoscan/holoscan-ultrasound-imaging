// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0
#include "nvus/dispatch.hpp"
#include "nvus/thread_affinity.hpp"
#include "nvus/timing.hpp"
#include <exception>
#include <holoscan/core/compile.hpp>
#include <holoscan/core/diagnostic.hpp>
#include <holoscan/core/execution_context.hpp>
#include <holoscan/core/graph.hpp>
#include <holoscan/core/lifecycle.hpp>
#include <holoscan/core/operator.hpp>
#include <holoscan/core/operator_spec.hpp>
#include <holoscan/core/readiness_source.hpp>
#include <holoscan/core/run.hpp>
#include <holoscan/time/realtime_clock.hpp>

namespace nvus {
namespace {
struct DispatchState {
  std::function<bool()> step;
  std::mutex mutex;
  holoscan::NotificationSender sender;
  bool armed = false;
  std::exception_ptr failure;
};

class RolloutSource final : public holoscan::Operator<> {
public:
  explicit RolloutSource(std::shared_ptr<DispatchState> state)
      : state_(std::move(state)) {}
  void setup(holoscan::OperatorSpec &spec) override {
    // A witness retains its credit until callback retirement, so posting the
    // next activation from compute requires a second credit.
    spec.notification_source(source_, "rollout").capacity(2)
        .sender_reference_capacity(1);
    spec.lifecycle().stage(holoscan::LifecycleStage::kArm, &RolloutSource::arm);
  }
  holoscan::Contract contract() const override {
    holoscan::Contract result;
    result.trigger(holoscan::OnNotified{.event = source_});
    return result;
  }
  holoscan::expected<void, holoscan::Error>
  compute(holoscan::ExecutionContext &context) override {
    try {
      if (previous_finish_ != Clock::time_point{}) timing_.add(0, previous_finish_);
      if (!pinned_) {
        pin_thread_from_environment("NVUS_ACQUIRE_CPU");
        pinned_ = true;
      }
      if (!state_->step()) {
        context.request_completion();
        return {};
      }
      auto posted = state_->sender.post();
      previous_finish_ = timing_.now();
      return posted;
    } catch (...) {
      state_->failure = std::current_exception();
      context.request_completion();
      return {};
    }
  }
private:
  holoscan::LifecycleStatus arm(holoscan::LifecycleContext &context) noexcept {
    auto sender = context.notification_sender(source_);
    if (!sender) return holoscan::LifecycleStatus::kFatalFailure;
    std::lock_guard<std::mutex> lock(state_->mutex);
    state_->sender = std::move(*sender);
    state_->armed = true;
    return holoscan::LifecycleStatus::kOk;
  }
  std::shared_ptr<DispatchState> state_;
  holoscan::NotificationSource source_;
  bool pinned_ = false;
  StageTiming<1> timing_{{"dispatch_gap"}};
  Clock::time_point previous_finish_{};
};
} // namespace

void dispatch_rollouts(const std::function<bool()> &step,
                    const std::atomic_bool &stopped, Clock::time_point deadline) {
  auto state = std::make_shared<DispatchState>();
  state->step = step;
  holoscan::Graph graph{"nvus-rollouts"};
  graph.op<RolloutSource>("acquire", state);
  graph.set_default_clock(graph.add_clock<holoscan::RealtimeClock>("host"));
  const auto plan = holoscan::compile(graph);
  if (!plan.ok()) throw DispatchError("HSDK 5 rejected rollout plan: " + std::string(plan.json()));
  auto session = holoscan::run_async(plan);
  bool seeded = false;
  while (!seeded && !session.wait_for(std::chrono::milliseconds(1))) {
    if (stopped || Clock::now() >= deadline) {
      session.request_stop();
      break;
    }
    std::lock_guard<std::mutex> lock(state->mutex);
    if (state->armed) {
      const auto posted = state->sender.post();
      if (posted) seeded = true;
      else if (posted.error().code != holoscan::ErrorCode::kNotReady)
        throw DispatchError("HSDK 5 could not seed rollout source");
    }
  }
  session.wait();
  if (session.termination() == holoscan::RunTermination::kFailed) {
    std::string message = "HSDK 5 rollout execution failed";
    for (const auto &diagnostic : session.diagnostics())
      message += "; " + diagnostic.token;
    throw DispatchError(message);
  }
  if (state->failure) std::rethrow_exception(state->failure);
  // Keep the common Run path responsible for deadline classification.
  if (!stopped && Clock::now() >= deadline) step();
}
} // namespace nvus
