#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Summarize streamed block intervals; compare equivalent runs without launching hardware."""
import argparse
import csv
import json
import math
from pathlib import Path
import statistics


def percentile(ordered, fraction):
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def load(directory):
    metadata = json.loads((directory / "metadata.json").read_text())
    summary = json.loads((directory / "summary.json").read_text())
    if metadata.get("schema") != "nvus.perf.v1" or summary.get("schema") != "nvus.perf.v1":
        raise ValueError(f"{directory}: unsupported recording schema")
    if summary.get("complete") is not True or any(
        summary.get(field, -1) != 0 for field in ("dropped_cpu", "dropped_gpu", "gpu_errors")
    ):
        raise ValueError(f"{directory}: incomplete or dropped/error samples; do not use as a baseline")
    warmup = float(summary["warmup_seconds"])
    if not math.isfinite(warmup) or warmup < 0:
        raise ValueError(f"{directory}: invalid warm-up duration")
    samples = {}
    retained = excluded = 0
    with (directory / "samples.csv").open(newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != ["block", "domain", "correlation", "start_ns", "duration_ns"]:
            raise ValueError(f"{directory}: unexpected samples.csv columns")
        for line, row in enumerate(reader, 2):
            if None in row or any(value is None for value in row.values()):
                raise ValueError(f"{directory}: incomplete CSV row {line}")
            start, duration, correlation = (int(row[key]) for key in
                                             ("start_ns", "duration_ns", "correlation"))
            if min(start, duration, correlation) < 0 or not row["block"] or row["domain"] not in ("cpu", "gpu"):
                raise ValueError(f"{directory}: invalid sample on row {line}")
            if start < warmup * 1e9:
                excluded += 1
                continue
            retained += 1
            samples.setdefault((row["block"], row["domain"]), []).append(duration)
    if retained != summary["retained_count"] or excluded != summary["warmup_count"]:
        raise ValueError(f"{directory}: CSV counts disagree with summary; recording may be truncated")
    if not retained:
        raise ValueError(f"{directory}: no samples remain after warm-up; record for longer")
    blocks = []
    for (name, domain), values in sorted(samples.items()):
        ordered = sorted(values)
        blocks.append({"block": name, "domain": domain, "count": len(values),
                       "mean_ns": statistics.fmean(values),
                       "stddev_ns": statistics.stdev(values) if len(values) > 1 else 0,
                       "min_ns": ordered[0], "max_ns": ordered[-1],
                       **{f"p{int(fraction * 100)}_ns": percentile(ordered, fraction)
                          for fraction in (.5, .95, .99)}})
    run_file = directory / "run.json"
    run = json.loads(run_file.read_text()) if run_file.exists() else None
    if run is not None and run.get("complete") is not True:
        raise ValueError(f"{directory}: acquisition/restoration failed; do not use as a baseline")
    if run is None and metadata.get("workload", {}).get("kind") != "offline-check":
        raise ValueError(f"{directory}: missing run.json completion record")
    workload = metadata.get("workload", {})
    args = workload.get("args", {})
    result = (run or {}).get("result") or {}
    if (args.get("continuous") and args.get("max_seconds") and
            (result.get("completion") != "TimeLimit" or result.get("operator_stopped")
             or result.get("window_closed"))):
        raise ValueError(f"{directory}: timed run interrupted; do not use as a baseline")
    if workload.get("kind") == "pw4cm_live":
        if result.get("connection", {}).get("restoration", {}).get("restored") is not True:
            raise ValueError(f"{directory}: hardware restoration is not confirmed")
        frames = args.get("frame_limit", 0)
        if frames > 0 and (result.get("frames") != frames or result.get("completion") != "Repetitions"):
            raise ValueError(f"{directory}: finite live run did not complete its requested frame count")
    return {"directory": str(directory), "metadata": metadata, "run": run,
            "warmup_seconds": warmup, "warmup_count": excluded, "blocks": blocks}


def compare(candidate, baseline):
    for field in ("workload", "environment"):
        if field not in candidate["metadata"] or field not in baseline["metadata"]:
            raise ValueError(f"A/B comparison requires recorded {field} metadata")
        if candidate["metadata"][field] != baseline["metadata"][field]:
            raise ValueError(f"A/B comparison rejected: {field} differs (inspect metadata.json)")
    if candidate["warmup_seconds"] != baseline["warmup_seconds"]:
        raise ValueError("A/B comparison rejected: warm-up durations differ")
    if candidate["metadata"]["workload"].get("kind") == "pw4cm_live":
        identities = []
        for report in (candidate, baseline):
            if report["run"]["result"].get("display", {}).get("mimicknet_toggles", 0):
                raise ValueError("A/B comparison rejected: enhancement was toggled during the run")
            readback = report["run"]["result"].get("connection", {}).get("readback", {})
            if not readback.get("ibv_name") or not readback.get("fpga"):
                raise ValueError("A/B comparison requires observed NIC and FPGA identity")
            identities.append({key: readback[key] for key in ("ibv_name", "fpga")})
        if identities[0] != identities[1]:
            raise ValueError("A/B comparison rejected: observed NIC or FPGA identity differs")
    previous = {(item["block"], item["domain"]): item for item in baseline["blocks"]}
    for item in candidate["blocks"]:
        original = previous.pop((item["block"], item["domain"]), None)
        item["baseline_count"] = original["count"] if original else None
        for field in ("mean", "p95"):
            old = original[f"{field}_ns"] if original else 0
            item[f"delta_{field}_pct"] = 100 * (item[f"{field}_ns"] / old - 1) if old else None
    candidate["baseline"] = baseline["directory"]
    candidate["baseline_only_blocks"] = [{"block": name, "domain": domain} for name, domain in previous]


def display(report):
    print(f"{report['directory']} | warm-up {report['warmup_seconds']:g}s "
          f"({report['warmup_count']} excluded); durations in ms")
    width = max(len(item["block"]) for item in report["blocks"])
    print(f"{'Block':<{width}} {'At':<3} {'N':>7} {'Mean':>9} {'Stddev':>9} "
          f"{'Min':>9} {'P50':>9} {'P95':>9} {'P99':>9} {'Max':>9}" +
          ("  Δmean%   Δp95%" if "baseline" in report else ""))
    for item in report["blocks"]:
        line = f"{item['block']:<{width}} {item['domain']:<3} {item['count']:7d}"
        for key in ("mean", "stddev", "min", "p50", "p95", "p99", "max"):
            line += f" {item[key + '_ns'] / 1e6:9.4f}"
        if "baseline" in report:
            line += " " + " ".join(f"{item[key]:+8.1f}" if item[key] is not None else f"{'new/zero':>8}"
                                    for key in ("delta_mean_pct", "delta_p95_pct"))
        print(line)
    if report["run"]:
        result = report["run"].get("result") or {}
        cadence = result.get("cadence", {})
        shown = result.get("display", {})
        rates = {"pipeline": cadence.get("pipeline_fps"), "acquisition (host cadence)": cadence.get("acquisition_fps"),
                 "fresh images": shown.get("new_image_fps")}
        if any(value is not None for value in rates.values()):
            print("Run rates (include warm-up): " + " | ".join(
                f"{name} {value:.2f} fps" for name, value in rates.items() if value is not None))
        process = report["run"].get("process", {})
        if process:
            print(f"Process: {process['wall_seconds']:.3f}s wall; "
                  f"{process['cpu_core_equivalents']:.3f} average CPU core equivalents (not GPU utilization).")
    if "baseline" in report:
        print(f"Baseline: {report['baseline']}; negative deltas mean shorter intervals, not proven end-to-end gains.")
        if report["baseline_only_blocks"]:
            print("Baseline-only blocks: " + ", ".join(
                f"{item['block']} ({item['domain']})" for item in report["baseline_only_blocks"]))
    print("Intervals may overlap or nest; do not add CPU and GPU durations. Run-to-run variation needs repeated runs.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--baseline", type=Path, help="compare matching workloads and environments")
    parser.add_argument("--json", action="store_true", help="emit machine-readable statistics (nanoseconds)")
    args = parser.parse_args()
    try:
        report = load(args.directory)
        if args.baseline:
            compare(report, load(args.baseline))
        if args.json:
            print(json.dumps(report, indent=2, allow_nan=False))
        else:
            display(report)
    except (OSError, ValueError, KeyError, TypeError, csv.Error) as error:
        parser.exit(2, f"Error: {error}\n")


if __name__ == "__main__":
    main()
