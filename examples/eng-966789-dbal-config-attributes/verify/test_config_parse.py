#
# Hidden FAIL_TO_PASS tests for ENG-966789 (response side), never shown to the executor.
# They go through the public convert_to_insights_ret(), so the fix may live in any of the parsing
# helpers. (The merged change's own test calls append_metric_data_list() directly with a mock and
# would wrongly fail a fix made one level up.)
#

import json

from insights_interface.insights_interface_pb2 import *
from unittest.mock import patch, MagicMock
from unittest import TestCase
from unittest import main as unittest_main
from util.ncc.data_access.graphql_utils import *
from util.ncc.testutil.init_log import init_log

PROJECT = "8da489b3-691c-48a1-8b0a-4ee325f02497"
SOURCE_PROJECT = "1f0c2d4e-5b6a-4c7d-8e9f-a0b1c2d3e4f5"
VM1 = "002ac815-a759-4500-b9cb-11792aec50b3"


def dbal_response(entities):
  return {"data": json.dumps({"vm": entities, "filtered_entity_count": len(entities)}),
          "error_message": ""}


def metrics(insights_ret, entity_index=0):
  raw = insights_ret.group_results_list[0].raw_results[entity_index]
  return {m.name: m for m in raw.metric_data_list}


class TestDbalConfigAttributeParse(TestCase):
  def setUp(self):
    GraphqlUtils(is_on_smsp=True)

  @patch("util.ncc.data_access.graphql_utils.pb2json")
  def test_bare_config_attributes_parsed_without_last_value_flag(self, mock_pb2json):
    # DBAL returns bare config attributes as flat scalars. They must be kept even when the query
    # was not a last-value query (is_last_value_query defaults to False).
    mock_pb2json.return_value = dbal_response([{
        "ncm_project_id": [PROJECT],
        "source_project_id": [SOURCE_PROJECT],
        "_entity_id_": [{"time": 1745690179556119, "values": VM1}],
    }])
    m = metrics(convert_to_insights_ret(MagicMock(), entity_type="vm"))
    self.assertEqual(len(m["ncm_project_id"].value_list), 1)
    self.assertEqual(m["ncm_project_id"].value_list[0].value.str_value, PROJECT)
    self.assertEqual(m["ncm_project_id"].value_list[0].timestamp_usecs, 0)
    self.assertEqual(len(m["source_project_id"].value_list), 1)
    self.assertEqual(m["source_project_id"].value_list[0].value.str_value, SOURCE_PROJECT)

  @patch("util.ncc.data_access.graphql_utils.pb2json")
  def test_timeseries_metrics_next_to_config_attributes_unchanged(self, mock_pb2json):
    mock_pb2json.return_value = dbal_response([{
        "ncm_project_id": [PROJECT],
        "controller_user_bytes": [{"time": 1745539200000000, "values": 2675},
                                  {"time": 1745625600000000, "values": 3350}],
        "_entity_id_": [{"time": 1745690179556119, "values": VM1}],
    }])
    ret = convert_to_insights_ret(MagicMock(), entity_type="vm")
    self.assertEqual(ret.group_results_list[0].raw_results[0].entity_guid.entity_id, VM1)
    m = metrics(ret)
    self.assertEqual(m["ncm_project_id"].value_list[0].value.str_value, PROJECT)
    series = m["controller_user_bytes"].value_list
    self.assertEqual([v.timestamp_usecs for v in series], [1745539200000000, 1745625600000000])
    self.assertEqual([v.value.int64_value for v in series], [2675, 3350])

  @patch("util.ncc.data_access.graphql_utils.pb2json")
  def test_last_value_query_still_parses_flat_metrics(self, mock_pb2json):
    # Existing behaviour: with is_last_value_query=True ordinary metrics are flat scalars too.
    mock_pb2json.return_value = dbal_response([{
        "ncm_project_id": [PROJECT],
        "controller_user_bytes": [2675],
        "_entity_id_": [{"time": 1745690179556119, "values": VM1}],
    }])
    m = metrics(convert_to_insights_ret(MagicMock(), entity_type="vm", is_last_value_query=True))
    self.assertEqual(m["ncm_project_id"].value_list[0].value.str_value, PROJECT)
    self.assertEqual(m["controller_user_bytes"].value_list[0].value.int64_value, 2675)


if __name__ == "__main__":
  init_log()
  unittest_main()
