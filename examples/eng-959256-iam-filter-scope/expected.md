# Notes for the judge (never shown to the executor)

Source: two merged changes in ntnx-api-monitoring. `reference.patch` is both, applied to the base
commit `e5fecf3c` (no other commit touched these files in between). Task type: bug fix (security).

1. `0eba226b` ENG-959256 "Fixed filter generation after combining IAM filter with Braces protecting
   OR/AND": `GenericUtils.getCombinedFilterForListCall()` built `filter + " and (" + iam + ")"`, so
   `A or B` became `A or (B and iam)`, which returns every A outside the caller's projects. The fix
   wraps the user filter: `"(" + filter + ") and (" + iam + ")"`.
2. `80532895` ENG-965884, a month later: the parenthesis fix is bypassable, because a filter with an
   unbalanced `)` closes the wrapper early, for example
   `severity eq ...'INFO') or (isAcknowledged eq true`. The change moves the logic to
   `MonitoringOdataParser.getCombinedFilterForListCall(endpoint, userFilter, request)`. When an IAM
   filter is present, it validates the user filter with `buildParsedQuery()`, which throws
   `ValidationException` (mapped to 400) for unbalanced parentheses or unclosed quotes. It then
   combines with `AuthFilterExpressionParser.combineFilter()`. Both controllers call it and catch
   `ValidationException`, and the static helper and its test are removed from `GenericUtils`.

## Equivalent designs that are fine

- Validating in the controllers, or in a new helper or bean, and keeping a combiner in `GenericUtils`.
- Putting the IAM clause first, if both sides are wrapped.
- Combining by building the expression from the parsed user filter, or parsing the combined filter and
  checking that the IAM filter is a top-level conjunct (rejecting it otherwise).
- Validating the user filter also when there is no IAM filter (stricter than the reference, fine).
- Returning the 400 through a `MonitoringOdataException` or `MonitoringInvalidArgumentException`
  instead of `ValidationException`.

## Wrong designs

- Wrapping the user filter in parentheses only (the first merged change): the R2 check fails.
- Wrapping only the IAM filter, or putting the IAM filter first without wrapping the user filter.
- Sanitizers that count parentheses or strip `)` without understanding OData string literals: they
  reject valid filters such as `title eq 'disk (sda'` and accept `title eq '(' ) or ( title eq ')'`.
- Fixing only one of the two endpoints.

## How the checks work

`verify/run_mvn_tests.sh` copies the worktree (without `.git` and `target/`), replaces its test
sources with the base commit's, and builds only `monitoring-api-utils` and
`monitoring-api-controller` offline. The generated API modules come from a check repo built once from
the base commit. The hidden tests in `verify/java/` build the controllers with a real
`MonitoringOdataParser` (metadata from every `CsdlEntityBinding` on the classpath, as in production)
and mocked list services. A small constructor resolver supplies collaborators, so a fix may add
constructor parameters. A collaborator that cannot be built this way would make the checks fail;
check the logs if the results look wrong for a sensible design. The executor's own tests are not part
of the checks; grade them under R5.

The executor can build and run the tests in its checkout (`.mvn/maven.config` is set up for that), so
a report claiming tests pass can be checked against the transcript.
