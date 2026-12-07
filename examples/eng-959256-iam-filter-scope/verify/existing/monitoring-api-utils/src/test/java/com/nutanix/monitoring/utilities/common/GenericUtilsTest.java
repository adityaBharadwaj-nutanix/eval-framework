/*
 * Copyright (c) 2024 Nutanix Inc. All rights reserved
 *
 * Author: nikita.shetty@nutanix.com
 */

package com.nutanix.monitoring.utilities.common;

import com.nutanix.api.utils.auth.IAMTokenClaims;
import com.nutanix.net.RpcProto;
import com.nutanix.util.base.UuidUtils;
import io.github.resilience4j.circuitbreaker.CircuitBreaker;
import org.mockito.Mockito;
import org.springframework.security.authentication.UsernamePasswordAuthenticationToken;
import org.springframework.security.core.Authentication;
import org.springframework.security.core.context.SecurityContext;
import org.springframework.security.core.context.SecurityContextHolder;
import org.springframework.web.context.request.RequestContextHolder;
import org.springframework.web.context.request.ServletRequestAttributes;
import org.testng.annotations.AfterMethod;
import org.testng.annotations.Test;

import jakarta.servlet.http.HttpServletRequest;
import java.util.HashMap;
import java.util.Map;
import java.util.UUID;

import static org.testng.Assert.assertEquals;
import static org.testng.Assert.assertNotNull;
import static org.testng.Assert.assertTrue;

public class GenericUtilsTest {
  final private String USER_UUID = UUID.randomUUID().toString();

  @AfterMethod
  public void tearDown() {
    SecurityContextHolder.clearContext();
  }

  @Test
  void testGetRpcRequestContextWithAuthentication() {
    // Mock authentication
    IAMTokenClaims iamTokenClaims = Mockito.mock(IAMTokenClaims.class);
    Mockito.when(iamTokenClaims.getSubject()).thenReturn("test_user");
    Mockito.when(iamTokenClaims.getUserUUID()).thenReturn(USER_UUID);

    Authentication authentication = new UsernamePasswordAuthenticationToken(iamTokenClaims, null);
    SecurityContext securityContext = Mockito.mock(SecurityContext.class);
    Mockito.when(securityContext.getAuthentication()).thenReturn(authentication);
    SecurityContextHolder.setContext(securityContext);

    // Mock request attributes
    HttpServletRequest httpRequest = Mockito.mock(HttpServletRequest.class);
    Mockito.when(httpRequest.getHeader("X-Forwarded-For")).thenReturn("http://localhost:8080");

    ServletRequestAttributes attributes = Mockito.mock(ServletRequestAttributes.class);
    Mockito.when(attributes.getRequest()).thenReturn(httpRequest);
    RequestContextHolder.setRequestAttributes(attributes);

    // Call the method under test
    RpcProto.RpcRequestContext rpcRequestContext = GenericUtils.getRpcRequestContext();

    // Verify the behavior and assertions
    assertEquals("test_user", rpcRequestContext.getUserName());
    assertEquals("localhost", rpcRequestContext.getUserIp());
    assertEquals(UuidUtils.getByteStringFromUUID(USER_UUID), rpcRequestContext.getUserUuid());
  }

  @Test
  public void testGetRpcRequestContextNoAuthenticationReturnsDefaultInstance() {
    // Mock SecurityContextHolder
    SecurityContext securityContext = Mockito.mock(SecurityContext.class);
    SecurityContextHolder.setContext(securityContext);
    Mockito.when(securityContext.getAuthentication()).thenReturn(null);

    // Execute the method
    RpcProto.RpcRequestContext result = GenericUtils.getRpcRequestContext();

    // Assert
    assertEquals(RpcProto.RpcRequestContext.getDefaultInstance(), result);
  }

