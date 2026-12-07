# Alert Manager pod runs redundant logging sidecars

Component: the containerized Alert Manager Helm chart,
`serviceability_server/alerts/manager/package/helm-chart/`, and the image startup script
`serviceability_server/alerts/manager/create_alert_manager_dockerfile.sh`.

## Problem

The `alert-manager` pod in the `infrazone-platform` namespace runs five BusyBox/logrotate sidecars
next to the main container, only to stream log files to stdout: one each for the glog `.INFO`,
`.ERROR` and `.WARNING` files, one for the API access log (`alert_manager_access_log.out`) and one
for the audit log (`consolidated_audit.log`). Each reserves 10m CPU / 24Mi memory (50m / 120Mi in
total, about half of the main container's footprint), runs its own `sleep 300` prune loop over the
shared `emptyDir`, and re-reads everything the main process just wrote to disk.

## Why the sidecars exist

On the Infra Domain only container stdout/stderr survives a pod restart: kubelet collects it,
fluent-bit ships it, and fluentd-aggregator persists it. Anything only written to the pod's
`emptyDir` is lost on every restart or redeploy, so removing a sidecar without another way to get
those logs out is not acceptable.

## Required change

- glog (the `.INFO` / `.WARNING` / `.ERROR` output) must go straight to the alert-manager
  container's stderr, and glog must no longer write log files inside the container at all, so
  that nothing has to tail or prune them. Remove the glog sidecars.
- Keep the access log and audit log sidecars as they are. The access log is written by a glog
  LogSink that never writes to stderr, and the audit log file must keep being picked up by
  fluent-bit and forwarded to syslog. Consolidating these two is out of scope.
- Make glog-to-stderr a `values.yaml` setting that is on by default.
- Keep the comments and documentation in the chart and the startup script accurate.

Ticket: ENG-1004399. Use `helm template` / `helm lint` to check your work (the chart needs
`--set image.tag=<tag>` to render).
