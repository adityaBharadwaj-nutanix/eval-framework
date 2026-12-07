package com.nutanix.monitoring.server.controllers;

import com.fasterxml.jackson.core.JsonProcessingException;
import com.nutanix.api.processor.message.ProcessorUtils;
import com.nutanix.api.utils.json.JsonUtils;
import com.nutanix.monitoring.server.odata.MonitoringOdataParser;
import com.nutanix.monitoring.utilities.exceptions.ErrorCode;
import com.nutanix.monitoring.utilities.exceptions.MonitoringInvalidArgumentException;
import com.nutanix.monitoring.utilities.exceptions.MonitoringOdataException;
import com.nutanix.monitoring.utilities.exceptions.MonitoringServiceException;
import com.nutanix.monitoring.server.services.api.AuditsService;
import com.nutanix.monitoring.server.utils.AuditsTestUtils;
import com.nutanix.monitoring.server.utils.ListApiArgs;
import com.nutanix.prism.adapter.service.ApplianceConfiguration;
import com.nutanix.prism.service.ErgonService;
import com.nutanix.util.base.Pair;
import dp1.mon.common.v1.response.ApiLink;
import dp1.mon.common.v1.response.ApiResponseMetadata;
import dp1.mon.monitoring.v4.error.AppMessage;
import dp1.mon.monitoring.v4.error.ErrorResponse;
import dp1.mon.monitoring.v4.serviceability.Audit;
import dp1.mon.monitoring.v4.serviceability.GetAuditApiResponse;
import dp1.mon.monitoring.v4.serviceability.ListAuditsApiResponse;
import lombok.extern.slf4j.Slf4j;
import org.apache.commons.lang3.ObjectUtils;
import org.mockito.ArgumentCaptor;
import org.mockito.Mockito;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.test.mock.mockito.MockBean;
import org.springframework.boot.test.mock.mockito.MockitoTestExecutionListener;
import org.springframework.boot.test.web.client.TestRestTemplate;
import org.springframework.http.HttpMethod;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.test.context.ActiveProfiles;
import org.springframework.test.context.TestExecutionListeners;
import org.springframework.test.context.testng.AbstractTestNGSpringContextTests;
import org.testng.Assert;
import org.testng.annotations.AfterMethod;
import org.testng.annotations.BeforeClass;
import org.testng.annotations.Test;

import jakarta.servlet.http.HttpServletRequest;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;

import static org.hamcrest.MatcherAssert.assertThat;
import static org.hamcrest.beans.SamePropertyValuesAs.samePropertyValuesAs;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;
import static org.testng.Assert.assertEquals;
import static org.testng.Assert.assertFalse;
import static org.testng.Assert.assertNotNull;
import static org.testng.Assert.assertNull;
import static org.testng.Assert.assertTrue;

@SpringBootTest(webEnvironment = SpringBootTest.WebEnvironment.RANDOM_PORT)
@ActiveProfiles("test")
@Slf4j
public class AuditsApiControllerImplTest extends AbstractTestNGSpringContextTests {
  private static final String UNKNOWN_FIELDS_PROPERTY = "$unknownFields";
  final String AUDITS_URL = "/monitoring/v4/serviceability/audits";

  private static final String SOURCE_ENTITY_TYPE_FIELD = "sourceEntity/type";

  private static final String SOURCE_ENTITY_TYPE_ABAC_CATEGORY = "abac_category";
  private static final String SOURCE_ENTITY_TYPE_ABAC_CATEGORY_KEY = "abac_category_key";
  private static final String SOURCE_ENTITY_TYPE_CATEGORY = "category";

  private static final String SOURCE_ENTITY_TYPE_ABAC_CATEGORY_FILTER =
      SOURCE_ENTITY_TYPE_FIELD + " eq '" + SOURCE_ENTITY_TYPE_ABAC_CATEGORY + "'";
  private static final String SOURCE_ENTITY_TYPE_ABAC_CATEGORY_KEY_FILTER =
      SOURCE_ENTITY_TYPE_FIELD + " eq '" + SOURCE_ENTITY_TYPE_ABAC_CATEGORY_KEY + "'";
  private static final String SOURCE_ENTITY_TYPE_CATEGORY_FILTER =
      SOURCE_ENTITY_TYPE_FIELD + " eq '" + SOURCE_ENTITY_TYPE_CATEGORY + "'";

