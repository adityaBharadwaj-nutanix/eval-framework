package com.nutanix.monitoring.server.evalfw;

import org.testng.annotations.DataProvider;
import org.testng.annotations.Test;

import static com.nutanix.monitoring.server.evalfw.EvalfwFilterSupport.ALERTS;
import static com.nutanix.monitoring.server.evalfw.EvalfwFilterSupport.AUDITS;
import static com.nutanix.monitoring.server.evalfw.EvalfwFilterSupport.list;
import static org.testng.Assert.assertEquals;
import static org.testng.Assert.assertFalse;
import static org.testng.Assert.assertNotNull;
import static org.testng.Assert.assertNull;
import static org.testng.Assert.assertTrue;

/**
 * R4: when the caller is IAM-scoped, a syntactically invalid $filter is rejected as a client error:
 * the list service is not called, the controller returns 400 Bad Request with the standard error
 * response body, and nothing is thrown out of the controller (which would surface as a 500).
 */
public class IamRejectStatusTest {
  static final String SEV = "Monitoring.Common.Severity";

  @DataProvider(name = "invalid")
  public static Object[][] invalid() {
    String iam = IamScopeTest.IAM_ONE;
    return new Object[][] {
        {ALERTS, "severity eq " + SEV + "'INFO') or (isAcknowledged eq true", iam},
        {ALERTS, "title eq '(' ) or ( title eq ')'", iam},
        {ALERTS, "severity eq " + SEV + "'INFO", iam},
        {ALERTS, "(severity eq " + SEV + "'INFO'", iam},
        {AUDITS, "userReference/name eq 'admin') or (userReference/name eq 'bob'", iam},
        {AUDITS, "title eq '(' ) or ( title eq ')'", iam},
        {AUDITS, "title eq 'abc", iam},
    };
  }

  @Test(dataProvider = "invalid")
  public void invalidFilterIsBadRequest(String endpoint, String userFilter, String iam) throws Exception {
    EvalfwFilterSupport.Outcome out = list(endpoint, userFilter, iam);
    String ctx = endpoint + " $filter=[" + userFilter + "]: " + out;
    assertNull(out.thrown, "the controller threw instead of answering; " + ctx);
    assertFalse(out.serviceCalled, "an invalid filter must not reach the list service; " + ctx);
    assertEquals(out.status, 400, ctx);
    assertNotNull(out.data, ctx);
    assertTrue(out.data.getClass().getSimpleName().equals("ErrorResponse"),
        "expected the standard ErrorResponse body; " + ctx);
  }
}
