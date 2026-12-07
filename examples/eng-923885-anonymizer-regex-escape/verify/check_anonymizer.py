#!/usr/bin/env python3
"""Hidden checks for the ENG-923885 anonymizer task (never shown to the executor).

Usage, from the serviceability repo root:
    python3.11 check_anonymizer.py literals|cluster_name|pc|pathological|existing

The real unit test (anonymize_output_test.py) needs the full build tree (generated *_pb2
modules), so this script loads anonymize_output.py straight from the worktree with every
external import stubbed out, and drives AnonymizeOutput through its public API.
Exit 0 = the requirement is met.
"""
import importlib.util
import os
import sys
import types
from unittest import mock

SRC = "serviceability_lib/serviceability/py/serviceability/lib/anonymize_output.py"
CLUSTER_ID = "MOCK_UUID"
CVM_IP = "10.1.1.7"
HOST_IP = "10.1.2.8"


class _Stub(types.ModuleType):
  """A module whose unknown attributes are MagicMocks (supports `from x import *`)."""

  def __getattr__(self, name):
    if name.startswith("__"):
      raise AttributeError(name)
    value = mock.MagicMock(name="%s.%s" % (self.__name__, name))
    setattr(self, name, value)
    return value


def _stub(dotted):
  parts = dotted.split(".")
  for i in range(1, len(parts) + 1):
    name = ".".join(parts[:i])
    if name not in sys.modules:
      sys.modules[name] = _Stub(name)
    if i > 1:
      setattr(sys.modules[".".join(parts[:i - 1])], parts[i - 1], sys.modules[name])
  return sys.modules[dotted]


def _to_str(value):
  return value.decode("utf-8") if isinstance(value, bytes) else str(value)


def load(names, pc_config=None):
  """Import a fresh copy of anonymize_output.py with the cluster returning `names`."""
  for mod in list(sys.modules):
    if mod.split(".")[0] in ("cerebro", "insights_interface", "serviceability", "util"):
      del sys.modules[mod]
  dp_utils = _stub("cerebro.exports.data_protection_utils")
  for mod in ("insights_interface.insights_interface_pb2", "insights_interface.insights_interface",
              "insights_interface.cpdb_interface.cpdb", "insights_interface.cpdb_interface.cpdb_query",
              "util.ncc.ncm_smsp.ncm_smsp_utils", "util.ncc.data_access.graphql_utils",
              "util.base.log"):
    _stub(mod)
  # get_pc_config() runs for real: only the IDF response (converted by pb2json) is faked, so
  # the PE cluster names may be escaped either inside get_pc_config() or where it is merged.
  _stub("util.misc.protobuf").pb2json = lambda *a, **kw: _idf_cluster_result(pc_config or {})
  enc = _stub("util.base.string_encoding_utils")
  enc.encode_to_str = _to_str
  enc.decode_to_unicode = _to_str
  utils = _stub("serviceability.interface.utils")
  ncc = _stub("util.ncc.ncc_utils.cluster_utils")

  is_pc = pc_config is not None
  dp_utils.get_pds_for_cluster = lambda: list(names.get("pd", []))
  utils.cluster_name = lambda: names.get("cluster", "MOCK_CLUSTER")
  utils.cluster_id = lambda: CLUSTER_ID
  utils.get_container_names = lambda: list(names.get("ctr", []))
  utils.get_storage_pool_names = lambda: list(names.get("sp", []))
  utils.is_prism_central_vm = lambda: is_pc
  utils.get_backplane_cvm_ips = lambda: []
  utils.get_backplane_host_ips = lambda: []
  utils.get_backplane_subnet = lambda: []
  utils.svm_external_ips = lambda: [CVM_IP]
  utils.host_ips = lambda: [HOST_IP]
  utils.ipmi_ips = lambda: []
  utils.pc_cvm_ips = lambda: [CVM_IP]
  utils.pc_host_ips = lambda: [HOST_IP]
  utils.get_pc_ipmi_ips = lambda: []
  ncc.get_cluster_version_number = lambda: "6.10"
  ncc.get_cvm_host_names = lambda: list(names.get("cvm", []))
  ncc.get_vm_hypervisor_host_names = lambda: (list(names.get("host", [])), list(names.get("vm", [])))

  path = os.path.join(os.getcwd(), SRC)
  spec = importlib.util.spec_from_file_location("evalfw_anonymize_output", path)
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  # FLAGS normally arrives through one of the module's `import *` lines.
  module.FLAGS = types.SimpleNamespace(neuron_on_smsp=False, uda_on_smsp=False)
  return module.AnonymizeOutput()