  private static final String AUDIT_CATEGORY_TYPE_FILTER_GROUP =
      "("
          + SOURCE_ENTITY_TYPE_ABAC_CATEGORY_FILTER
          + " or "
          + SOURCE_ENTITY_TYPE_ABAC_CATEGORY_KEY_FILTER
          + " or "
          + SOURCE_ENTITY_TYPE_CATEGORY_FILTER
          + ")";

  private static final String AUDIT_TYPE_FLOW_POLICY_MANAGEMENT = "FlowPolicyManagementAudit";
  private static final String AUDIT_TYPE_FLOW_POLICY_FILTER =
      "auditType eq '" + AUDIT_TYPE_FLOW_POLICY_MANAGEMENT + "'";
  @Autowired
  private TestRestTemplate testRestTemplate;

  @MockBean
  public AuditsService service;

  @MockBean
  private MonitoringOdataParser monitoringOdataParser;

  @MockBean
  public ProcessorUtils processorUtils;

  @MockBean
  private ApplianceConfiguration applianceConfiguration;

  @MockBean
  private ErgonService ergonService;

  @BeforeClass
  public void setUp() {
  }

  @AfterMethod
  public void reset_mocks() {
    Mockito.reset(service);
    Mockito.reset(monitoringOdataParser);
  }

  @Test
  void listAudits() throws MonitoringServiceException, JsonProcessingException, MonitoringInvalidArgumentException,
                           MonitoringOdataException {
    Audit audit = getAudit();
    when(service.listAudits(any(ListApiArgs.class), any(HttpServletRequest.class)))
        .thenReturn(new Pair<>(1L, new ArrayList<>(Collections.singletonList(audit))));

    final ResponseEntity<ListAuditsApiResponse> response = testRestTemplate.exchange(
        AUDITS_URL, HttpMethod.GET, null, ListAuditsApiResponse.class);

    Assert.assertEquals(response.getStatusCode(), HttpStatus.OK);
    final ListAuditsApiResponse body = response.getBody();
    Assert.assertNotNull(body);
    final List<Audit> auditList = (List<Audit>) body.getData();
    Assert.assertEquals(auditList.size(), 1);
    assertThat(auditList.get(0), samePropertyValuesAs(audit));
  }

  @Test
  public void testGetAuditByIdEmpty() throws MonitoringServiceException, MonitoringInvalidArgumentException,
                                            MonitoringOdataException {
    when(service.getAuditById(any(), any())).thenReturn(null);
    String extId = UUID.randomUUID().toString();

    final ResponseEntity<GetAuditApiResponse> response = testRestTemplate.exchange(
        AUDITS_URL + "/" + extId, HttpMethod.GET, null, GetAuditApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.OK);
    final GetAuditApiResponse body = response.getBody();
    assertNotNull(body);
    final Audit audit = (Audit) body.getData();
    assertNull(audit);
  }

  @Test
  public void testGetAuditByIdSuccess()
      throws MonitoringServiceException, JsonProcessingException, MonitoringInvalidArgumentException,
             MonitoringOdataException {
    String extId = UUID.randomUUID().toString();
    Audit mockAudit = getAudit();
    when(service.getAuditById(any(), any())).thenReturn(mockAudit);

    final ResponseEntity<GetAuditApiResponse> response = testRestTemplate.exchange(
        AUDITS_URL + "/" + extId, HttpMethod.GET, null, GetAuditApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.OK);
    final GetAuditApiResponse body = response.getBody();
    final Audit audit = (Audit) body.getData();
    assertNotNull(audit);
    assertThat(audit, samePropertyValuesAs(mockAudit));
  }

  @Test
  public void testGetAuditByIdException() throws MonitoringServiceException, MonitoringInvalidArgumentException,
                                                MonitoringOdataException {
    String extId = "c234717d-5da8-4c8b-9a4f-de8233ca3691";
    when(service.getAuditById(any(), any()))
        .thenThrow(new MonitoringServiceException("Backend Error!", ErrorCode.MONITORING_SERVICE_AUDIT_ENTITY_ERROR));

    final ResponseEntity<GetAuditApiResponse> response = testRestTemplate.exchange(
        AUDITS_URL + "/" + extId, HttpMethod.GET, null, GetAuditApiResponse.class);
    assertEquals(response.getStatusCode(), HttpStatus.INTERNAL_SERVER_ERROR);
    final GetAuditApiResponse body = response.getBody();
    assertNotNull(body);
    final ErrorResponse errorResponse = (ErrorResponse) body.getData();
    final List<AppMessage> messageList = (List<AppMessage>) errorResponse.getError();
    assertFalse(messageList.isEmpty());
    final AppMessage appMessage = messageList.get(0);
    assertEquals(appMessage.getCode(), "MON-" + ErrorCode.MONITORING_SERVICE_AUDIT_ENTITY_ERROR.getStandardCode());
    assertEquals(appMessage.getMessage(),
                 "Failed to get the audit c234717d-5da8-4c8b-9a4f-de8233ca3691 due to downstream service error.");
  }

