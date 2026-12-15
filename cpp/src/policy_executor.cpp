// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0
#include "nvus/policy.hpp"
#include "nvus/perf.hpp"
#include <algorithm>
#include <cstring>
#include <limits>

namespace nvus {
namespace {
bool same_angles(const std::vector<double> &a, const std::vector<double> &b) {
  // Preserve signed-zero sequence identity as well as physical delay values.
  return a.size() == b.size() &&
         (a.empty() || std::memcmp(a.data(), b.data(), a.size() * sizeof(double)) == 0);
}
bool same_physical_event(Event expected, Event actual) {
  if (expected.packet.size() > 9 && actual.packet.size() > 9) {
    expected.packet[8] = expected.packet[9] = 0;
    actual.packet[8] = actual.packet[9] = 0;
  }
  return expected.rx_side == actual.rx_side &&
         expected.samples == actual.samples &&
         expected.interval_ns == actual.interval_ns &&
         expected.packet == actual.packet;
}
} // namespace

struct PolicyExecutor::Batch {
  std::vector<TransmitEvent> events;
  std::shared_ptr<const PlaneWaveAction> shared_action;
  const PlaneWaveAction &action() const {
    return *shared_action;
  }
};
struct PolicyExecutor::Group {
  std::string label;
  uint64_t run_id = 0;
  std::vector<std::optional<TransmitObservation>> slots;
};

std::shared_ptr<PolicyExecutor::Batch>
PolicyExecutor::compile_next(const PolicyObservation &previous) {
  auto batch = std::make_shared<Batch>();
  {
    perf::Span span("plan", previous.next_event);
    batch->events = policy_->next(rollout_length_, previous);
  }
  if (batch->events.size() != rollout_length_)
    throw std::invalid_argument("Policy returned the wrong event count");
  std::vector<double> angles;
  for (const auto &event : batch->events) {
    if (!event.group_size || event.group_index >= event.group_size)
      throw std::invalid_argument("Policy returned invalid grouping");
    angles.push_back(event.angle_deg);
  }
  {
    perf::Span span("compile", previous.next_event);
    if (policy_batch_ && same_angles(angles, policy_batch_->action().angles_deg)) {
      batch->shared_action = policy_batch_->shared_action;
    } else {
      // Configuration is immutable for this executor. Only bit-identical angles
      // may reuse the action; older batches retain their original owner.
      batch->shared_action = std::make_shared<const PlaneWaveAction>(
          compile_plane_waves(angles, limits_.plane_wave_config));
    }
  }
  next_event_ += rollout_length_;
  return batch;
}

PolicyExecutor::PolicyExecutor(std::shared_ptr<Hardware> hardware,
                               std::shared_ptr<Policy> policy,
                               size_t rollout, PolicyLimits limits)
    : policy_(std::move(policy)), rollout_length_(rollout), limits_(limits) {
  const bool invalid_groups = limits.continuous ? limits.groups != 0
                                                 : !limits.groups || limits.groups > 1024;
  const bool invalid_duration = limits.continuous
                                    ? limits.max_duration_ms > 120000
                                    : !limits.max_duration_ms ||
                                          limits.max_duration_ms > 120000;
  if (!hardware || !policy_ || !rollout || rollout > 32 || invalid_groups ||
      invalid_duration || !limits.queue_capacity || limits.rollout_queue_capacity > 2)
    throw std::invalid_argument("Invalid policy executor configuration");
  if (limits_.frame_lookahead) {
    const auto fixed = std::dynamic_pointer_cast<Pw4cmPolicy>(policy_);
    if (!fixed || rollout != 32 || fixed->angles().size() != 32)
      throw std::invalid_argument("Frame lookahead requires a fixed 32-angle PW4cm policy");
  }
  policy_batch_ = compile_next({});
  batches_.push_back(policy_batch_);
  RunOptions options;
  options.adaptive = true;
  options.host_pacing = limits.host_pacing;
  // TODO: assumes 32 logical transmits per group (PW4cm); generalize for variable-angle policies.
  options.repetitions = limits.continuous
                            ? 0
                            : (limits.groups * 32 + rollout - 1) / rollout;
  options.max_events = limits.continuous
                           ? (limits.max_duration_ms
                                  ? 0
                                  : std::numeric_limits<uint64_t>::max())
                           : options.repetitions * rollout * 2;
  options.max_duration_ms = limits.max_duration_ms;
  // Keep the default aligned with the reconstruction-facing queue. A separately
  // advertised rollout bound can overlap its consumer wakeup, without silently
  // enlarging the ready-image queue or removing finite backpressure.
  options.queue_capacity = limits.rollout_queue_capacity
                              ? limits.rollout_queue_capacity : limits.queue_capacity;
  auto next_batch = [this](const Observation &raw) {
    PolicyObservation previous;
    previous.next_event = next_event_;
    if (policy_->needs_completed_feedback())
      previous.completed = observe(raw, *policy_batch_);
    auto batch = compile_next(previous);
    std::lock_guard<std::mutex> lock(batch_mutex_);
    batches_.push_back(batch);
    policy_batch_ = batch;
    return batch;
  };
  Run::SharedNativePolicy shared_policy;
  Run::PlannedNativePolicy planned_policy;
  if (limits_.frame_lookahead) {
    planned_policy = [this] {
      PolicyObservation previous;
      previous.next_event = next_event_;
      auto batch = compile_next(previous);
      std::lock_guard<std::mutex> lock(batch_mutex_);
      batches_.push_back(batch);
      policy_batch_ = batch;
      return std::shared_ptr<const PreparedSequence>(batch->shared_action,
                                                     &batch->shared_action->sequence);
    };
  } else {
    shared_policy = [next_batch](const Observation &raw) {
      auto batch = next_batch(raw);
      return std::shared_ptr<const PreparedSequence>(batch->shared_action,
                                                     &batch->shared_action->sequence);
    };
  }
  run_ = std::make_shared<Run>(std::move(hardware), policy_batch_->action().sequence,
                              options, Run::NativePolicy{}, std::move(shared_policy),
                              std::move(planned_policy));
}

PolicyExecutor::~PolicyExecutor() { stop(); wait(); }

std::vector<TransmitObservation>
PolicyExecutor::observe(const Observation &raw, const Batch &batch) const {
  perf::Span span("group.observe", raw.observation_id);
  const auto count = batch.events.size();
  if (!raw.complete || raw.events.size() != 2 * count ||
      raw.buffers.size() != 2 * count || raw.sequence_id != batch.action().sequence.id)
    throw std::runtime_error("Incomplete or misassociated transmit observation");
  std::vector<TransmitObservation> result(count);
  for (size_t i = 0; i < count; ++i) {
    result[i].transmit = batch.events[i];
    result[i].run_id = raw.run_id;
    result[i].physical_events = {batch.action().sequence.events[i],
                                 batch.action().sequence.events[i + count]};
    result[i].acquisitions = {raw.events[i], raw.events[i + count]};
    result[i].buffers = {raw.buffers[i], raw.buffers[i + count]};
  }
  return result;
}

void PolicyExecutor::start() {
  std::lock_guard<std::mutex> lock(mutex_);
  if (started_ || finished_ || stopping_)
    throw std::logic_error("Policy executor is single-use");
  started_ = true;
  deadline_ = limits_.max_duration_ms
                  ? Clock::now() +
                        std::chrono::milliseconds(limits_.max_duration_ms)
                  : Clock::time_point::max();
  try { worker_ = std::thread(&PolicyExecutor::execute, this); }
  catch (...) { started_ = false; throw; }
}

void PolicyExecutor::stop() noexcept {
  stopping_ = true;
  run_->request_stop();
  {
    std::lock_guard<std::mutex> lock(mutex_);
    if (!started_) finished_ = true;
  }
  cv_.notify_all();
}

bool PolicyExecutor::wait(int64_t timeout_ms) {
  std::unique_lock<std::mutex> lock(mutex_);
  if (!started_) return finished_;
  bool done = timeout_ms < 0
      ? (cv_.wait(lock, [&] { return finished_; }), true)
      : cv_.wait_for(lock, std::chrono::milliseconds(timeout_ms),
                     [&] { return finished_; });
  lock.unlock();
  if (done) {
    std::lock_guard<std::mutex> join(join_mutex_);
    if (worker_.joinable()) worker_.join();
  }
  return done;
}

std::optional<ObservationGroup> PolicyExecutor::next(int64_t timeout_ms) {
  perf::Span span("queue.groups.pop_wait");
  std::unique_lock<std::mutex> lock(mutex_);
  auto available = [&] { return !ready_.empty() || finished_; };
  if (timeout_ms < 0) cv_.wait(lock, available);
  else if (!cv_.wait_for(lock, std::chrono::milliseconds(timeout_ms), available)) return {};
  span.stop();
  if (ready_.empty()) return {};
  auto result = std::move(ready_.front());
  ready_.pop_front();
  cv_.notify_all();
  return result;
}

void PolicyExecutor::accept(TransmitObservation observation) {
  const auto event = observation.transmit;
  auto [position, inserted] = groups_.try_emplace(event.group_id);
  auto &group = position->second;
  if (inserted) {
    group.label = event.group_label;
    group.run_id = observation.run_id;
    group.slots.resize(event.group_size);
  }
  if (group.slots.size() != event.group_size || group.label != event.group_label ||
      group.run_id != observation.run_id || group.slots[event.group_index])
    throw std::runtime_error("Inconsistent observation group");
  group.slots[event.group_index] = std::move(observation);
  const bool complete = std::all_of(group.slots.begin(), group.slots.end(),
                                    [](const auto &slot) { return bool(slot); });
  if (complete) {
    auto finished = std::move(group);
    groups_.erase(position);
    publish(std::move(finished));
  }
}

void PolicyExecutor::publish(Group &&group) {
  perf::Span assemble("group.assemble");
  std::vector<double> angles;
  for (const auto &slot : group.slots) angles.push_back(slot->transmit.angle_deg);
  ObservationGroup output;
  if (group_action_cache_ &&
      same_angles(angles, group_action_cache_->angles_deg))
    output.action = *group_action_cache_;
  else {
    output.action = compile_plane_waves(angles, limits_.plane_wave_config);
    group_action_cache_ = output.action;
  }
  output.label = std::move(group.label);
  output.observation.run_id = group.run_id;
  output.observation.sequence_id = output.action.sequence.id;
  output.observation.config_id = output.action.sequence.config_id;
  output.observation.complete = true;
  for (auto &slot : group.slots) output.transmits.push_back(std::move(*slot));
  for (size_t side = 0; side < 2; ++side)
    for (size_t index = 0; index < output.transmits.size(); ++index) {
      auto &transmit = output.transmits[index];
      const auto &expected = output.action.sequence.events[
          index + side * output.transmits.size()];
      if (!same_physical_event(expected, transmit.physical_events[side]))
        throw std::runtime_error("RF geometry differs from executed transmit packet");
      auto record = transmit.acquisitions[side];
      record.event_id = index + side * output.transmits.size();
      output.observation.events.push_back(std::move(record));
      output.observation.buffers.push_back(transmit.buffers[side]);
    }
  assemble.stop();
  perf::Span queue_wait("queue.groups.push_wait");
  std::unique_lock<std::mutex> lock(mutex_);
  auto writable = [&] {
    return stopping_ || ready_.size() < limits_.queue_capacity;
  };
  if (!cv_.wait_until(lock, deadline_, writable)) {
    if (!limits_.continuous)
      throw std::runtime_error("Observation consumer exceeded the run deadline");
    // Run stops acquisition independently. Drain completed frames without
    // expanding the queue or waiting forever for an absent consumer.
    if (!cv_.wait_for(lock, std::chrono::seconds(5), writable))
      throw std::runtime_error("Observation consumer stalled during frame drain");
  }
  queue_wait.stop();
  if (stopping_)
    return;
  output.observation.observation_id = ++published_;
  output.observation.boundary = published_;
  ready_.push_back(std::move(output));
  cv_.notify_all();
}

Status PolicyExecutor::status() const {
  auto result = run_->status();
  std::lock_guard<std::mutex> lock(mutex_);
  result.completed_groups = published_;
  result.boundary = published_;
  result.queued_observations = ready_.size();
  if (!error_.empty()) {
    result.state = State::Fault;
    result.completion = Completion::Error;
    result.error = error_ + (result.error.empty() ? "" : "; " + result.error);
  }
  return result;
}

void PolicyExecutor::execute() noexcept {
  std::string failure;
  try {
    if (!stopping_) run_->start();
    while (auto raw = run_->next()) {
      std::shared_ptr<Batch> batch;
      {
        std::lock_guard<std::mutex> lock(batch_mutex_);
        if (batches_.empty()) throw std::logic_error("Missing batch metadata");
        batch = std::move(batches_.front());
        batches_.pop_front();
      }
      for (auto &observation : observe(*raw, *batch)) accept(std::move(observation));
    }
  } catch (const std::exception &error) {
    if (!stopping_) failure = error.what();
    run_->request_stop();
  } catch (...) {
    if (!stopping_) failure = "Unknown C++ policy failure";
    run_->request_stop();
  }
  run_->wait();
  {
    std::lock_guard<std::mutex> lock(mutex_);
    error_ = std::move(failure);
    finished_ = true;
  }
  cv_.notify_all();
}
} // namespace nvus