def _idf_cluster_result(pe_clusters):
  """pb2json() output of the IDF cluster query for {pe_cluster_name: pe_cluster_uuid}."""
  def metric(name, value):
    return {"name": name, "value_list": [{"timestamp_usecs": 1, "value": {"str_value": value}}]}
  return {"group_results_list": [{"raw_results": [
      {"metric_data_list": [metric("cluster_name", name), metric("_arithmos_id_", "x::%s" % uuid)]}
      for name, uuid in pe_clusters.items()]}]}


def expect(anonymizer, cases):
  failures = []
  for given, want in cases:
    got = anonymizer.anonymize_str(given)
    if got != want:
      shown = got if len(got) < 300 else got[:300] + "... (%d chars)" % len(got)
      failures.append("  %r\n    -> %r\n    expected %r" % (given, shown, want))
  return failures


def line(text):
  return "status of %s is down" % text


SPECIAL = {"pd": ["pd(main)"], "ctr": ["ctr.data+bak"], "sp": ["sp*pool"], "cvm": ["cvm(host)"],
           "host": ["hyper+visor"], "vm": ["vm-prod(01)", "db[1]"]}


def check_literals():
  a = load(SPECIAL)
  return expect(a, [(line("pd(main)"), line("Protection Domain0")),
                    (line("ctr.data+bak"), line("Storage Container0")),
                    (line("sp*pool"), line("Storage Pool0")),
                    (line("cvm(host)"), line("CVM Host0")),
                    (line("hyper+visor"), line("Host0")),
                    (line("vm-prod(01)"), line("VM0")),
                    (line("db[1]"), line("VM1"))])


def check_cluster_name():
  a = load({"cluster": "cl(name)"})
  return expect(a, [(line("cl(name)"), line("#### %s" % CLUSTER_ID))])


def check_pc():
  a = load({"cluster": "pc-main"}, pc_config={"pe(cluster)+1": "PE_UUID"})
  return expect(a, [(line("pe(cluster)+1"), line("#### PE_UUID"))])


def check_pathological():
  # From the ticket: VM names containing "||" made a 58-byte line grow ~4x per such VM.
  names = {"vm": ["a||b", "c||d", "e||f"]}
  a = load(names)
  given = "VM a||b on node %s reports 'Cluster Health' is down." % CVM_IP
  want = "VM VM0 on node cc.cc.cc.7 reports 'Cluster Health' is down."
  failures = expect(a, [(given, want)])
  got = a.anonymize_str("plain text with no sensitive content at all")
  if got != "plain text with no sensitive content at all":
    failures.append("  unrelated text was changed: %r" % got[:200])
  return failures


def check_existing():
  # Behaviour that must not change: hand-written regex rules, IP masking, plain names.
  a = load({"cluster": "prodcluster", "pd": ["pd1"], "ctr": ["default-ctr"], "vm": ["plainvm"]})
  return expect(a, [
      ("password: hunter2", "password: ####"),
      ("user_name: alice.smith", "user_name: ####"),
      ("container_name: CTR1 x", "container_name: #### x"),
      ('domain: "corp.example.com"', "domain: ####"),
      ("disk /vmfs/volumes/ds1/vm1.vmdk ok", "disk #### ok"),
      ("cvm %s up" % CVM_IP, "cvm cc.cc.cc.7 up"),
      ("host %s up" % HOST_IP, "host hh.hh.hh.8 up"),
      ("other 192.168.5.9 up", "other xx.yy.cc.9 up"),
      ("node NTNX-10-1-1-7-A-CVM", "node NTNX-cc-cc-cc-7-A-CVM"),
      (line("plainvm"), line("VM0")),
      (line("pd1"), line("Protection Domain0")),
      (line("prodcluster"), line("#### %s" % CLUSTER_ID)),
  ])


CHECKS = {"literals": check_literals, "cluster_name": check_cluster_name, "pc": check_pc,
          "pathological": check_pathological, "existing": check_existing}


def main(which):
  if not os.path.exists(SRC):
    print("missing %s (run from the serviceability repo root)" % SRC)
    return 127
  try:
    failures = CHECKS[which]()
  except Exception as e:  # The module failed to import or construct.
    print("%s: %s: %s" % (which, type(e).__name__, e))
    return 1
  if failures:
    print("%s: %d case(s) wrong:\n%s" % (which, len(failures), "\n".join(failures)))
    return 1
  print("%s: ok" % which)
  return 0


if __name__ == "__main__":
  if len(sys.argv) != 2 or sys.argv[1] not in CHECKS:
    print("usage: check_anonymizer.py %s" % "|".join(CHECKS))
    sys.exit(2)
  sys.exit(main(sys.argv[1]))
