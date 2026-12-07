#
# Hidden FAIL_TO_PASS tests for ENG-966789 (query side), never shown to the executor.
# test_config_attribute_query_emitted_bare is the merged change's own test, verbatim; the second
# test extends it to all four Projects 2.0 columns. Both go through convert_to_graphql_query().
#

import re

from google.protobuf.text_format import *
from insights_interface.insights_interface_pb2 import *
from unittest.mock import patch
from unittest import TestCase
from unittest import main as unittest_main
from util.ncc.data_access.graphql_utils import *
from util.ncc.testutil.init_log import init_log


def clean_str(s):
  return re.sub(r'\s+', '', s)


class TestDbalConfigAttributeQuery(TestCase):
  def setUp(self):
    GraphqlUtils(is_on_smsp=True)

  @patch("util.ncc.data_access.graphql_utils.get_start_and_end_time")
  def test_config_attribute_query_emitted_bare(
          self,
          mock_get_start_and_end_time
  ):
    # ncm_project_id is a DBAL config attribute, so it must be emitted as a
    # bare attribute field (no "timeseries: true"/sampling) even though it is
    # present in operation_dict as "LAST". _entity_id_ still gets timeseries.
    mock_get_start_and_end_time.return_value = (1726641000000000,
                                                1726554600000000)
    arg = GetEntitiesWithMetricsArg()
    query = '''
    query{
      entity_list {
        entity_type_name: "vm"
      }
      group_by {
        raw_columns {
          column: "ncm_project_id"
        }
        raw_sort_order {
          sort_column: "ncm_project_id"
          sort_order: kAscending
        }
        raw_limit {
          limit: 2
          offset: 1
        }
        down_sampling_interval_secs: 86400
      }
    }
    '''
    Merge(query, arg)

    expected_graphql_query = '''
    query {
      vm (args: {
        sort_attribute: "ncm_project_id",
        sort_order: ASCENDING,
        page_size: 2,
        page_offset: 1
      }) {
        ncm_project_id,
        _entity_id_ (timeseries: true)
      }
      filtered_entity_count
    }
    '''
    operation_dict = {
        "ncm_project_id": "LAST"
    }
    converted_graphql_query, _ = convert_to_graphql_query(
      arg.query, operation_dict=operation_dict
    )
    self.assertEqual(clean_str(converted_graphql_query),
                     clean_str(expected_graphql_query))

  @patch("util.ncc.data_access.graphql_utils.get_start_and_end_time")
  def test_all_projects_columns_bare_metrics_unchanged(self, mock_get_start_and_end_time):
    # All four Projects 2.0 ownership columns are bare fields; an ordinary metric next to them
    # keeps "timeseries: true", with its sampling operation if one is given.
    mock_get_start_and_end_time.return_value = (1726641000000000, 1726554600000000)
    arg = GetEntitiesWithMetricsArg()
    Merge('''
    query{
      entity_list { entity_type_name: "vm" }
      group_by {
        raw_columns { column: "ncm_project_id" }
        raw_columns { column: "source_project_id" }
        raw_columns { column: "shared_project_id_list" }
        raw_columns { column: "shared_across_account" }
        raw_columns { column: "hypervisor_cpu_usage_ppm" }
        raw_columns { column: "controller_num_iops" }
        down_sampling_interval_secs: 300
      }
    }''', arg)
    query, entity_type = convert_to_graphql_query(
        arg.query, operation_dict={"controller_num_iops": "AVG"})
    self.assertEqual(entity_type, "vm")
    body = clean_str(query.split("}) {", 1)[1])
    self.assertEqual(body, clean_str('''
        ncm_project_id,
        source_project_id,
        shared_project_id_list,
        shared_across_account,
        hypervisor_cpu_usage_ppm (timeseries: true),
        controller_num_iops (sampling: "AVG", timeseries: true),
        _entity_id_ (timeseries: true)
      }
      filtered_entity_count
    }'''))


if __name__ == "__main__":
  init_log()
  unittest_main()
