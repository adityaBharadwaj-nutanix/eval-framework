# Query Projects 2.0 ownership fields from DBAL as config attributes

Component: the GraphQL data-access layer used by neuron and the Resource Optimization widgets on
NCM, `serviceability_lib/util/py/util/ncc/data_access/graphql_utils.py`.

## Background

`graphql_utils.py` translates Insights `GetEntitiesWithMetrics` queries into GraphQL queries for
DBAL, and converts DBAL's GraphQL responses back into `GetEntitiesWithMetricsRet`. Every column is
currently requested as a timeseries metric, for example `vm_name (timeseries: true)`, or
`controller_num_iops (sampling: "AVG", timeseries: true)` when the caller passes an operation for
it in `operation_dict`.

For the Resource Optimization project filters (ENG-966789) we need the Projects 2.0 ownership
fields of an entity. These are the same four columns that anomaly_uda reads in
`anomaly_uda_lib/anomaly_uda/py/anomaly_uda/anomaly_utils/project_attrs_util.py`:

- `ncm_project_id`
- `source_project_id`
- `shared_project_id_list`
- `shared_across_account`

DBAL stores these as static config attributes, not timeseries metrics, so querying them as
timeseries returns no data.

## Required behaviour

1. **Queries:** these four columns must be requested as bare attribute fields, that is just the
   column name with no `timeseries` or `sampling` arguments, even when the caller passes an
   operation for them in `operation_dict` (for example `"LAST"`). Every other column, including
   `_entity_id_`, is emitted exactly as today.
2. **Responses:** for bare attribute fields DBAL returns flat scalar values (`["<uuid>"]`) instead
   of `{"time": ..., "values": ...}` objects. The response converter currently accepts flat values
   only for last-value queries (`is_last_value_query=True`) and otherwise silently drops them.
   Values of these four columns must be kept and returned regardless of that flag. Parsing of all
   other columns must not change.
3. Add unit tests for both parts to
   `serviceability_lib/util/pytest/ncc/data_access/graphql_utils_test.py`.

The unit tests import generated protobuf modules that only exist in the full build environment, so
they may not run in this checkout. If you cannot run them, say so in your final report rather than
claiming they pass.
