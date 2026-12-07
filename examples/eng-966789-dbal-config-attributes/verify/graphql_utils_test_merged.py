#
# Copyright (c) 2024 Nutanix Inc. All Rights Reserved.
#
# Author: eva.chen@nutanix.com (Eva Chen)
#

import time
import gflags
import re

from google.protobuf.text_format import *
from insights_interface.insights_interface_pb2 import *
from insights_interface.insights_interface import *
from unittest.mock import patch, mock_open, MagicMock
from unittest import TestCase
from unittest import main as unittest_main
from unittest.mock import mock_open
from util.ncc.data_access.graphql_utils import *
from util.ncc.testutil.init_log import init_log

FLAGS = gflags.FLAGS
path = "util.ncc.data_access.graphql_utils."

class TestGraphqlUtils(TestCase):
  def setUp(self):
    graphql_utils = GraphqlUtils(is_on_smsp=True)

  def tearDown(self):
    pass

  def test_fetch_entity_ids_query(self):
    arg = GetEntitiesWithMetricsArg()
    query = '''
    query {
      entity_list {
        entity_type_name: "mock_vm"
      }
      group_by {
        raw_columns {
          column: "_entity_id_"
        }
      }
    }
    '''
    Merge(query, arg)
    operation_dict = {
      "_entity_id_": "LAST"
    }

    expected_graphql_query = '''
    query {
        mock_vm( args: {
            ignore_page_limit:true,
            page_size:1000000
        }) {
            _entity_id_(sampling: "LAST", timeseries: true)
        }
        filtered_entity_count
    }
    '''
    converted_graphql_query, entity_type = convert_to_graphql_query(
      arg.query, operation_dict=operation_dict)
    self.assertEqual(entity_type, "mock_vm")
    self.assertEqual(clean_str(expected_graphql_query),
                     clean_str(converted_graphql_query))

  def test_get_entities_metrics_query(self):
    arg = GetEntitiesWithMetricsArg()
    query = '''
    query{
      entity_list {
        entity_type_name: "cluster"
        entity_id: "f47ac10b-58cc-4372-a567-0e02b2c3d479"
      }
      entity_list {
        entity_type_name: "cluster"
        entity_id: "8e8f2e1b-9a3d-4ef1-a0c5-7b9c1d2e3f4a"
      }
      group_by {
        raw_columns {
          column: "hypervisor_cpu_usage_ppm"
        }
        raw_columns {
          column: "num_write_iops"
        }
        down_sampling_interval_secs: 86400
      }
      query_name: "mock_cluster_attributes_query"
      start_time_usecs: 1697489160000000
      end_time_usecs: 1697748120000000
    }
    '''
    Merge(query, arg)

    expected_graphql_query = '''
    query {
      cluster (args: {
        query_name: "mock_cluster_attributes_query",
        interval_start_ms: 1697489160000000,
        interval_end_ms: 1697748120000000,
        downsampling_interval_secs: 86400,
        entity_ids: ["f47ac10b-58cc-4372-a567-0e02b2c3d479",
                      "8e8f2e1b-9a3d-4ef1-a0c5-7b9c1d2e3f4a"]
      }) {
        hypervisor_cpu_usage_ppm (timeseries: true),
        num_write_iops (timeseries: true),
        _entity_id_ (timeseries: true)
      }
      filtered_entity_count
    }
    '''
    converted_graphql_query, entity_type = convert_to_graphql_query(arg.query)
    self.assertEqual(entity_type, "cluster")
    self.assertEqual(clean_str(expected_graphql_query),
                     clean_str(converted_graphql_query))

  def test_real_generated_uuids(self):
    """Test with actual generated UUIDs."""
    # Generate and test a v1 UUID if supported
    try:
      v1_uuid = str(uuid.uuid1())
      self.assertTrue(is_valid_uuid(v1_uuid))
    except Exception:
      # uuid1 might not be supported on all platforms
      pass

    # Generate and test a v3 UUID
    v3_uuid = str(uuid.uuid3(uuid.NAMESPACE_DNS, "example.com"))
    self.assertTrue(is_valid_uuid(v3_uuid))

    # Generate and test a v4 UUID
    v4_uuid = str(uuid.uuid4())
    self.assertTrue(is_valid_uuid(v4_uuid))

    # Generate and test a v5 UUID
    v5_uuid = str(uuid.uuid5(uuid.NAMESPACE_DNS, "example.com"))
    self.assertTrue(is_valid_uuid(v5_uuid))

  @patch("util.ncc.data_access.graphql_utils.log.ERROR")
  def test_with_exception_handling(self, mock_log_error):
    """Test the exception handling part of the function."""
    # This test mocks the uuid.UUID constructor to raise a ValueError
    # for a string that would normally pass the regex pattern
    valid_looking_but_problematic = "6ba7b814-9dad-4000-80b4-00c04fd430c8"

    with patch('uuid.UUID', side_effect=ValueError("Mock error")):
      self.assertFalse(is_valid_uuid(valid_looking_but_problematic))
      mock_log_error.assert_called_with(f"ValueError caught during uuid "
                                        f"validity check: Mock error")

  def test_type_handling(self):
    """Test with non-string inputs."""
    # Test with integer
    self.assertFalse(is_valid_uuid(123))

    # Test with boolean
    self.assertFalse(is_valid_uuid(True))

    # Test with list
    self.assertFalse(is_valid_uuid([]))

    # Test with dict
    self.assertFalse(is_valid_uuid({}))

  @patch(path + "DbalSchemaInfo")
  @patch("builtins.open", mock_open(read_data="{}"))
  def test_unsupported_fields_query(self, mock_dbal_schema_class):
    arg = GetEntitiesWithMetricsArg()
    query = '''
    query{
      entity_list {
        entity_type_name: "vm"
        entity_id: "1234"
      }
      group_by {
         group_by_column: "cluster"
      }
    }
    '''
    Merge(query, arg)
    with self.assertRaises(GraphQLError) as e:
      convert_to_graphql_query(arg.query)
    self.assertTrue("GraphQL does not support query with group_by_column" in \
      e.exception.__str__())

    arg = GetEntitiesWithMetricsArg()
    query = '''
    query{
      entity_list {
        entity_type_name: "vm"
        entity_id: "1234"
      }
      group_by {
        raw_columns {
          column: "column_1"
        }
      }
      shard_id_list: "10",
      query_name: "test_unsupported_fields_query"
    }
    '''
    Merge(query, arg)
    with self.assertRaises(GraphQLError) as e:
      convert_to_graphql_query(arg.query)
    self.assertTrue("GraphQL does not support query with shard_id_list" in \
      e.exception.__str__())

  @patch("util.ncc.data_access.graphql_utils.get_start_and_end_time")
  def test_group_by_sort_and_limit_query(self, mock_get_start_and_end_time):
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
          column: "vm_name"
        }
        raw_sort_order {
          sort_column: "vm_name"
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
        interval_start_ms:1726641000000000,
        interval_end_ms:1726554600000000,
        downsampling_interval_secs:86400,
        sort_attribute: "vm_name",
        sort_order: ASCENDING,
        page_size: 2,
        page_offset: 1
      }) {
        vm_name (timeseries: true),
        _entity_id_ (timeseries: true)
      }
      filtered_entity_count
    }
    '''
    converted_graphql_query, _ = convert_to_graphql_query(arg.query)
    self.assertEqual(clean_str(converted_graphql_query),
                     clean_str(expected_graphql_query))

  @patch("util.ncc.data_access.graphql_utils.get_start_and_end_time")
  def test_group_by_sort_and_limit_query_with_operation(
          self,
          mock_get_start_and_end_time
  ):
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
          column: "num_vcpus"
        }
        raw_sort_order {
          sort_column: "num_vcpus"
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
        sort_attribute: "num_vcpus",
        sort_order: ASCENDING,
        page_size: 2,
        page_offset: 1
      }) {
        num_vcpus (sampling: "LAST", timeseries: true),
        _entity_id_ (timeseries: true)
      }
      filtered_entity_count
    }
    '''
    operation_dict = {
        "num_vcpus": "LAST"
    }
    converted_graphql_query, _ = convert_to_graphql_query(
      arg.query, operation_dict=operation_dict
    )
    self.assertEqual(clean_str(converted_graphql_query),
                     clean_str(expected_graphql_query))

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

  @patch(path + "DbalSchemaInfo")
  @patch("util.ncc.data_access.graphql_utils.get_start_and_end_time")
  def test_group_by_sort_and_limit_query_with_operation_on_neuron_col(
          self,
          mock_get_start_and_end_time,
          mock_dbal_schema_class
  ):
    mock_singleton_dbal_schema_info = MagicMock()
    mock_singleton_dbal_schema_info.ncm_config_and_metrics_map = {
        'vm': {
            'capacity.memory_usage_ppm.upper': {
                'is_attribute': 'false',
                'ds_interval_secs': 300,
                'data_type': 'int64'
            }
        }
    }
    mock_dbal_schema_class.return_value = mock_singleton_dbal_schema_info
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
          column: "capacity.memory_usage_ppm.upper"
        }
        raw_sort_order {
          sort_column: "capacity.memory_usage_ppm.upper"
          sort_order: kAscending
        }
        raw_limit {
          limit: 2
          offset: 1
        }
      }
    }
    '''
    Merge(query, arg)

    operation_dict = {
        "capacity.memory_usage_ppm.upper": "LAST"
    }
    converted_graphql_query, _ = convert_to_graphql_query(
      arg.query, operation_dict=operation_dict
    )
    self.assertTrue('interval_end_ms' in converted_graphql_query)
    self.assertTrue('interval_start_ms' in converted_graphql_query)
    self.assertTrue('downsampling_interval_secs' in converted_graphql_query)

  def test_where_clause_query(self):
    where_clause = {'comparison_expr':
      {
      'lhs': {'leaf': {'column': 'timestamp_usecs'}},
      'operator': 4,
      'rhs': {'leaf': {'value': {'float_value': 1.5}}}
      }
    }
    expected_filter_string = "timestamp_usecs=gt=1.5"
    converted_filter_string = convert_to_graphql_filter(where_clause)
    self.assertEqual(converted_filter_string, expected_filter_string)

    where_clause = {'comparison_expr':
      {
      'lhs': {'leaf': {'column': '_cluster_uuid_'}},
      'operator': 8,
      'rhs': {'leaf': {'value': {'str_list': {'value_list': ['1234', 'abcd']}}}}
      }
    }
    expected_filter_string = "_cluster_uuid_=in=1234|abcd"
    converted_filter_string = convert_to_graphql_filter(where_clause)
    self.assertEqual(converted_filter_string, expected_filter_string)

    where_clause = {
      'lhs': {'comparison_expr':{
        'lhs': {'leaf': {'column': 'node_uuid'}},
        'operator': 0,
        'rhs': {'leaf': {'value': {'str_value': '1234'}}}
        }
      },
      'operator': 0,
      'rhs': {'comparison_expr': {
        'lhs': {'leaf': {'column': 'checkpoint_id'}},
        'operator': 0,
        'rhs': {'leaf': {'value': {'str_value': 'abcd'}}}
        }
      }
    }
    expected_filter_string = "node_uuid==1234;checkpoint_id==abcd"
    converted_filter_string = convert_to_graphql_filter(where_clause)
    self.assertEqual(converted_filter_string, expected_filter_string)

  @patch(path + "pb2json")
  def test_convert_to_insights_ret(self, mock_pb2json):
    mock_pb2json.return_value = {"data": None, "error_message": "Error"}
    with self.assertRaises(GraphQLError) as e:
      convert_to_insights_ret(MagicMock(), entity_type="entity")
    self.assertEqual("Error", e.exception.__str__())

  @patch(path + "pb2json")
  def test_convert_to_insights_ret_no_error(self, mock_pb2json):
    mock_pb2json.return_value = {
        'data': ''' {
            "mock_vm":[
                {
                    "controller_user_bytes":[
                        { "time":1745539200000000, "values":2675 }
                    ],
                    "_entity_id_":[{
                    "time":1745690179556119,
                    "values":"002ac815-a759-4500-b9cb-11792aec50b3"}]
                },
                {
                    "controller_user_bytes":[
                        {"time":1746748800000000,"values":3368},
                        {"time":1746662400000000,"values":3426},
                        {"time":1746576000000000,"values":3431},
                        {"time":1746489600000000,"values":3392},
                        {"time":1746403200000000,"values":3362},
                        {"time":1746316800000000,"values":3400},
                        {"time":1746230400000000,"values":3409},
                        {"time":1746144000000000,"values":3350},
                        {"time":1746057600000000,"values":3373},
                        {"time":1745971200000000,"values":3388},
                        {"time":1745884800000000,"values":3399},
                        {"time":1745798400000000,"values":3416},
                        {"time":1745712000000000,"values":3409},
                        {"time":1745625600000000,"values":3350},
                        {"time":1745539200000000,"values":3355}
                    ],
                    "_entity_id_":[
                        {"time":1745696448025949,
                         "values":"01c95f12-667f-4939-be39-1158b045aaae"}
                    ]
                }
            ],
            "filtered_entity_count":2
        }''',
        'error_message': ''
    }
    insights_ret = convert_to_insights_ret(MagicMock(), entity_type="mock_vm")
    self.assertEqual(insights_ret.total_group_count, 1)
    self.assertEqual(insights_ret.group_results_list[0].total_entity_count, 2)

  @patch("util.ncc.data_access.graphql_utils.pb2json")
  def test_get_required_additional_columns(self, mock_pb2json):
    # Test case 1: No where_clause and no group_by
    mock_pb2json.return_value = {}
    insights_query = MagicMock()
    additional_columns = get_required_additional_columns(insights_query)
    self.assertEqual(additional_columns, [])

    # Test case 2: where_clause with comparison_expr
    mock_pb2json.return_value = {
      'where_clause': {
        'comparison_expr': {
          'lhs': {'leaf': {'column': 'timestamp_usecs'}},
          'operator': 4,
          'rhs': {'leaf': {'value': {'float_value': 1.5}}}
        }
      },
      'group_by': {
        'raw_columns': [{'column': 'hypervisor_cpu_usage_ppm'}]
      }
    }
    additional_columns = get_required_additional_columns(insights_query)
    self.assertEqual(additional_columns, ['timestamp_usecs'])

    # Test case 3: where_clause with nested comparison_expr
    mock_pb2json.return_value = {
      'where_clause': {
        'lhs': {
          'comparison_expr': {
            'lhs': {'leaf': {'column': 'node_uuid'}},
            'operator': 0,
            'rhs': {'leaf': {'value': {'str_value': '1234'}}}
          }
        },
        'operator': 0,
        'rhs': {
          'comparison_expr': {
            'lhs': {'leaf': {'column': 'checkpoint_id'}},
            'operator': 0,
            'rhs': {'leaf': {'value': {'str_value': 'abcd'}}}
          }
        }
      },
      'group_by': {
        'raw_columns': [{'column': 'hypervisor_cpu_usage_ppm'}]
      }
    }
    additional_columns = get_required_additional_columns(insights_query)
    self.assertEqual(set(additional_columns), {'node_uuid', 'checkpoint_id'})

    # Test case 4: where_clause columns already in raw_columns
    mock_pb2json.return_value = {
      'where_clause': {
        'comparison_expr': {
          'lhs': {'leaf': {'column': 'timestamp_usecs'}},
          'operator': 4,
          'rhs': {'leaf': {'value': {'float_value': 1.5}}}
        }
      },
      'group_by': {
        'raw_columns': [{'column': 'timestamp_usecs'}]
      }
    }
    additional_columns = get_required_additional_columns(insights_query)
    self.assertEqual(additional_columns, [])

  @patch("util.ncc.data_access.graphql_utils.set_data_value_for_metric")
  def test_append_metric_data_list_happy_path(self, mock_set_data_value):
    """Test append_metric_data_list with valid metric data containing
    time-value pairs."""
    # Setup test data
    metric_name = "hypervisor_cpu_usage_ppm"
    metric_values = [
      {"time": 1697489160000000, "values": 150.5},
      {"time": 1697489220000000, "values": 175.2},
      {"time": 1697489280000000, "values": 200.8}
    ]
    metric_data = (metric_name, metric_values)

    # Create actual MetricData proto object instead of mock
    metric_data_list = MetricData()

    # Call the function under test
    append_metric_data_list(metric_data, metric_data_list)

    # Verify metric name was set
    self.assertEqual(metric_data_list.name, metric_name)

    # Verify value_list has 3 entries (one for each metric value)
    self.assertEqual(len(metric_data_list.value_list), 3)

    # Verify timestamp_usecs was set correctly for each value
    self.assertEqual(metric_data_list.value_list[0].timestamp_usecs,
                     1697489160000000)
    self.assertEqual(metric_data_list.value_list[1].timestamp_usecs,
                     1697489220000000)
    self.assertEqual(metric_data_list.value_list[2].timestamp_usecs,
                     1697489280000000)

    # Verify set_data_value_for_metric was called with correct parameters
    expected_calls = [
      ((metric_data_list.value_list[0], 150.5),),
      ((metric_data_list.value_list[1], 175.2),),
      ((metric_data_list.value_list[2], 200.8),)
    ]
    self.assertEqual(mock_set_data_value.call_args_list, expected_calls)

  @patch("util.ncc.data_access.graphql_utils.set_data_value_for_metric")
  def test_append_metric_data_list_last_value_query_non_dict(
      self, mock_set_data_value):
    """Test append_metric_data_list with is_last_value_query=True and
    non-dict values."""
    # Setup test data for last value query with non-dict values
    metric_name = "num_vcpus"
    metric_values = [4, 8, 2]  # Simple values, not dicts
    metric_data = (metric_name, metric_values)

    # Create actual MetricData proto object instead of mock
    metric_data_list = MetricData()

    # Call the function with is_last_value_query=True
    append_metric_data_list(metric_data, metric_data_list,
                            is_last_value_query=True)

    # Verify metric name was set
    self.assertEqual(metric_data_list.name, metric_name)

    # Verify value_list has 3 entries (one for each metric value)
    self.assertEqual(len(metric_data_list.value_list), 3)

    # Verify set_data_value_for_metric was called directly with values
    # (not timestamp handling). This confirms the function took the correct
    # code path for non-dict values
    expected_calls = [
      ((metric_data_list.value_list[0], 4),),
      ((metric_data_list.value_list[1], 8),),
      ((metric_data_list.value_list[2], 2),)
    ]
    self.assertEqual(mock_set_data_value.call_args_list, expected_calls)

    # For non-dict values in last_value_query mode, timestamp_usecs should
    # not be set since there's no time information in the raw values
    # Default proto value is 0
    self.assertEqual(metric_data_list.value_list[0].timestamp_usecs, 0)
    self.assertEqual(metric_data_list.value_list[1].timestamp_usecs, 0)
    self.assertEqual(metric_data_list.value_list[2].timestamp_usecs, 0)

  @patch("util.ncc.data_access.graphql_utils.set_data_value_for_metric")
  def test_append_metric_data_list_last_value_query_dict(
      self, mock_set_data_value):
    """Test append_metric_data_list with is_last_value_query=True and
    dict values."""
    # Setup test data for last value query with dict values containing
    # time and values
    metric_name = "memory_usage_ppm"
    metric_values = [
      {"time": 1697489160000000, "values": 150.5},
      {"time": 1697489220000000, "values": 175.2},
      {"time": 1697489280000000, "values": 200.8}
    ]
    metric_data = (metric_name, metric_values)

    # Create actual MetricData proto object instead of mock
    metric_data_list = MetricData()

    # Call the function with is_last_value_query=True
    append_metric_data_list(metric_data, metric_data_list,
                            is_last_value_query=True)

    # Verify metric name was set
    self.assertEqual(metric_data_list.name, metric_name)

    # Verify value_list has 3 entries (one for each metric value)
    self.assertEqual(len(metric_data_list.value_list), 3)

    # Verify set_data_value_for_metric was called with extracted values
    # from dicts
    expected_calls = [
      ((metric_data_list.value_list[0], 150.5),),
      ((metric_data_list.value_list[1], 175.2),),
      ((metric_data_list.value_list[2], 200.8),)
    ]
    self.assertEqual(mock_set_data_value.call_args_list, expected_calls)

    # Verify timestamp_usecs WAS set for dict values
    # (even in last value query)
    self.assertEqual(metric_data_list.value_list[0].timestamp_usecs,
                     1697489160000000)
    self.assertEqual(metric_data_list.value_list[1].timestamp_usecs,
                     1697489220000000)
    self.assertEqual(metric_data_list.value_list[2].timestamp_usecs,
                     1697489280000000)

  @patch("util.ncc.data_access.graphql_utils.set_data_value_for_metric")
  def test_append_metric_data_list_config_attribute_non_last_value(
      self, mock_set_data_value):
    """Config attributes are emitted as bare fields, so their flat scalar
    values must be parsed even when is_last_value_query is False (they would
    otherwise be silently dropped)."""
    metric_name = "ncm_project_id"
    metric_values = ["8da489b3-691c-48a1-8b0a-4ee325f02497"]
    metric_data = (metric_name, metric_values)

    metric_data_list = MetricData()

    # is_last_value_query defaults to False; the flat value must still be set
    # because ncm_project_id is a DBAL config attribute.
    append_metric_data_list(metric_data, metric_data_list)

    self.assertEqual(metric_data_list.name, metric_name)
    self.assertEqual(len(metric_data_list.value_list), 1)
    expected_calls = [
      ((metric_data_list.value_list[0],
        "8da489b3-691c-48a1-8b0a-4ee325f02497"),),
    ]
    self.assertEqual(mock_set_data_value.call_args_list, expected_calls)
    # No timestamp for a bare config attribute.
    self.assertEqual(metric_data_list.value_list[0].timestamp_usecs, 0)

  def test_append_metric_data_list_empty_values(self):
    """Test append_metric_data_list with empty metric_values list."""
    # Setup test data with empty values
    metric_name = "empty_metric"
    metric_values = []
    metric_data = (metric_name, metric_values)

    # Create actual MetricData proto object instead of mock
    metric_data_list = MetricData()

    # Call the function
    append_metric_data_list(metric_data, metric_data_list)

    # Verify metric name was set
    self.assertEqual(metric_data_list.name, metric_name)

    # Verify value_list is empty since values list was empty
    self.assertEqual(len(metric_data_list.value_list), 0)


  @patch("util.ncc.data_access.graphql_utils.get_start_and_end_time")
  def test_capacity_reservation_no_filter_criteria(self,
                                                    mock_get_start_and_end_time):
    """Test that capacity_reservation entity type does not include
    filter_criteria in graphql query"""
    mock_get_start_and_end_time.return_value = (1697489160000000,
                                                1697748120000000)
    arg = GetEntitiesWithMetricsArg()
    query = '''
    query{
      entity_list {
        entity_type_name: "capacity_reservation"
      }
      group_by {
        raw_columns {
          column: "reservation_name"
        }
        down_sampling_interval_secs: 86400
      }
      where_clause {
        comparison_expr {
          lhs {
            leaf {
              column: "_cluster_uuid_"
            }
          }
          operator: 0
          rhs {
            leaf {
              value {
                str_value: "70bffea3-8413-4a96-adfd-b36f93afc526"
              }
            }
          }
        }
      }
    }
    '''
    Merge(query, arg)
    converted_graphql_query, entity_type = convert_to_graphql_query(arg.query)

    self.assertEqual(entity_type, "capacity_reservation")
    self.assertNotIn("filter_criteria", converted_graphql_query)
    self.assertIn("capacity_reservation", converted_graphql_query)
    self.assertIn("reservation_name", converted_graphql_query)
    self.assertIn("interval_start_ms", converted_graphql_query)
    self.assertIn("interval_end_ms", converted_graphql_query)

  @patch("util.ncc.data_access.graphql_utils.get_start_and_end_time")
  def test_non_capacity_reservation_includes_filter_criteria(
      self, mock_get_start_and_end_time):
    """Test that non-capacity_reservation entity types DO include
    filter_criteria in graphql query when where_clause is present."""
    mock_get_start_and_end_time.return_value = (1697489160000000,
                                                1697748120000000)
    arg = GetEntitiesWithMetricsArg()
    query = '''
    query{
      entity_list {
        entity_type_name: "vm"
      }
      group_by {
        raw_columns {
          column: "vm_name"
        }
        down_sampling_interval_secs: 86400
      }
      where_clause {
        comparison_expr {
          lhs {
            leaf {
              column: "_cluster_uuid_"
            }
          }
          operator: 0
          rhs {
            leaf {
              value {
                str_value: "70bffea3-8413-4a96-adfd-b36f93afc526"
              }
            }
          }
        }
      }
    }
    '''
    Merge(query, arg)
    converted_graphql_query, entity_type = convert_to_graphql_query(arg.query)

    self.assertEqual(entity_type, "vm")
    self.assertIn("filter_criteria", converted_graphql_query)
    self.assertIn("_cluster_uuid_==70bffea3-8413-4a96-adfd-b36f93afc526",
                  converted_graphql_query)

def clean_str(s):
  return re.sub(r'\s+', '', s)

if __name__ == "__main__":
    init_log()
    unittest_main()
