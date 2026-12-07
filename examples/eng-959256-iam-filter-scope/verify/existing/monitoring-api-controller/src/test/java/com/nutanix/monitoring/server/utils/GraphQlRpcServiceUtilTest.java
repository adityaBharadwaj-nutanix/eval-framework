package com.nutanix.monitoring.server.utils;

import com.nutanix.api.graphql.GraphQlRpcService;
import com.nutanix.api.graphql.exception.GraphQlRpcServiceException;
import com.nutanix.monitoring.utilities.exceptions.MonitoringServiceException;
import com.nutanix.stats_gateway.graphql_interface.GroupsGraphqlInterfaceProto;
import io.github.resilience4j.circuitbreaker.CallNotPermittedException;
import io.github.resilience4j.circuitbreaker.CircuitBreaker;
import org.springframework.mock.web.MockHttpServletRequest;
import org.testng.annotations.AfterMethod;
import org.testng.annotations.BeforeMethod;
import org.testng.annotations.Test;

import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.reset;
import static org.mockito.Mockito.when;
import static org.springframework.http.HttpHeaders.COOKIE;
import static org.testng.Assert.assertEquals;
import static org.testng.Assert.fail;

public class GraphQlRpcServiceUtilTest {
  private static final String CIRCUIT_BREAKER_SERVICE_NAME = "GraphQlRpcServiceTest";
  private static final String graphQlResponseString = "{\"alert\":null}";
  private final String NTNX_IGW_SESSION_VAL = "NTNX_IGW_SESSION=eyJ0eXAiOiJKV1QiLCJhbGciOiJSUzI1NiJ9" +
                                              ".eyJ1c2VyX3Byb2ZpbGUiOiJ7XCJ1c2VybmFtZVwiOiBcImFkbWluXCIsIFwiZG9tYWluXCI6IG51bGwsIFwibGVnYWN5X2FkbWluX2F1dGhvcml0aWVzXCI6IFtcIlJPTEVfVVNFUl9BRE1JTlwiLCBcIlJPTEVfQ0xVU1RFUl9WSUVXRVJcIiwgXCJST0xFX0NMVVNURVJfQURNSU5cIiwgXCJST0xFX01VTFRJQ0xVU1RFUl9BRE1JTlwiXSwgXCJhdXRoZW50aWNhdGVkXCI6IHRydWUsIFwiX3Blcm1hbmVudFwiOiB0cnVlLCBcInJvbGVzXCI6IFtcIlN1cGVyIEFkbWluXCIsIFwiUHJpc20gVmlld2VyXCIsIFwiUHJpc20gQWRtaW5cIl0sIFwib3JpZ190b2tlbl9pc3NfdGltZVwiOiAxNjM1MjgyNjgxLCBcImxvZ191dWlkXCI6IFwiNGYyNDRmNjgtZjYzNC00Y2NkLWFlNjEtZmUxZDc2ZDI2YjJlXCIsIFwidXNlcnR5cGVcIjogXCJsb2NhbFwiLCBcImFwcF9kYXRhXCI6IHt9LCBcImV4cFwiOiAxNjM1Mjg1MjkzLCBcImF1dGhfaW5mb1wiOiB7XCJ1c2VybmFtZVwiOiBcImFkbWluXCIsIFwidXNlcl9ncm91cF91dWlkc1wiOiBudWxsLCBcInNlcnZpY2VfbmFtZVwiOiBudWxsLCBcInRva2VuX2lzc3VlclwiOiBudWxsLCBcInJlbW90ZV9hdXRob3JpemF0aW9uXCI6IG51bGwsIFwicmVtb3RlX2F1dGhfanNvblwiOiBudWxsLCBcInRva2VuX2F1ZGllbmNlXCI6IG51bGwsIFwidXNlcl91dWlkXCI6IFwiMDAwMDAwMDAtMDAwMC0wMDAwLTAwMDAtMDAwMDAwMDAwMDAwXCIsIFwidGVuYW50X3V1aWRcIjogXCIwMDAwMDAwMC0wMDAwLTAwMDAtMDAwMC0wMDAwMDAwMDAwMDBcIn19IiwianRpIjoiYjZhYzkwM2UtYjkxYi0zMThjLWFmZWYtNjA4NDE0OWRlMDY4IiwiaXNzIjoiQXRoZW5hIiwiaWF0IjoxNjM1Mjg1MjY4LCJleHAiOjE2MzUyODYxNjh9.YGB8JoPj9cuw9VWO2-A3EKOW6skpuzx12NmjVlgZGGLakH22xvuuKYUCqxLCF2Z-6cElLmy6uq7YSVA-fC2zX8Yn31evM9zF09WdtV2oh8bQ13DqEUuMsArBHyF1itOBiZGyZrpfUziC2GwFD0J3XI0mPysLIrKYW02MXLOiK--AaHlDDZRxFUZ22BnRaCnNE6wCtYFc-r_fHxdUqhWQyozZzeuZMUfnK-vB3bVk7HK_eKfyCS5HLELxrsfSAW1Gaxt2NaYVoY2Xti7-0Ds5H8n9nZFgOJCbbYnJS5Nhq3r0HDbyyd_04r9FVwYwsdUtljcDkGCrGFAbJKpXBLrS7Q";
  private GraphQlRpcService graphQlRpcService;
  private CircuitBreaker circuitBreaker;
  private GraphQlRpcServiceUtil graphQlRpcServiceUtil;