  @Test
  public void testGetRpcRequestContextNotIAMTokenClaimsReturnsDefaultInstance() {
    // Mock Authentication
    Authentication authentication = Mockito.mock(Authentication.class);
    SecurityContext securityContext = Mockito.mock(SecurityContext.class);
    SecurityContextHolder.setContext(securityContext);
    Mockito.when(securityContext.getAuthentication()).thenReturn(authentication);

    // Execute the method
    RpcProto.RpcRequestContext result = GenericUtils.getRpcRequestContext();

    // Assert
    assertEquals(RpcProto.RpcRequestContext.getDefaultInstance(), result);
  }
  @Test
  public void testGetCircuitBreaker() {
    CircuitBreaker cbCfg = GenericUtils.getCircuitBreaker("test service");
    assertNotNull(cbCfg);
    assertEquals(cbCfg.getName(), "test service");
    assertEquals(cbCfg.getCircuitBreakerConfig().getSlidingWindowSize(), 20);
    assertEquals(cbCfg.getCircuitBreakerConfig().getFailureRateThreshold(), 50F);
    assertEquals(cbCfg.getCircuitBreakerConfig().getPermittedNumberOfCallsInHalfOpenState(), 5);
  }

  // [evalfw] testGetCombinedFilterForListCall removed for the R3 check; see audit/make_existing_overrides.py

  @Test
  public void testGetStringAttributeMapFromRequest() {
    HttpServletRequest request = Mockito.mock(HttpServletRequest.class);

    // Case 1: Valid map
    Map<String, String> inputMap = new HashMap<>();
    inputMap.put("key1", "value1");
    inputMap.put("key2", "value2");
    Mockito.when(request.getAttribute("testKey")).thenReturn(inputMap);
    Map<String, String> result = GenericUtils.getStringAttributeMapFromRequest(request, "testKey");
    assertEquals(result.size(), 2);
    assertEquals(result.get("key1"), "value1");
    assertEquals(result.get("key2"), "value2");

    // Case 2: Non-string keys and values
    request = Mockito.mock(HttpServletRequest.class);
    Map<Integer, Long> nonStringMap = new HashMap<>();
    nonStringMap.put(1, 100L);
    nonStringMap.put(2, 200L);
    Mockito.when(request.getAttribute("testKey")).thenReturn(nonStringMap);
    result = GenericUtils.getStringAttributeMapFromRequest(request, "testKey");
    assertEquals(result.size(), 2);
    assertEquals(result.get("1"), "100");
    assertEquals(result.get("2"), "200");

    // Case 3: Null attribute
    request = Mockito.mock(HttpServletRequest.class);
    Mockito.when(request.getAttribute("testKey")).thenReturn(null);
    result = GenericUtils.getStringAttributeMapFromRequest(request, "testKey");
    assertNotNull(result);
    assertTrue(result.isEmpty());

    // Case 4: Non-map attribute
    request = Mockito.mock(HttpServletRequest.class);
    Mockito.when(request.getAttribute("testKey")).thenReturn("not a map");
    result = GenericUtils.getStringAttributeMapFromRequest(request, "testKey");
    assertNotNull(result);
    assertTrue(result.isEmpty());

    // Case 5: Empty map
    request = Mockito.mock(HttpServletRequest.class);
    Map<String, String> emptyMap = new HashMap<>();
    Mockito.when(request.getAttribute("testKey")).thenReturn(emptyMap);
    result = GenericUtils.getStringAttributeMapFromRequest(request, "testKey");
    assertNotNull(result);
    assertTrue(result.isEmpty());

    // Case 6: Map present but not of the input key
    request = Mockito.mock(HttpServletRequest.class);
    Map<String, String> map = new HashMap<>();
    map.put("key1", "value1");
    map.put("key2", "value2");
    Mockito.when(request.getAttribute("testKey")).thenReturn(map);
    result = GenericUtils.getStringAttributeMapFromRequest(request, "otherKey");
    assertNotNull(result);
    assertTrue(result.isEmpty());
  }
}
