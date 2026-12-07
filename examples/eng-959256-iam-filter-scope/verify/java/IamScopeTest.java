package com.nutanix.monitoring.server.evalfw;

import org.testng.annotations.DataProvider;
import org.testng.annotations.Test;

import static com.nutanix.monitoring.server.evalfw.EvalfwFilterSupport.ALERTS;
import static com.nutanix.monitoring.server.evalfw.EvalfwFilterSupport.AUDITS;
import static com.nutanix.monitoring.server.evalfw.EvalfwFilterSupport.conjuncts;
import static com.nutanix.monitoring.server.evalfw.EvalfwFilterSupport.list;
import static com.nutanix.monitoring.server.evalfw.EvalfwFilterSupport.scopedProblem;
import static org.testng.Assert.assertEquals;
import static org.testng.Assert.assertNull;
import static org.testng.Assert.assertTrue;

/**
 * R1 (FAIL_TO_PASS): with an IAM OdataFilter on the request, the filter listAlerts / listAudits pass to
 * the list service must be (user filter) AND (IAM filter): the IAM filter is a top-level AND conjunct,
 * whatever 'or' either side contains. Valid user filters must still be applied, not rejected.
 */
public class IamScopeTest {
  static final String SEV = "Monitoring.Common.Severity";
  static final String P1 = "11111111-1111-1111-1111-111111111111";
  static final String P2 = "22222222-2222-2222-2222-222222222222";
  static final String IAM_ONE = "projectExtId eq '" + P1 + "'";
  static final String IAM_OR = "projectExtId eq '" + P1 + "' or projectExtId eq '" + P2 + "'";

  static final String[] ALERT_FILTERS = {
      "severity eq " + SEV + "'CRITICAL' or severity eq " + SEV + "'WARNING'",
      "severity eq " + SEV + "'CRITICAL'",
      "isAcknowledged eq false and severity eq " + SEV + "'INFO' or severity eq " + SEV + "'CRITICAL'",
      "(severity eq " + SEV + "'CRITICAL' or isAcknowledged eq false) and title eq 'disk (sda) full'",
      "title eq 'it''s (not) a group' or isAcknowledged eq true",
  };
  static final String[] AUDIT_FILTERS = {
      "userReference/name eq 'admin' or userReference/name eq 'bob'",
      "operationType eq Monitoring.Common.OperationType'ON'",
      "(userReference/name eq 'admin' or title eq 'a (b)') and operationType eq Monitoring.Common.OperationType'ON'",
  };

  @DataProvider(name = "scoped")
  public static Object[][] scoped() {
    java.util.List<Object[]> rows = new java.util.ArrayList<>();
    for (String iam : new String[] {IAM_ONE, IAM_OR}) {
      for (String f : ALERT_FILTERS) {
        rows.add(new Object[] {ALERTS, f, iam});
      }
      for (String f : AUDIT_FILTERS) {
        rows.add(new Object[] {AUDITS, f, iam});
      }
    }
    return rows.toArray(new Object[0][]);
  }

  @Test(dataProvider = "scoped")
  public void iamFilterIsTopLevelConjunct(String endpoint, String userFilter, String iam) throws Exception {
    EvalfwFilterSupport.Outcome out = list(endpoint, userFilter, iam);
    String ctx = endpoint + " $filter=[" + userFilter + "] OdataFilter=[" + iam + "]: " + out;
    assertTrue(out.serviceCalled, "a valid filter must reach the list service; " + ctx);
    assertNull(scopedProblem(endpoint, out.downstreamFilter, userFilter, iam), ctx);
    assertEquals(out.status, 200, ctx);
  }

  /** The controller widens the default-project IAM filter with "or projectExtId eq null". */
  @Test(dataProvider = "endpoints")
  public void defaultProjectIamFilterStaysGrouped(String endpoint) throws Exception {
    String iam = "projectExtId eq '00000000-0000-0000-0000-000000000000'";
    String userFilter = ALERTS.equals(endpoint) ? ALERT_FILTERS[0] : AUDIT_FILTERS[0];
    EvalfwFilterSupport.Outcome out = list(endpoint, userFilter, iam);
    String effective = out.iamAfter != null && out.iamAfter.startsWith(iam) ? out.iamAfter : iam;
    String ctx = endpoint + " $filter=[" + userFilter + "] OdataFilter=[" + effective + "]: " + out;
    assertTrue(out.serviceCalled, ctx);
    assertNull(scopedProblem(endpoint, out.downstreamFilter, userFilter, effective), ctx);
  }

  @DataProvider(name = "endpoints")
  public static Object[][] endpoints() {
    return new Object[][] {{ALERTS}, {AUDITS}};
  }

  @Test(dataProvider = "endpoints")
  public void noIamFilterLeavesUserFilterAlone(String endpoint) throws Exception {
    String userFilter = ALERTS.equals(endpoint) ? ALERT_FILTERS[0] : AUDIT_FILTERS[0];
    EvalfwFilterSupport.Outcome out = list(endpoint, userFilter, null);
    assertTrue(out.serviceCalled, out.toString());
    assertEquals(conjuncts(endpoint, out.downstreamFilter), conjuncts(endpoint, userFilter), out.toString());
  }

  @Test(dataProvider = "endpoints")
  public void iamFilterAloneWhenNoUserFilter(String endpoint) throws Exception {
    EvalfwFilterSupport.Outcome out = list(endpoint, null, IAM_OR);
    assertTrue(out.serviceCalled, out.toString());
    assertTrue(out.downstreamFilter != null, "the IAM filter must still be applied; " + out);
    assertEquals(conjuncts(endpoint, out.downstreamFilter), conjuncts(endpoint, IAM_OR), out.toString());
  }
}
