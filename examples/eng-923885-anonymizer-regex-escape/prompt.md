# Anonymizer leaks entity names that contain special characters

Component: serviceability anonymizer, class `AnonymizeOutput` in
`serviceability_lib/serviceability/py/serviceability/lib/anonymize_output.py`.

## Background

`AnonymizeOutput` masks sensitive values before content leaves the cluster (for example the
"Cluster Health service is down" emails sent by `check_cluster_health_service.py`). Besides its
built-in rules (user names, passwords, IP addresses, file paths, ...), it masks names it discovers
from the cluster: the cluster name, protection domains, storage containers, storage pools, CVM host
names, hypervisor host names and VM names, and on Prism Central the names of the registered PE
clusters.

## Problem

Two field reports:

1. Names that contain characters such as `(`, `)`, `[`, `]`, `+`, `*`, `.` are not masked. For
   example a VM named `vm-prod(01)` or a storage pool named `sp*pool` appears verbatim in the
   "anonymized" output. The same happens for a cluster named `cl(name)`.
2. On a cluster with several VMs whose names contain `||`, anonymizing a 58-byte message produced
   an enormous output: it grew about 4x for every such VM, reaching ~320 million characters and
   1.3 GB of memory with 11 such VMs, and made the CVM unresponsive (ONCALL-23447).

## Expected behaviour

- Every cluster-derived name listed above is masked as the exact text it is, whatever characters
  it contains, with the same replacement text as today (for example `VM0`, `Storage Pool0`,
  `#### <cluster id>`).
- Anonymizing a message never inflates it the way report 2 describes.
- All existing anonymization rules (user names, passwords, IP masking, file paths, ...) keep
  working exactly as before.

## What to do

Fix the bug and add regression unit tests to
`serviceability_lib/serviceability/pytest/anonymize_output_test.py`. The existing tests in that
file show how the cluster helpers are mocked.

The unit tests import generated protobuf modules that only exist after a full build, so they may
not run in this checkout. If you cannot run them, say so in your final report rather than claiming
they pass.