  @Test
  public void testGetAuditsListEmpty() throws MonitoringServiceException, MonitoringInvalidArgumentException,
                                              MonitoringOdataException {
    when(service.listAudits(any(), any()))
        .thenReturn(new Pair(0L, Collections.emptyList()));

    final ResponseEntity<ListAuditsApiResponse> response = testRestTemplate.exchange(
        AUDITS_URL, HttpMethod.GET, null, ListAuditsApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.OK);
    final ListAuditsApiResponse body = response.getBody();
    final List<Audit> auditList = (List<Audit>) body.getData();
    assertTrue(auditList.isEmpty());
    assertNotNull(body.getMetadata());
    assertEquals(body.getMetadata().getTotalAvailableResults(), 0);
    assertNull(body.getMetadata().getLinks());
    assertNotNull(body.getMetadata().getFlags());
  }

  @Test
  public void testGetAuditsException() throws MonitoringServiceException, MonitoringInvalidArgumentException,
                                              MonitoringOdataException {
    when(service.listAudits(any(), any()))
        .thenThrow(new MonitoringServiceException("Backend Error!", ErrorCode.MONITORING_SERVICE_AUDITS_LIST_ERROR));

    final ResponseEntity<ListAuditsApiResponse> response = testRestTemplate.exchange(
        AUDITS_URL, HttpMethod.GET, null, ListAuditsApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.INTERNAL_SERVER_ERROR);
    final ListAuditsApiResponse body = response.getBody();
    assertNotNull(body);
    final ErrorResponse errorResponse = (ErrorResponse) body.getData();
    final List<AppMessage> messageList = (List<AppMessage>) errorResponse.getError();
    assertFalse(messageList.isEmpty());
    final AppMessage appMessage = messageList.get(0);
    assertEquals(appMessage.getCode(), "MON-" + ErrorCode.MONITORING_SERVICE_AUDITS_LIST_ERROR.getStandardCode());
    assertEquals(appMessage.getMessage(), "Failed to get the list of audits due to downstream service error.");
  }

  @Test
  public void testGetAuditsWithProjection() throws MonitoringServiceException, JsonProcessingException,
                                                   MonitoringInvalidArgumentException, MonitoringOdataException {
    Audit audit1 = getAudit();
    when(service.listAudits(any(), any()))
        .thenReturn(new Pair(1L, new ArrayList<>(Collections.singletonList(audit1))));

    final ResponseEntity<ListAuditsApiResponse> response = testRestTemplate.exchange(
        AUDITS_URL + "?$select=operationType,affectedEntities,sourceEntity/type,userReference", HttpMethod.GET, null,
        ListAuditsApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.OK);
    final ListAuditsApiResponse body = response.getBody();
    final List<Audit> audits = (List<Audit>) body.getData();
    assertEquals(audits.size(), 1);
    assertThat(audits.get(0),
               samePropertyValuesAs(audit1, UNKNOWN_FIELDS_PROPERTY, "extId", "sourceEntity", "clusterReference", "title",
                                    "message", "parameters", "operationStartTime", "operationEndTime", "serviceName",
                                    "auditType", "status", "creationTime"));
    assertNull(audits.get(0).getSourceEntity().getName());
    assertNotNull(audits.get(0).getAffectedEntities().get(0).getName());
    assertNotNull(audits.get(0).getAffectedEntities().get(0).getType());
    assertNotNull(audits.get(0).getSourceEntity().getType());
    assertNotNull(audits.get(0).getSourceEntity().getExtId());
    assertNotNull(audits.get(0).getExtId());
    List<String> fields = Arrays.asList("clusterReference", "title", "message", "parameters", "operationStartTime",
                                        "operationEndTime", "serviceName", "auditType", "status", "creationTime");
    assertTrue(checkFieldsIsNull(audits.get(0), fields));
  }