  @BeforeMethod
  public void setUp() {
    TestUtils.mockHttpServletRequestServiceability();
    graphQlRpcService = mock(GraphQlRpcService.class);
    circuitBreaker = TestUtils.getCircuitBreakerTest(CIRCUIT_BREAKER_SERVICE_NAME);
    graphQlRpcServiceUtil = new GraphQlRpcServiceUtil(graphQlRpcService, circuitBreaker);
  }

  @AfterMethod
  public void tearDown() {
    reset(graphQlRpcService);
    circuitBreaker.reset();
  }

  // [evalfw] testCircuitBreakerClosedToOpen removed for the R3 check; see audit/make_existing_overrides.py

  @Test
  public void testCircuitBreakerLimitReached() throws GraphQlRpcServiceException {
    MockHttpServletRequest request = new MockHttpServletRequest();
    request.addHeader(COOKIE, NTNX_IGW_SESSION_VAL);
    when(graphQlRpcService.executeQuery(any(), any(), any()))
        .thenThrow(new GraphQlRpcServiceException("EntityDb exception!"));
    circuitBreaker.transitionToOpenState();
    final GroupsGraphqlInterfaceProto.GroupsGraphqlArg graphQlParameter =
        GroupsGraphqlInterfaceProto.GroupsGraphqlArg.newBuilder().build();
    GroupsGraphqlInterfaceProto.GroupsGraphqlRet groupsGraphqlRet;

    try {
      groupsGraphqlRet =
          this.graphQlRpcServiceUtil.executeQueryWithCircuitBreaker(graphQlParameter,
                                                                    AlertUtils.createRpcRequestContext(request, true));
      fail("Test scenario should not reach at this point");
    }
    catch (Exception e) {
      assertEquals(CallNotPermittedException.class, e.getClass());
      assertEquals(e.getMessage(), "CircuitBreaker 'GraphQlRpcServiceTest' is OPEN and does not permit further calls");
    }
    assertEquals(circuitBreaker.getState(), CircuitBreaker.State.OPEN);
  }

  @Test
  public void testCircuitBreakerHalfOpenToOpen() throws GraphQlRpcServiceException, InterruptedException {
    MockHttpServletRequest request = new MockHttpServletRequest();
    request.addHeader(COOKIE, NTNX_IGW_SESSION_VAL);
    when(graphQlRpcService.executeQuery(any(), any(), any()))
        .thenThrow(new GraphQlRpcServiceException("EntityDb exception!"));
    circuitBreaker.transitionToOpenState();
    circuitBreaker.transitionToHalfOpenState();
    final GroupsGraphqlInterfaceProto.GroupsGraphqlArg graphQlParameter =
        GroupsGraphqlInterfaceProto.GroupsGraphqlArg.newBuilder().build();
    GroupsGraphqlInterfaceProto.GroupsGraphqlRet groupsGraphqlRet;
    try {
      groupsGraphqlRet =
          this.graphQlRpcServiceUtil.executeQueryWithCircuitBreaker(graphQlParameter,
                                                                    AlertUtils.createRpcRequestContext(request, true));
      fail("Test scenario should not reach at this point");
    }
    catch (Exception e) {
      assertEquals(GraphQlRpcServiceException.class, e.getClass());
      assertEquals(e.getMessage(), "EntityDb exception!");
    }
    assertEquals(circuitBreaker.getState(), CircuitBreaker.State.OPEN);
  }

  @Test
  public void testCircuitBreakerHalfOpenToClosed() throws GraphQlRpcServiceException, MonitoringServiceException,
                                                          InterruptedException {
    MockHttpServletRequest request = new MockHttpServletRequest();
    request.addHeader(COOKIE, NTNX_IGW_SESSION_VAL);
    GroupsGraphqlInterfaceProto.GroupsGraphqlRet ret =
        GroupsGraphqlInterfaceProto.GroupsGraphqlRet.newBuilder().setData(graphQlResponseString).build();
    when(graphQlRpcService.executeQuery(any(), any(), any())).thenReturn(ret);
    circuitBreaker.transitionToOpenState();
    circuitBreaker.transitionToHalfOpenState();
    final GroupsGraphqlInterfaceProto.GroupsGraphqlArg graphQlParameter =
        GroupsGraphqlInterfaceProto.GroupsGraphqlArg.newBuilder().build();
    GroupsGraphqlInterfaceProto.GroupsGraphqlRet groupsGraphqlRet =
        this.graphQlRpcServiceUtil.executeQueryWithCircuitBreaker(graphQlParameter,
                                                                  AlertUtils.createRpcRequestContext(request, true));
    assertEquals(circuitBreaker.getState(), CircuitBreaker.State.CLOSED);
  }
}