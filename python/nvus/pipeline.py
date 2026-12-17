# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Resource bounds for the PW4cm HSDK pipeline.

At most seven retained 64-shot frames (448 slots): two raw rollouts, assembly,
ready queue, consumer, and two asynchronous GPU frames. The 1024-page receive
ring cannot wrap within a 32-copy fence batch plus two submitted TX updates.
HSDK owns intermediate tensors; RF has independent producer/consumer fences.
Changing these bounds requires saved-RF and live cadence checks.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class Pipeline:
    capture_samples: int = 3236
    rollout_length: int = 32
    queue_capacity: int = 1
    rf_pool_slots: int = 512
    rf_copy_batch: int = 32
    rollout_queue_capacity: int = 2


PW4CM = Pipeline()