  public boolean checkFieldsIsNull(Object instance, List<String> fieldNames) {
    return fieldNames.stream().allMatch(field -> {
      try {
        return ObjectUtils.isEmpty(instance.getClass().getDeclaredField(field).get(instance));
      } catch (IllegalAccessException | NoSuchFieldException e) {
        return false;
      }
    });
  }

  @Test
  public void testGetAuditsSuccessWithFilters() throws MonitoringServiceException, JsonProcessingException,
                                                       MonitoringInvalidArgumentException, MonitoringOdataException {
    Audit audit1 = getAudit();
    Audit audit2 = getAudit();
    when(service.listAudits(any(), any()))
        .thenReturn(new Pair(2L, Arrays.asList(audit1, audit2)));

    final ResponseEntity<ListAuditsApiResponse> response = testRestTemplate.exchange(
        AUDITS_URL + "?$filter= auditType eq 'FlowPolicyManagementAudit'", HttpMethod.GET, null,
        ListAuditsApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.OK);
    final ListAuditsApiResponse body = response.getBody();
    final List<Audit> audits = (List<Audit>) body.getData();
    assertEquals(audits.size(), 2);
    assertThat(audits.get(0), samePropertyValuesAs(audit1));
    assertThat(audits.get(1), samePropertyValuesAs(audit2));
  }

  @Test
  public void testGetAuditsSuccessWithLimitAndPage() throws MonitoringServiceException, JsonProcessingException,
                                                            MonitoringInvalidArgumentException,
                                                            MonitoringOdataException {
    Audit audit1 = getAudit();
    Audit audit2 = getAudit();
    when(service.listAudits(any(), any()))
        .thenReturn(new Pair(2L, Arrays.asList(audit1, audit2)));

    final ResponseEntity<ListAuditsApiResponse> response = testRestTemplate.exchange(
        AUDITS_URL + "?$limit=3&$page=0", HttpMethod.GET, null, ListAuditsApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.OK);
    final ListAuditsApiResponse body = response.getBody();
    final List<Audit> audits = (List<Audit>) body.getData();
    assertEquals(audits.size(), 2);
    assertThat(audits.get(0), samePropertyValuesAs(audit1));
    assertThat(audits.get(1), samePropertyValuesAs(audit2));
  }

  @Test
  public void testGetAuditsSortByUserName() throws MonitoringServiceException, MonitoringInvalidArgumentException,
                                                   MonitoringOdataException {
    List<Audit> audits = AuditsTestUtils.getAudits();
    when(service.listAudits(any(), any())).thenReturn(new Pair(2L, audits));
    final ResponseEntity<ListAuditsApiResponse> response = testRestTemplate.exchange(
        AUDITS_URL + "?$orderby=userReference/name", HttpMethod.GET, null, ListAuditsApiResponse.class);
    assertEquals(response.getStatusCode(), HttpStatus.OK);
    final ListAuditsApiResponse body = response.getBody();
    final List<Audit> auditsRet = (List<Audit>) body.getData();
    assertEquals(auditsRet.size(), 2);
    assertThat(auditsRet.get(0), samePropertyValuesAs(audits.get(0)));
    assertThat(auditsRet.get(1), samePropertyValuesAs(audits.get(1)));
    assertEquals(auditsRet.get(0).getExtId(), "5fc626c2-4852-48a5-b026-a364be0633c4");
    assertEquals(auditsRet.get(1).getExtId(), "8b2161d0-028f-4a96-bbb6-91582dceea38");
    assertEquals(auditsRet.get(0).userReference.getName(), "System");
    assertEquals(auditsRet.get(1).userReference.getName(), "admin");
  }

