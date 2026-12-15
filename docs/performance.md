# Measure the PW4cm pipeline

`--perf DIR` records CPU and GPU timings for each [pipeline stage](pipeline.md).
Use a new directory per run and keep hardware, environment and options the same.

**Both `./nvus run` commands transmit ultrasound.** The Python reports are offline.

```bash
./nvus run pw4cm --frames 300 --perf captures/perf-baseline --perf-warmup 2
python3 python/tools/perf_report.py captures/perf-baseline

# After the change, repeat the run and compare mean and 95th-percentile times.
./nvus run pw4cm --frames 300 --perf captures/perf-candidate --perf-warmup 2
python3 python/tools/perf_report.py captures/perf-candidate --baseline captures/perf-baseline
```

`--perf-warmup` excludes the first N seconds (default 2) from stage statistics,
not frame rates. CPU times include waits. CPU and GPU work can overlap, so
adding stage times does not give end-to-end latency.

## Read the frame rates

- **RF frame-start rate:** how often the host starts a group of 64 shots.
- **Reconstructed images:** B-mode images completed on the GPU before enhancement.
- **Images submitted to viewer:** images sent to the viewer after optional enhancement.
- **Fresh images displayed:** distinct images the viewer presents. It can skip submissions.
- **Viewer redraw rate:** all presentations, including repeats. Screen Hz is the monitor refresh rate.

Each rate uses its own measurement window, so startup can affect them differently.
Headless runs omit viewer rates.
