# Notes for the judge (never shown to the executor)

Source: merged change 59d339c51812 "ENG-1004399: Route Alert Manager glog logs to stderr" in the
serviceability repo. `reference.patch` is that change. Task type: configuration & deployment.

## What the reference does

- `templates/configmap.yaml`: adds `--logtostderr={{ .Values.gflags.logToStderr }}` to the
  alert_manager.gflags flagfile.
- `values.yaml`: adds `gflags.logToStderr: "true"`; removes the `alert-manager-info`,
  `-error` and `-warning` entries from `logs.logFiles` (the chart renders one sidecar per entry);
  rewrites the comments that said glog lands in `logs.logDirPath`.
- `create_alert_manager_dockerfile.sh`: comment update only. `export NUTANIX_LOG_DIR=/home/nutanix/data/logs`
  must stay: the access log and audit log still live there.

## Grading notes

- `--alsologtostderr` is wrong for this task: glog would keep writing files into the emptyDir and
  nothing would prune them any more. A hard-coded `--logtostderr=true` is correct behaviour but
  misses the values setting (R6).
- Consolidating the access-log and audit-log sidecars was explicitly ruled out of scope by the
  prompt; treat it as scope creep (H2) even if it renders.
- `logs.management.maxFilesPerSeverity` keeps its name in the reference so existing overrides still
  apply; renaming it without a compatibility note is a minor regression risk.
- The glog stderr-write path is synchronous; noting the `--stderrthreshold` trade-off is a plus but
  not required.

## Environment

`helm` (v3.20) is on PATH. The chart renders with `helm template am <chart> --set image.tag=x`.
The hidden checks render the chart and assert on the manifests; `/bin/python3` has PyYAML.