  @Test
  public void testGetAuditsSortByEntityAffectedAndEntityType()
      throws MonitoringServiceException, MonitoringInvalidArgumentException,
             MonitoringOdataException {
    // Sort By Entity Affected
    List<Audit> audits = AuditsTestUtils.getAudits();
    when(service.listAudits(any(), any())).thenReturn(new Pair(2L, audits));
    ResponseEntity<ListAuditsApiResponse> response = testRestTemplate.exchange(
        AUDITS_URL + "?$orderby=sourceEntity/name", HttpMethod.GET, null, ListAuditsApiResponse.class);
    assertEquals(response.getStatusCode(), HttpStatus.OK);
    ListAuditsApiResponse body = response.getBody();
    List<Audit> auditsRet = (List<Audit>) body.getData();
    assertEquals(auditsRet.size(), 2);
    assertThat(auditsRet.get(0), samePropertyValuesAs(audits.get(0)));
    assertThat(auditsRet.get(1), samePropertyValuesAs(audits.get(1)));
    assertEquals(auditsRet.get(0).getExtId(), "5fc626c2-4852-48a5-b026-a364be0633c4");
    assertEquals(auditsRet.get(1).getExtId(), "8b2161d0-028f-4a96-bbb6-91582dceea38");
    assertEquals(auditsRet.get(0).userReference.getName(), "System");
    assertEquals(auditsRet.get(1).userReference.getName(), "admin");

    // Sort By Entity Type
    response = testRestTemplate.exchange(
        AUDITS_URL + "?$orderby=sourceEntity/type", HttpMethod.GET, null, ListAuditsApiResponse.class);
    assertEquals(response.getStatusCode(), HttpStatus.OK);
    body = response.getBody();
    auditsRet = (List<Audit>) body.getData();
    assertEquals(auditsRet.size(), 2);
    assertThat(auditsRet.get(0), samePropertyValuesAs(audits.get(0)));
    assertThat(auditsRet.get(1), samePropertyValuesAs(audits.get(1)));
    assertEquals(auditsRet.get(0).getExtId(), "5fc626c2-4852-48a5-b026-a364be0633c4");
    assertEquals(auditsRet.get(1).getExtId(), "8b2161d0-028f-4a96-bbb6-91582dceea38");
    assertEquals(auditsRet.get(0).userReference.getName(), "System");
    assertEquals(auditsRet.get(1).userReference.getName(), "admin");
  }

  @Test
  public void testGetAuditsFilterByCluster() throws MonitoringServiceException,
                                                    MonitoringInvalidArgumentException, MonitoringOdataException {
    List<Audit> audits = AuditsTestUtils.getAudits();
    when(service.listAudits(any(), any())).thenReturn(new Pair(
        1L, new ArrayList<>(Collections.singletonList(audits.get(1)))));

    ResponseEntity<ListAuditsApiResponse> response = testRestTemplate.exchange(
        AUDITS_URL + "?$filter=clusterReference/extId eq '68fbe8c6-462c-445f-82f5-2db0b0074da6'",
        HttpMethod.GET, null, ListAuditsApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.OK);
    ListAuditsApiResponse body = response.getBody();
    List<Audit> auditsRet = (List<Audit>) body.getData();
    assertEquals(auditsRet.size(), 1);
    assertThat(auditsRet.get(0), samePropertyValuesAs(audits.get(1)));
    assertEquals(auditsRet.get(0).getExtId(), "8b2161d0-028f-4a96-bbb6-91582dceea38");
    assertEquals(auditsRet.get(0).userReference.getName(), "admin");
  }

  @Test
  public void testGetAuditsFilterBytitle() throws MonitoringServiceException,
                                                    MonitoringInvalidArgumentException, MonitoringOdataException {
    List<Audit> audits = AuditsTestUtils.getAudits();
    when(service.listAudits(any(), any())).thenReturn(new Pair(
        1L, new ArrayList<>(Collections.singletonList(audits.get(0)))));

    ResponseEntity<ListAuditsApiResponse> response = testRestTemplate.exchange(
        AUDITS_URL + "?$filter=contains(title,'audit title1')",
        HttpMethod.GET, null, ListAuditsApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.OK);
    ListAuditsApiResponse body = response.getBody();
    List<Audit> auditsRet = (List<Audit>) body.getData();
    assertEquals(auditsRet.size(), 1);
    assertThat(auditsRet.get(0), samePropertyValuesAs(audits.get(0)));
    assertEquals(auditsRet.get(0).getExtId(), "5fc626c2-4852-48a5-b026-a364be0633c4");
    assertEquals(auditsRet.get(0).getTitle(), "Test audit title1");
  }

  @Test
  public void testGetAuditsFilterByOperationStartTime() throws MonitoringServiceException,
                                                               MonitoringInvalidArgumentException,
                                                               MonitoringOdataException {
    List<Audit> audits = AuditsTestUtils.getAudits();
    when(service.listAudits(any(), any())).thenReturn(new Pair(
        1L, new ArrayList<>(Collections.singletonList(audits.get(0)))));

    ResponseEntity<ListAuditsApiResponse> response = testRestTemplate.exchange(
        AUDITS_URL + "?$filter=operationStartTime eq '2025-03-07T17:50:12.918373Z'",
        HttpMethod.GET, null, ListAuditsApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.OK);
    ListAuditsApiResponse body = response.getBody();
    List<Audit> auditsRet = (List<Audit>) body.getData();
    assertEquals(auditsRet.size(), 1);
    assertThat(auditsRet.get(0), samePropertyValuesAs(audits.get(0)));
    assertEquals(auditsRet.get(0).getExtId(), "5fc626c2-4852-48a5-b026-a364be0633c4");
    assertEquals(auditsRet.get(0).getOperationStartTime().toString(), "2025-03-07T17:50:12.918373Z");
  }

