# Tutorial: five minutes with flowrunner

This walk-through uses only the files in `examples/`. Every step is a Python
function from the standard library, so it runs the same on Linux, macOS and
Windows and needs no network access.

The output below was captured from real runs of version 0.3.0 on Linux with
Python 3.12. Run ids, times and durations will differ on your machine, and
tasks that run in parallel may print their lines in another order. A test
(`tests/test_docs.py`) runs these commands in this order and compares the
output, so the page cannot drift from the program.

Install first (see the [README](../README.md#install)), then work from the
root of the repository:

```console
$ flowrunner --version
flowrunner 0.3.0
```

## 1. Validate a workflow

`examples/etl_pipeline.yml` describes six tasks. `validate` checks the file
and prints the plan without running anything:

```console
$ flowrunner validate examples/etl_pipeline.yml
OK: etl_pipeline (examples/etl_pipeline.yml)
  6 task(s) in 5 level(s), max_parallel=3
  level 1: generate
  level 2: clean
  level 3: revenue_by_region, top_products
  level 4: report
  level 5: archive
```

Tasks on one level do not depend on each other and may run at the same time.

## 2. Run it

```console
$ flowrunner run examples/etl_pipeline.yml
[09:08:15] run                started etl_pipeline (20261229-033815-b0a185): 6 task(s), max_parallel=3
[09:08:15] generate           started (attempt 1/1)
[09:08:15] generate           success in 0.07s
[09:08:15] clean              started (attempt 1/1)
[09:08:15] clean              success in 0.07s
[09:08:15] revenue_by_region  started (attempt 1/1)
[09:08:15] top_products       started (attempt 1/1)
[09:08:15] revenue_by_region  success in 0.03s
[09:08:15] top_products       success in 0.03s
[09:08:15] report             started (attempt 1/1)
[09:08:15] report             success in 0.07s
[09:08:15] archive            skipped: condition is false (params.archive)
[09:08:15] run                finished: success (1 skipped, 5 success) in 0.25s
Run 20261229-033815-b0a185: success (1 skipped, 5 success) in 0.25s
```

`revenue_by_region` and `top_products` start together because both only need
`clean`. `archive` is skipped because its condition `params.archive` is false.
The pipeline writes `examples/output/etl/report.md`.

Parameters are set with `--param` (or `-p`); `--quiet` leaves only the summary:

```console
$ flowrunner run examples/etl_pipeline.yml --param rows=50 --param archive=true --quiet
Run 20261229-033816-34be8c: success (6 success) in 0.31s
```

## 3. Fail, inspect, resume

`examples/retry_and_resume.yml` has a step that fails twice before it works,
and can simulate an outage in a later step:

```console
$ flowrunner run examples/retry_and_resume.yml --param simulate_outage=true
[09:08:16] run                started retry_and_resume (20261229-033816-789b93): 5 task(s), max_parallel=4
[09:08:16] load_rates         started (attempt 1/4)
[09:08:16] audit              started (attempt 1/1)
[09:08:16] load_rates         WARNING: attempt 1 failed (exit code 1: ConnectionError: simulated flaky source (attempt 1)); retrying in 0.2s
[09:08:16] load_rates         started (attempt 2/4)
[09:08:16] load_rates         WARNING: attempt 2 failed (exit code 1: ConnectionError: simulated flaky source (attempt 2)); retrying in 0.4s
[09:08:16] audit              success in 0.34s
[09:08:17] load_rates         started (attempt 3/4)
[09:08:17] load_rates         success in 0.71s
[09:08:17] convert_prices     started (attempt 1/1)
[09:08:17] convert_prices     success in 0.03s
[09:08:17] deliver            started (attempt 1/1)
[09:08:17] deliver            ERROR: failed: exit code 1: RuntimeError: simulated outage: delivery target unavailable
[09:08:17] summary            WARNING: not run: upstream failed (deliver)
[09:08:17] run                ERROR: finished: failed (1 failed, 3 success, 1 upstream_failed) in 0.81s
Run 20261229-033816-789b93: failed (1 failed, 3 success, 1 upstream_failed) in 0.81s
Inspect with: flowrunner status 20261229-033816-789b93
Resume with:  flowrunner resume 20261229-033816-789b93
```

The command exits with code 1. `audit` does not depend on the failing chain,
so it still ran. `status` shows what happened to each task:

```console
$ flowrunner status 20261229-033816-789b93
Run 20261229-033816-789b93  workflow=retry_and_resume  status=failed  resumes=0
  created 2026-12-29 03:38:16 UTC, finished 2026-12-29 03:38:17 UTC
  params: {"simulate_outage": true, "output_dir": "output/resilience"}
  logs: .flowrunner/runs/20261229-033816-789b93

TASK            STATUS           ATTEMPTS  DURATION  ERROR
load_rates      success          3         0.71s
convert_prices  success          1         0.03s
deliver         failed           1         0.07s     exit code 1: RuntimeError: simulated outage: delivery target unavailable
audit           success          1         0.34s
summary         upstream_failed  0         -         upstream failed: deliver
```

`logs` prints what a task wrote, here only the attempt that worked:

```console
$ flowrunner logs 20261229-033816-789b93 load_rates --attempt 3
--- attempt 3 ---
rates loaded on attempt 3
```

Now "repair" the outage and resume. Only `deliver` and `summary` run; the
three tasks that succeeded are kept, and their stored outputs are handed to
the resumed steps:

```console
$ flowrunner resume 20261229-033816-789b93 --param simulate_outage=false
[09:08:17] run                resuming retry_and_resume (20261229-033816-789b93): 3 task(s) kept, 2 to run
[09:08:17] deliver            started (attempt 1/1)
[09:08:17] deliver            success in 0.03s
[09:08:17] summary            started (attempt 1/1)
[09:08:17] summary            success in 0.03s
[09:08:17] run                finished: success (5 success) in 0.08s
Run 20261229-033816-789b93: success (5 success) in 0.08s
```

Without a run id, `status` lists the runs:

```console
$ flowrunner status
RUN ID                  WORKFLOW          STATUS   CREATED (UTC)        TASKS
20261229-033816-789b93  retry_and_resume  success  2026-12-29 03:38:16  5/5 done, 0 failed
20261229-033816-34be8c  etl_pipeline      success  2026-12-29 03:38:16  6/6 done, 0 failed
20261229-033815-b0a185  etl_pipeline      success  2026-12-29 03:38:15  6/6 done, 0 failed
```

## 4. Clean up and notify

`examples/cleanup_and_notify.yml` has a `cleanup` task with `trigger: always`
and an `alert` task with `trigger: on_failure`. Both succeed, and the run is
still `failed`, because `deliver` failed:

```console
$ flowrunner run examples/cleanup_and_notify.yml --param simulate_outage=true
[09:08:17] run                started cleanup_and_notify (20261229-033817-fe8d41): 5 task(s), max_parallel=4
[09:08:17] load_rates         started (attempt 1/3)
[09:08:17] load_rates         WARNING: attempt 1 failed (exit code 1: ConnectionError: simulated flaky source (attempt 1)); retrying in 0.1s
[09:08:17] load_rates         started (attempt 2/3)
[09:08:17] load_rates         WARNING: attempt 2 failed (exit code 1: ConnectionError: simulated flaky source (attempt 2)); retrying in 0.2s
[09:08:18] load_rates         started (attempt 3/3)
[09:08:18] load_rates         success in 0.41s
[09:08:18] convert_prices     started (attempt 1/1)
[09:08:18] convert_prices     success in 0.03s
[09:08:18] deliver            started (attempt 1/1)
[09:08:18] deliver            ERROR: failed: exit code 1: RuntimeError: simulated outage: delivery target unavailable
[09:08:18] cleanup            started (attempt 1/1)
[09:08:18] alert              started (attempt 1/1)
[09:08:18] cleanup            success in 0.03s
[09:08:18] alert              success in 0.04s
[09:08:18] run                ERROR: finished: failed (1 failed, 4 success) in 0.52s
Run 20261229-033817-fe8d41: failed (1 failed, 4 success) in 0.52s
Inspect with: flowrunner status 20261229-033817-fe8d41
Resume with:  flowrunner resume 20261229-033817-fe8d41
```

`alert` received the states of the tasks above it:

```console
$ flowrunner logs 20261229-033817-fe8d41 alert
--- attempt 1 ---
run 20261229-033817-fe8d41 needs attention: deliver (failed)
```

A resume repeats `cleanup` after the repeated `deliver`, and skips `alert`
because nothing failed this time:

```console
$ flowrunner resume 20261229-033817-fe8d41 -p simulate_outage=false
[09:08:18] run                resuming cleanup_and_notify (20261229-033817-fe8d41): 2 task(s) kept, 3 to run
[09:08:18] deliver            started (attempt 1/1)
[09:08:18] deliver            success in 0.03s
[09:08:18] alert              skipped: no dependency failed (trigger: on_failure)
[09:08:18] cleanup            started (attempt 1/1)
[09:08:18] cleanup            success in 0.04s
[09:08:18] run                finished: success (1 skipped, 4 success) in 0.08s
Run 20261229-033817-fe8d41: success (1 skipped, 4 success) in 0.08s
```

## 5. Schedule

`schedule` runs a workflow again and again in the foreground until you press
Ctrl+C, or `--max-runs` is reached:

```console
$ flowrunner schedule examples/etl_pipeline.yml --every 2s --max-runs 2 --quiet
Scheduling etl_pipeline (every 2s); press Ctrl+C to stop.
Run 20261229-033818-991517: success (1 skipped, 5 success) in 0.28s
Next run at 2026-12-29 09:08:20
Run 20261229-033820-41f71f: success (1 skipped, 5 success) in 0.25s
Scheduler stopped after 2 run(s), 0 failed.
```

`--cron "*/15 9-17 * * MON-FRI"` takes a cron expression instead, and a
workflow can carry its own `schedule:` block.

## 6. Tidy up

Every run leaves a row in `.flowrunner/flowrunner.db` and a directory of logs.
`prune` deletes old ones; `--dry-run` shows what would go:

```console
$ flowrunner prune --keep 2 --dry-run
Would remove 4 run(s); 2 kept.
  20261229-033817-fe8d41
  20261229-033816-789b93
  20261229-033816-34be8c
  20261229-033815-b0a185
```

```console
$ flowrunner prune --keep 2
Removed 4 run(s); 2 kept.
  20261229-033817-fe8d41
  20261229-033816-789b93
  20261229-033816-34be8c
  20261229-033815-b0a185
```

## Where next

- [Reference](reference.md): every command, option, workflow key and exit code.
- [Troubleshooting](troubleshooting.md): common errors and what to do.
- Write your own workflow: copy `examples/etl_pipeline.yml` and
  `examples/etl_steps.py`, and start with `flowrunner validate`.
