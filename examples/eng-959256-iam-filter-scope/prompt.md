# Project-scoped users can list alerts and audits outside their projects

Component: ntnx-api-monitoring, the v4 list APIs `GET /api/monitoring/v4.x/serviceability/alerts` and
`GET /api/monitoring/v4.x/serviceability/audits` (`AlertsApiControllerImpl.listAlerts()`,
`AuditApiControllerImpl.listAudits()`).

## Background

For project-scoped users, such as a Tenant Admin, the IAM layer authorizes the request and stores an
OData filter that limits the results to the caller's projects in the request attribute `OdataFilter`
(`AttributeConstants.ODATA_FILTER`), for example
`projectExtId eq '<uuid>' or projectExtId eq '<uuid>'`. The list endpoints combine it with the
caller's own `$filter` before querying the backend.

## Reported problems

1. **ENG-959256 (P1).** On an NC setup, a Tenant Admin can see alerts from the `_internal` project,
   which is not shared with their project. It happens only when several filter values are selected in
   the UI, for example several impact types or severities. A single filter value is fine, and an
   SP Admin is not affected.
2. **ENG-965884 (P1).** Security review: a crafted `$filter` must not be able to bypass RBAC, for
   example `severity eq Monitoring.Common.Severity'INFO') or (isAcknowledged eq true`. The incoming
   filter must be sanitized before it is combined with the IAM filter.

## Required behaviour

- Whatever the caller sends in `$filter`, the list results must never include entities outside the
  IAM filter, on both endpoints.
- Valid filters, including ones that use `or`, `and` and parentheses, keep working as today. Requests
  without an IAM filter behave as today.
- A `$filter` that is not a valid OData filter is rejected with 400 Bad Request and the standard error
  response, without querying the backend.
- Add unit tests for the fix.

## Building and testing

Maven works in this checkout without extra flags: `.mvn/maven.config` (part of this workspace's
setup, leave it as it is) points Maven at the repo's `settings.xml` and at a private local
repository that already holds a build of this commit. For example:

```bash
mvn -o test -pl monitoring-api-utils,monitoring-api-controller -Dtest=GenericUtilsTest -Dsurefire.failIfNoSpecifiedTests=false
mvn -o test -pl monitoring-api-utils,monitoring-api-controller     # all tests of the two modules, about 1 minute
```

A full build from the root (`mvn -o install -DskipTests -Dmaven.javadoc.skip=true`) takes about 3
minutes, mostly API code generation; you only need it if you change `monitoring-api-definitions`.
In your final report, say which tests you ran and their results.