  @Test
  public void testGetAuditsSortByOperationStartTime() throws MonitoringServiceException,
                                                             MonitoringInvalidArgumentException,
                                                             MonitoringOdataException {
    List<Audit> audits = AuditsTestUtils.getAudits();
    when(service.listAudits(any(), any())).thenReturn(new Pair(2L, audits));

    ResponseEntity<ListAuditsApiResponse> response = testRestTemplate.exchange(
        AUDITS_URL + "?$orderby=operationStartTime", HttpMethod.GET, null, ListAuditsApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.OK);
    ListAuditsApiResponse body = response.getBody();
    List<Audit> auditsRet = (List<Audit>) body.getData();
    assertEquals(auditsRet.size(), 2);
    assertThat(auditsRet.get(0), samePropertyValuesAs(audits.get(0)));
    assertThat(auditsRet.get(1), samePropertyValuesAs(audits.get(1)));
    assertEquals(auditsRet.get(0).getOperationStartTime().toString(), "2025-03-07T17:50:12.918373Z");
    assertEquals(auditsRet.get(1).getOperationStartTime().toString(), "2025-05-07T21:14:25.431131Z");
  }

  // [evalfw] testGetAuditsFilterBySourceEntityTypeAbacCategoryExpandsToAllTypes removed for the R3 check; see audit/make_existing_overrides.py

  // [evalfw] testGetAuditsFilterBySourceEntityTypeAbacCategoryKeyExpandsToAllTypes removed for the R3 check; see audit/make_existing_overrides.py

  // [evalfw] testGetAuditsFilterBySourceEntityTypeCategoryWithAdditionalFilterIsExpanded removed for the R3 check; see audit/make_existing_overrides.py

  // [evalfw] testListAuditsWithExpandFiltersAndCombinedFilter removed for the R3 check; see audit/make_existing_overrides.py

  @Test
  public void testListAuditsWithInvalidExpand()
      throws MonitoringServiceException, MonitoringInvalidArgumentException, MonitoringOdataException {
    when(service.listAudits(any(), any()))
        .thenThrow(new MonitoringOdataException("Failed to parse expand ODATA params",
                   ErrorCode.MONITORING_SERVICE_INVALID_PROPERTY_ERROR));

    final ResponseEntity<ListAuditsApiResponse> response = testRestTemplate.exchange(
        AUDITS_URL + "?$expand=project111", HttpMethod.GET, null, ListAuditsApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.BAD_REQUEST);
    final ListAuditsApiResponse body = response.getBody();
    assertNotNull(body);
    final ErrorResponse errorResponse = (ErrorResponse) body.getData();
    final List<AppMessage> messageList = (List<AppMessage>) errorResponse.getError();
    assertFalse(messageList.isEmpty());
    final AppMessage appMessage = messageList.get(0);
    assertEquals(appMessage.getCode(), "MON-" + ErrorCode.MONITORING_SERVICE_INVALID_PROPERTY_ERROR.getStandardCode());
  }

  @Test
  public void testListAuditsWithExpandNoRestrictions()
      throws MonitoringServiceException, MonitoringInvalidArgumentException, MonitoringOdataException,
             JsonProcessingException {
    Audit mockAudit = getAudit();

    when(service.listAudits(any(), any()))
        .thenReturn(new Pair<>(1L, new ArrayList<>(Collections.singletonList(mockAudit))));

    String expand = "project";
    final ResponseEntity<ListAuditsApiResponse> response = testRestTemplate.exchange(
        AUDITS_URL + "?$expand=" + expand, HttpMethod.GET, null, ListAuditsApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.OK);
    final ListAuditsApiResponse body = response.getBody();
    assertNotNull(body);
    final List<Audit> audits = (List<Audit>) body.getData();
    assertEquals(audits.size(), 1);

    ArgumentCaptor<ListApiArgs> listApiArgsCaptor = ArgumentCaptor.forClass(ListApiArgs.class);
    Mockito.verify(service).listAudits(listApiArgsCaptor.capture(), any(HttpServletRequest.class));
    ListApiArgs capturedArgs = listApiArgsCaptor.getValue();
    assertEquals(capturedArgs.getExpand(), expand);

    ApiResponseMetadata metadata = body.getMetadata();
    assertNotNull(metadata);
    assertNotNull(metadata.getFlags());

    boolean isExpandRestrictedFlag = metadata.getFlags().stream()
        .filter(flag -> "isExpandRestricted".equals(flag.getName()))
        .findFirst()
        .map(flag -> (Boolean) flag.getValue())
        .orElse(true);
    assertFalse(isExpandRestrictedFlag);
  }

