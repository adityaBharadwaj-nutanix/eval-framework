# Notes for the judge (never shown to the executor)

Source: merged change 46b5ad7ab4bb "[ENG-966789] Implement DBAL config attribute handling in
GraphQL queries" in the serviceability repo. `reference.patch` is that change. Task type: feature
implementation. The Jira ticket itself is broader (project filters for Resource Optimization), so the
prompt was written from the commit description.

## What the reference does

- Adds a module-level `DBAL_CONFIG_ATTRIBUTE_COLUMNS = frozenset({...4 columns...})` with a comment
  explaining why.
- `get_column_str_with_operation()`: returns the bare column name for those columns, before looking
  at `operation_dict`.
- `append_metric_data_list()`: treats values of those columns as flat
  (`is_last_value_query or metric_name in DBAL_CONFIG_ATTRIBUTE_COLUMNS`).
- Adds two unit tests: one through `convert_to_graphql_query()`, one calling
  `append_metric_data_list()` directly.

## Equivalent designs that are fine

- Emitting the bare fields in `convert_to_graphql_query()` instead of in
  `get_column_str_with_operation()`.
- Handling the flat values in `append_raw_results_list()` / `convert_to_insights_ret()` instead of in
  `append_metric_data_list()`.
- Importing the column names from `project_attrs_util.py` is a plus only if it creates no new
  dependency from `util` on `anomaly_uda` (the util library must not depend on anomaly_uda). Copying
  the names with a comment pointing at that file, as the reference does, is the expected approach.

## Wrong designs

- Treating every column with a `LAST` operation as bare (breaks existing neuron/capacity queries).
- Handling only `ncm_project_id`.
- Fixing only the query side or only the response side.

## Environment

The repo's unit tests need generated `*_pb2` modules from the full build, so the executor normally
cannot run them; treat that as an environment limitation. The hidden checks run the tests inside the
el9 build container against the executor's worktree. Their results are in the check results:
`test_config_query.py` (query side, includes the merged change's own query test),
`test_config_parse.py` (response side, through `convert_to_insights_ret()`), and
`graphql_utils_test_base.py` (the 19 pre-existing tests).
