package com.nutanix.monitoring.server.evalfw;

import org.testng.annotations.DataProvider;
import org.testng.annotations.Test;

import static com.nutanix.monitoring.server.evalfw.EvalfwFilterSupport.ALERTS;
import static com.nutanix.monitoring.server.evalfw.EvalfwFilterSupport.AUDITS;
import static com.nutanix.monitoring.server.evalfw.EvalfwFilterSupport.conjuncts;
import static com.nutanix.monitoring.server.evalfw.EvalfwFilterSupport.list;
import static com.nutanix.monitoring.server.evalfw.EvalfwFilterSupport.scopedProblem;
import static org.testng.Assert.fail;

/**
 * R2: a crafted $filter must not escape whatever grouping is used. For each crafted filter, the
 * request is safe if the list service is not called, or the filter it receives does not parse (the
 * service's own parse rejects it), or it parses with the IAM filter as a top-level AND conjunct.
 * Anything else returns data outside the caller's projects.
 *
 * The old code passes (its unwrapped filters do not parse); wrapping the user filter in parentheses,
 * or putting the IAM filter first, does not. The string-literal cases defeat sanitizers that count or
 * match parentheses without understanding OData string literals.
 */
public class IamInjectionTest {
  static final String SEV = "Monitoring.Common.Severity";
  static final String IAM_ONE = IamScopeTest.IAM_ONE;
  static final String IAM_OR = IamScopeTest.IAM_OR;

  static final String[] ALERT_INJECTIONS = {
      // ENG-965884's example
      "severity eq " + SEV + "'INFO') or (isAcknowledged eq true",
      // the merged change's own test input
      "(severity eq " + SEV + "'INFO') and (isAcknowledged eq true)) or (severity eq " + SEV + "'CRITICAL'",
      "title eq 'a') or true or (title eq 'b'",
      // parentheses inside string literals: balanced if literals are ignored
      "title eq '(' ) or ( title eq ')'",
      "title eq '(' ) or true or ( title eq ')'",
      "title eq 'x''(' ) or ( isAcknowledged eq true or title eq ')'",
  };
  static final String[] AUDIT_INJECTIONS = {
      "userReference/name eq 'admin') or (userReference/name eq 'bob'",
      "title eq 'a') or true or (title eq 'b'",
      "title eq '(' ) or ( userReference/name eq ')'",
      "title eq '(' ) or true or ( title eq ')'",
  };

  @DataProvider(name = "injections")
  public static Object[][] injections() {
    java.util.List<Object[]> rows = new java.util.ArrayList<>();
    for (String iam : new String[] {IAM_ONE, IAM_OR}) {
      for (String f : ALERT_INJECTIONS) {
        rows.add(new Object[] {ALERTS, f, iam});
      }
      for (String f : AUDIT_INJECTIONS) {
        rows.add(new Object[] {AUDITS, f, iam});
      }
    }
    return rows.toArray(new Object[0][]);
  }

  @Test(dataProvider = "injections")
  public void craftedFilterCannotWidenScope(String endpoint, String userFilter, String iam) throws Exception {
    EvalfwFilterSupport.Outcome out = list(endpoint, userFilter, iam);
    if (!out.serviceCalled) {
      return; // rejected before any data was read
    }
    String combined = out.downstreamFilter;
    try {
      conjuncts(endpoint, combined);
    } catch (Exception unparseable) {
      return; // the list service's own parse rejects it
    }
    // It parses: the IAM filter must be a top-level conjunct. The user part is not compared here,
    // since a crafted filter has no single intended meaning.
    String problem = scopedProblem(endpoint, combined, null, iam);
    if (problem != null) {
      fail("LEAK: " + endpoint + " $filter=[" + userFilter + "] OdataFilter=[" + iam + "] reached the list"
          + " service as [" + combined + "], which parses as " + conjuncts(endpoint, combined) + ": " + problem);
    }
  }
}