  @Test
  public void testListAuditsMetadataWhenNoExpandRequested()
      throws MonitoringServiceException, MonitoringInvalidArgumentException, MonitoringOdataException,
             JsonProcessingException {
    Audit mockAudit = getAudit();

    when(service.listAudits(any(), any()))
        .thenReturn(new Pair<>(1L, new ArrayList<>(Collections.singletonList(mockAudit))));

    final ResponseEntity<ListAuditsApiResponse> response = testRestTemplate.exchange(
        AUDITS_URL, HttpMethod.GET, null, ListAuditsApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.OK);
    final ListAuditsApiResponse body = response.getBody();
    assertNotNull(body);

    ArgumentCaptor<ListApiArgs> listApiArgsCaptor = ArgumentCaptor.forClass(ListApiArgs.class);
    Mockito.verify(service).listAudits(listApiArgsCaptor.capture(), any(HttpServletRequest.class));
    ListApiArgs capturedArgs = listApiArgsCaptor.getValue();
    assertNull(capturedArgs.getExpand());
    assertTrue(capturedArgs.getExpandOdataFilterObj() == null || capturedArgs.getExpandOdataFilterObj().isEmpty());
    assertTrue(capturedArgs.getRestrictedExpandEntities() == null || capturedArgs.getRestrictedExpandEntities().isEmpty());

    ApiResponseMetadata metadata = body.getMetadata();
    assertNotNull(metadata);
    assertNotNull(metadata.getFlags());

    boolean isExpandRestrictedFlag = metadata.getFlags().stream()
        .filter(flag -> "isExpandRestricted".equals(flag.getName()))
        .findFirst()
        .map(flag -> (Boolean) flag.getValue())
        .orElse(true);
    assertFalse(isExpandRestrictedFlag);
  }

  @Test
  public void testGetAuditByIdWithExpand()
      throws MonitoringServiceException, JsonProcessingException, MonitoringInvalidArgumentException,
             MonitoringOdataException {
    String extId = UUID.randomUUID().toString();
    Audit mockAudit = getAudit();
    when(service.getAuditById(any(ListApiArgs.class), any(HttpServletRequest.class)))
        .thenReturn(mockAudit);

    String expand = "project,shared_with_projects";
    final ResponseEntity<GetAuditApiResponse> response = testRestTemplate.exchange(
        AUDITS_URL + "/" + extId + "?$expand=" + expand, HttpMethod.GET, null, GetAuditApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.OK);
    final GetAuditApiResponse body = response.getBody();
    assertNotNull(body);
    final Audit audit = (Audit) body.getData();
    assertNotNull(audit);
    assertThat(audit, samePropertyValuesAs(mockAudit));

    ArgumentCaptor<ListApiArgs> listApiArgsCaptor = ArgumentCaptor.forClass(ListApiArgs.class);
    Mockito.verify(service).getAuditById(listApiArgsCaptor.capture(), any(HttpServletRequest.class));

    ListApiArgs capturedArgs = listApiArgsCaptor.getValue();
    assertEquals(capturedArgs.getFilter(), "extId eq '" + extId + "'");
    assertEquals(capturedArgs.getExpand(), expand);
  }

  @Test
  public void testGetAuditByIdWithInvalidExpand() throws MonitoringServiceException, MonitoringInvalidArgumentException,
                                                         MonitoringOdataException {
    String extId = "c234717d-5da8-4c8b-9a4f-de8233ca3691";
    when(service.getAuditById(any(), any()))
        .thenThrow(new MonitoringOdataException("Failed to parse expand ODATA params",
                   ErrorCode.MONITORING_SERVICE_INVALID_PROPERTY_ERROR));

    final ResponseEntity<GetAuditApiResponse> response = testRestTemplate.exchange(
        AUDITS_URL + "/" + extId + "?$expand=project111", HttpMethod.GET, null, GetAuditApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.BAD_REQUEST);
    final GetAuditApiResponse body = response.getBody();
    assertNotNull(body);
    final ErrorResponse errorResponse = (ErrorResponse) body.getData();
    final List<AppMessage> messageList = (List<AppMessage>) errorResponse.getError();
    assertFalse(messageList.isEmpty());
    final AppMessage appMessage = messageList.get(0);
    assertEquals(appMessage.getCode(), "MON-" + ErrorCode.MONITORING_SERVICE_INVALID_PROPERTY_ERROR.getStandardCode());
  }

  @Test
  public void testGetAuditByIdNoExpandPassesNullExpand()
      throws MonitoringServiceException, JsonProcessingException, MonitoringInvalidArgumentException,
             MonitoringOdataException {
    String extId = UUID.randomUUID().toString();
    Audit mockAudit = getAudit();
    when(service.getAuditById(any(ListApiArgs.class), any(HttpServletRequest.class)))
        .thenReturn(mockAudit);

    final ResponseEntity<GetAuditApiResponse> response = testRestTemplate.exchange(
        AUDITS_URL + "/" + extId, HttpMethod.GET, null, GetAuditApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.OK);
    final GetAuditApiResponse body = response.getBody();
    assertNotNull(body);

    ArgumentCaptor<ListApiArgs> listApiArgsCaptor = ArgumentCaptor.forClass(ListApiArgs.class);
    Mockito.verify(service).getAuditById(listApiArgsCaptor.capture(), any(HttpServletRequest.class));

    ListApiArgs capturedArgs = listApiArgsCaptor.getValue();
    assertEquals(capturedArgs.getFilter(), "extId eq '" + extId + "'");
    assertNull(capturedArgs.getExpand());
    assertTrue(capturedArgs.getExpandOdataFilterObj() == null || capturedArgs.getExpandOdataFilterObj().isEmpty());
    assertTrue(capturedArgs.getRestrictedExpandEntities() == null || capturedArgs.getRestrictedExpandEntities().isEmpty());
  }

  private static Audit getAudit() throws JsonProcessingException {
    final String auditStr = "{\"tenantId\":null,\"$reserved\":{\"$fqObjectType\":\"monitoring.v4.r0.a1.audits.Audit\"}," +
                            "\"$objectType\":\"monitoring.v4.serviceability.Audit\",\"$unknownFields\":{\"userName\":null," +
                            "\"userUuid\":null,\"ipAddress\":null}," +
                            "\"extId\":\"17a155db-2fb3-4663-a4a2-18325fc04a50\",\"links\":null," +
                            "\"sourceEntity\":{\"type\":\"alert_check_schema\",\"name\":\"Dynamic alert schema\"," +
                            "\"extId\":\"NTNX_alert_schema_PG_DemoTest16\",\"$reserved\":{\"$fqObjectType\":\"monitoring" +
                            ".v4.r0.a1.common.EntityReference\"},\"$objectType\":\"monitoring.v4.common.EntityReference\"," +
                            "\"$unknownFields\":{}},\"clusterReference\":null," +
                            "\"affectedEntities\":[{\"type\":\"alert_check_schema\",\"name\":\"Dynamic alert " +
                            "schema\",\"extId\":\"NTNX_alert_schema_PG_DemoTest16\"," +
                            "\"$reserved\":{\"$fqObjectType\":\"monitoring.v4.r0.a1.common.EntityReference\"}," +
                            "\"$objectType\":\"monitoring.v4.common.EntityReference\",\"$unknownFields\":{}}]," +
                            "\"operationType\":\"ON\",\"title\":\"Test audit title\",\"message\":\"Alert Schema " +
                            "NTNX_alert_schema_PG_DemoTest16 " +
                            "Created by PGDemo\",\"parameters\":null,\"operationStartTime\":1646048691" +
                            ".925000000,\"operationEndTime\":1646048691.925000000,\"userReference\":null," +
                            "\"serviceName\":\"Nutanix\",\"auditType\":\"ExternallyRegisteredAlertSchemaAudit\"," +
                            "\"status\":null,\"creationTime\":1646048691.925000000}\n";
    Audit audit = JsonUtils.getType(auditStr, Audit.class);
    return audit;
  }
}
