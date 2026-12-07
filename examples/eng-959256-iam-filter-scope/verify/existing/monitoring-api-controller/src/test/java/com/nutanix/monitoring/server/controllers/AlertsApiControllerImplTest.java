/*
 * Copyright (c) 2021 Nutanix Inc. All rights reserved
 *
 * Author: sripradha.karkala@nutanix.com
 */


package com.nutanix.monitoring.server.controllers;

import com.nutanix.api.processor.message.ProcessorUtils;
import com.nutanix.monitoring.server.odata.MonitoringOdataParser;
import com.nutanix.monitoring.server.adapters.api.AlertsResponse;
import com.nutanix.monitoring.utilities.exceptions.ErrorCode;
import com.nutanix.monitoring.utilities.exceptions.MonitoringNotFoundException;
import com.nutanix.monitoring.utilities.exceptions.MonitoringOdataException;
import com.nutanix.monitoring.utilities.exceptions.MonitoringServiceException;
import com.nutanix.monitoring.server.services.api.AlertListService;
import com.nutanix.prism.adapter.service.ApplianceConfiguration;
import com.nutanix.prism.service.ErgonService;
import com.nutanix.util.base.Pair;
import dp1.mon.monitoring.v4.common.AlertEntityReference;
import dp1.mon.monitoring.v4.common.ComparisonOperator;
import dp1.mon.monitoring.v4.common.ConditionType;
import dp1.mon.monitoring.v4.common.DataType;
import dp1.mon.monitoring.v4.common.EntityReference;
import dp1.mon.monitoring.v4.common.ImpactType;
import dp1.mon.monitoring.v4.common.IntValue;
import dp1.mon.monitoring.v4.common.MetricDetail;
import dp1.mon.monitoring.v4.common.Parameter;
import dp1.mon.monitoring.v4.common.Severity;
import dp1.mon.monitoring.v4.common.StringValue;
import dp1.mon.monitoring.v4.error.AppMessage;
import dp1.mon.monitoring.v4.error.ErrorResponse;
import dp1.mon.monitoring.v4.serviceability.Alert;
import dp1.mon.monitoring.v4.serviceability.AlertStatus;
import dp1.mon.monitoring.v4.serviceability.GetAlertApiResponse;
import dp1.mon.monitoring.v4.serviceability.ListAlertsApiResponse;
import dp1.mon.monitoring.v4.serviceability.RootCauseAnalysis;
import dp1.mon.monitoring.v4.serviceability.SeverityTrail;
import lombok.extern.slf4j.Slf4j;
import org.apache.commons.lang3.ObjectUtils;
import org.mockito.Mockito;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.test.mock.mockito.MockBean;
import org.springframework.boot.test.mock.mockito.MockitoTestExecutionListener;
import org.springframework.boot.test.web.client.TestRestTemplate;
import org.springframework.http.HttpEntity;
import org.springframework.http.HttpHeaders;
import org.springframework.http.HttpMethod;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.test.context.ActiveProfiles;
import org.springframework.test.context.TestExecutionListeners;
import org.springframework.test.context.testng.AbstractTestNGSpringContextTests;
import org.testng.annotations.AfterMethod;
import org.testng.annotations.BeforeClass;
import org.testng.annotations.Test;

import java.time.Instant;
import java.time.OffsetDateTime;
import java.time.ZoneOffset;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.net.URLDecoder;
import java.nio.charset.StandardCharsets;

import com.nutanix.monitoring.server.utils.ListApiArgs;
import dp1.mon.common.v1.response.ApiLink;
import dp1.mon.common.v1.response.ApiResponseMetadata;
import org.mockito.ArgumentCaptor;

import jakarta.servlet.http.HttpServletRequest;

import static org.hamcrest.MatcherAssert.assertThat;
import static org.hamcrest.beans.SamePropertyValuesAs.samePropertyValuesAs;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.reset;
import static org.mockito.Mockito.when;
import static org.springframework.http.HttpHeaders.IF_NONE_MATCH;
import static org.testng.Assert.assertEquals;
import static org.testng.Assert.assertFalse;
import static org.testng.Assert.assertNotNull;
import static org.testng.Assert.assertNull;
import static org.testng.Assert.assertTrue;


@SpringBootTest(webEnvironment = SpringBootTest.WebEnvironment.RANDOM_PORT)
@ActiveProfiles("test")
@Slf4j
public class
AlertsApiControllerImplTest extends AbstractTestNGSpringContextTests {

  @Autowired
  private TestRestTemplate testRestTemplate;

  @MockBean
  private AlertListService alertListService;

  @MockBean
  private MonitoringOdataParser monitoringOdataParser;

  @MockBean
  public ProcessorUtils processorUtils;

  @MockBean
  private ApplianceConfiguration applianceConfiguration;

  @MockBean
  private ErgonService ergonService;


  private static final String ALERTS_URL = "/monitoring/v4/serviceability/alerts";
  private static final String ALERTS_URL_WITH_ID = ALERTS_URL + "/";
  @BeforeClass
  public void setUp() {
  }

  @AfterMethod
  public void tearDown() {
    reset(alertListService);
    reset(monitoringOdataParser);
  }

  @Test
  public void testGetAlertByIdEmpty() throws MonitoringServiceException, MonitoringNotFoundException, MonitoringOdataException {
    when(alertListService.getAlertById(any(), any()))
        .thenThrow(new MonitoringNotFoundException("No alert found for given extId",
                   ErrorCode.MONITORING_SERVICE_ALERTS_ENTITY_NOT_FOUND_ERROR));
    String extId = "45d3dc18-7334-4cd0-aad8-d70029b42976";

    final ResponseEntity<GetAlertApiResponse> response = testRestTemplate.exchange(
        ALERTS_URL + "/" + extId, HttpMethod.GET, null, GetAlertApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.NOT_FOUND);
    final GetAlertApiResponse body = response.getBody();
    assertNotNull(body);
    final ErrorResponse errorResponse = (ErrorResponse) body.getData();
    final List<AppMessage> messageList = (List<AppMessage>) errorResponse.getError();
    assertFalse(messageList.isEmpty());
    final AppMessage appMessage = messageList.get(0);
    assertEquals(appMessage.getCode(), "MON-" + ErrorCode.MONITORING_SERVICE_ALERTS_ENTITY_NOT_FOUND_ERROR.getStandardCode());
    assertEquals(appMessage.getMessage(), "Failed to perform the operation on alert with ID " +
                                          "45d3dc18-7334-4cd0-aad8-d70029b42976, as the alert instance was not found.");
  }

  @Test
  public void testGetAlertByIdSuccess() throws MonitoringServiceException, MonitoringNotFoundException, MonitoringOdataException {
    String extId = UUID.randomUUID().toString();
    Alert mockAlert = generateMockAlert(extId);
    when(alertListService.getAlertById(any(), any()))
        .thenReturn(new Pair("1635276939687277", mockAlert));

    final ResponseEntity<GetAlertApiResponse> response = testRestTemplate.exchange(
        ALERTS_URL + "/" + extId, HttpMethod.GET, null, GetAlertApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.OK);
    final GetAlertApiResponse body = response.getBody();
    final Alert alert = (Alert) body.getData();
    assertNotNull(alert);
    assertThat(alert, samePropertyValuesAs(mockAlert));
  }

  @Test
  public void testGetAlertByIdException() throws MonitoringServiceException, MonitoringNotFoundException, MonitoringOdataException {
    String extId = "4a54f924-fa1a-4a50-898f-f9c88b2ef8cf";
    when(alertListService.getAlertById(any(), any()))
        .thenThrow(new MonitoringServiceException("Backend Error!", ErrorCode.MONITORING_SERVICE_ALERT_ENTITY_ERROR));

    final ResponseEntity<GetAlertApiResponse> response = testRestTemplate.exchange(
        ALERTS_URL + "/" + extId, HttpMethod.GET, null, GetAlertApiResponse.class);

    //Assert
    assertEquals(response.getStatusCode(), HttpStatus.INTERNAL_SERVER_ERROR);
    final GetAlertApiResponse body = response.getBody();
    assertNotNull(body);
    final ErrorResponse errorResponse = (ErrorResponse) body.getData();
    final List<AppMessage> messageList = (List<AppMessage>) errorResponse.getError();
    assertFalse(messageList.isEmpty());
    final AppMessage appMessage = messageList.get(0);
    assertEquals(appMessage.getCode(), "MON-" + ErrorCode.MONITORING_SERVICE_ALERT_ENTITY_ERROR.getStandardCode());
    assertEquals(appMessage.getMessage(),
                 "Failed to get the alert instance 4a54f924-fa1a-4a50-898f-f9c88b2ef8cf due to downstream service error.");
  }

  @Test
  public void testGetAlertByIdModifiedHeader() throws MonitoringServiceException, MonitoringNotFoundException, MonitoringOdataException {
    String extId = UUID.randomUUID().toString();
    Alert mockAlert = generateMockAlert(extId);
    when(alertListService.getAlertById(any(), any()))
        .thenReturn(new Pair("1635276939687277", mockAlert));

    HttpHeaders headers = new HttpHeaders();
    headers.add(IF_NONE_MATCH, "1635276939687277");

    final ResponseEntity<GetAlertApiResponse> response = testRestTemplate.exchange(
        ALERTS_URL + "/" + extId, HttpMethod.GET, new HttpEntity<>(headers), GetAlertApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.NOT_MODIFIED);
    assertNull(response.getBody());
  }

  @Test
  public void testGetAlertsListEmpty() throws MonitoringServiceException, MonitoringOdataException {
    when(alertListService.listAlerts(any(), any()))
        .thenReturn(new Pair(0L, AlertsResponse.of(Collections.emptyList())));

    final ResponseEntity<ListAlertsApiResponse> response = testRestTemplate.exchange(
        ALERTS_URL, HttpMethod.GET, null, ListAlertsApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.OK);
    final ListAlertsApiResponse body = response.getBody();
    final List<Alert> alertList = (List<Alert>) body.getData();
    assertTrue(alertList.isEmpty());
    assertNotNull(body.getMetadata());
    assertEquals(body.getMetadata().getTotalAvailableResults(), 0);
    assertNull(body.getMetadata().getLinks());
  }

  @Test
  public void testGetAlertsException() throws MonitoringServiceException, MonitoringOdataException {
    when(alertListService.listAlerts(any(), any()))
        .thenThrow(new MonitoringServiceException("Backend Error!", ErrorCode.MONITORING_SERVICE_ALERTS_LIST_ERROR));

    final ResponseEntity<ListAlertsApiResponse> response = testRestTemplate.exchange(
        ALERTS_URL, HttpMethod.GET, null, ListAlertsApiResponse.class);

    //Assert
    assertEquals(response.getStatusCode(), HttpStatus.INTERNAL_SERVER_ERROR);
    final ListAlertsApiResponse body = response.getBody();
    assertNotNull(body);
    final ErrorResponse errorResponse = (ErrorResponse) body.getData();
    final List<AppMessage> messageList = (List<AppMessage>) errorResponse.getError();
    assertFalse(messageList.isEmpty());
    final AppMessage appMessage = messageList.get(0);
    assertEquals(appMessage.getCode(), "MON-" + ErrorCode.MONITORING_SERVICE_ALERTS_LIST_ERROR.getStandardCode());
    assertEquals(appMessage.getMessage(), "Failed to get the list of alerts due to downstream service error.");
  }

  @Test
  public void testGetAlertsSuccessNoFilters() throws MonitoringServiceException, MonitoringOdataException {
    String extId1 = UUID.randomUUID().toString();
    Alert mockAlert1 = generateMockAlert(extId1);
    String extId2 = UUID.randomUUID().toString();
    Alert mockAlert2 = generateMockAlert(extId2);
    when(alertListService.listAlerts(any(), any()))
        .thenReturn(new Pair(2L, AlertsResponse.of(Arrays.asList(mockAlert1, mockAlert2))));

    final ResponseEntity<ListAlertsApiResponse> response = testRestTemplate.exchange(
        ALERTS_URL, HttpMethod.GET, null, ListAlertsApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.OK);
    final ListAlertsApiResponse body = response.getBody();
    final List<Alert> alerts = (List<Alert>) body.getData();
    assertEquals(2, alerts.size());
    assertThat(alerts.get(0), samePropertyValuesAs(mockAlert1));
    assertThat(alerts.get(1), samePropertyValuesAs(mockAlert2));
  }

  @Test
  public void testGetAlertsWithTitleFilter() throws MonitoringServiceException, MonitoringOdataException {
    String extId = UUID.randomUUID().toString();
    Alert mockAlert = generateMockAlert(extId);
    when(alertListService.listAlerts(any(), any()))
        .thenReturn(new Pair(1L, AlertsResponse.of(Collections.singletonList(mockAlert))));

    // Case 1: title eq 'Test Alert for V4 API'
    ResponseEntity<ListAlertsApiResponse> response = testRestTemplate.exchange(
        ALERTS_URL + "?$filter=title eq 'Test Alert for V4 API'", HttpMethod.GET, null, ListAlertsApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.OK);
    ListAlertsApiResponse body = response.getBody();
    List<Alert> alerts = (List<Alert>) body.getData();
    assertNotNull(alerts);
    assertEquals(alerts.size(), 1);
    assertEquals(alerts.get(0).getTitle(), "Test Alert for V4 API");

    // Case 2: contains(title, 'Alert for V4')
    response = testRestTemplate.exchange(
        ALERTS_URL + "?$filter=contains(title, 'Alert for V4')", HttpMethod.GET, null, ListAlertsApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.OK);
    body = response.getBody();
    alerts = (List<Alert>) body.getData();
    assertEquals(alerts.size(), 1);
    assertEquals(alerts.get(0).getTitle(), "Test Alert for V4 API");
  }

  @Test
  public void testGetAlertsWithProjection() throws MonitoringServiceException, MonitoringOdataException {
    String extId1 = UUID.randomUUID().toString();
    Alert mockAlert1 = generateMockAlert(extId1);
    when(alertListService.listAlerts(any(), any()))
        .thenReturn(new Pair(1L, AlertsResponse.of(new ArrayList<>(Collections.singletonList(mockAlert1)))));

    final ResponseEntity<ListAlertsApiResponse> response = testRestTemplate.exchange(
        ALERTS_URL + "?$select=alertType,status,message,sourceEntity/name,affectedEntities/type,resolvedTime," +
        "isResolved,isRunnable",
        HttpMethod.GET, null, ListAlertsApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.OK);
    final ListAlertsApiResponse body = response.getBody();
    final List<Alert> alerts = (List<Alert>) body.getData();
    assertEquals(1, alerts.size());
    assertThat(alerts.get(0),
               samePropertyValuesAs(mockAlert1, "extId", "isAcknowledged", "acknowledgedByUsername", "acknowledgedTime",
                                    "isAutoResolved", "resolvedByUsername", "sourceEntity", "affectedEntities",
                                    "severityTrails", "metricDetails", "title", "classifications", "clusterUUID",
                                    "creationTime", "impactTypes", "lastUpdatedTime", "originatingClusterUUID",
                                    "severity", "isUserDefined", "parameters", "serviceName", "rootCauseAnalysis", "isRunnable"));
    assertNotNull(alerts.get(0).getSourceEntity().getName());
    assertNull(alerts.get(0).getSourceEntity().getType());
    assertNotNull(alerts.get(0).getAffectedEntities().get(0).getType());
    assertNull(alerts.get(0).getAffectedEntities().get(0).getName());
    assertFalse(alerts.get(0).getIsAcknowledged());
    assertFalse(alerts.get(0).getIsAutoResolved());
    assertFalse(alerts.get(0).getIsUserDefined());
    assertNotNull(alerts.get(0).getExtId());
    assertNotNull(alerts.get(0).getStatus());
    List<String> fields = Arrays.asList("acknowledgedByUsername", "acknowledgedTime", "resolvedByUsername",
                                        "severityTrails", "metricDetails", "title", "classifications", "clusterUUID",
                                        "creationTime", "impactTypes", "lastUpdatedTime", "originatingClusterUUID",
                                        "severity", "parameters", "serviceName", "rootCauseAnalysis");
    assertTrue(checkFieldsIsNull(alerts.get(0), fields));
  }

  @Test
  public void testGetAlertsWithStatus() throws MonitoringServiceException, MonitoringOdataException {
    String extId = UUID.randomUUID().toString();
    Alert mockAlert1 = generateMockAlert(extId);
    Alert mockAlert2 = generateMockAlert(extId);
    mockAlert2.setStatus(AlertStatus.RESOLVED);

    // Case 1: Filter open alerts
    when(alertListService.listAlerts(any(), any()))
        .thenReturn(new Pair(1L, AlertsResponse.of(new ArrayList<>(Collections.singletonList(mockAlert1)))));
    ResponseEntity<ListAlertsApiResponse> response = testRestTemplate.exchange(
        ALERTS_URL + "?$filter=status eq Monitoring.Serviceability.AlertStatus'OPEN'", HttpMethod.GET, null,
        ListAlertsApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.OK);
    ListAlertsApiResponse body = response.getBody();
    List<Alert> alerts = (List<Alert>) body.getData();
    assertNotNull(alerts);
    assertEquals(alerts.size(), 1);
    assertEquals(alerts.get(0).getStatus(), AlertStatus.OPEN);

    // Case 2: apply ordering on alerts
    when(alertListService.listAlerts(any(), any()))
        .thenReturn(new Pair(1L, AlertsResponse.of(Arrays.asList(mockAlert1, mockAlert2))));
    response = testRestTemplate.exchange(
        ALERTS_URL + "?orderby=status", HttpMethod.GET, null, ListAlertsApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.OK);
    body = response.getBody();
    alerts = (List<Alert>) body.getData();
    assertEquals(alerts.size(), 2);
    assertEquals(alerts.get(0).getStatus(), AlertStatus.OPEN);
    assertEquals(alerts.get(1).getStatus(), AlertStatus.RESOLVED);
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
  public void testGetAlertsSuccessWithLimitAndPage() throws MonitoringServiceException, MonitoringOdataException {
    String extId1 = UUID.randomUUID().toString();
    Alert mockAlert1 = generateMockAlert(extId1);
    String extId2 = UUID.randomUUID().toString();
    Alert mockAlert2 = generateMockAlert(extId2);
    when(alertListService.listAlerts(any(), any()))
        .thenReturn(new Pair(2L, AlertsResponse.of(Arrays.asList(mockAlert1, mockAlert2))));

    final ResponseEntity<ListAlertsApiResponse> response = testRestTemplate.exchange(
        ALERTS_URL + "?$limit=3&$page=0", HttpMethod.GET, null, ListAlertsApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.OK);
    final ListAlertsApiResponse body = response.getBody();
    final List<Alert> alerts = (List<Alert>) body.getData();
    assertEquals(2, alerts.size());
    assertThat(alerts.get(0), samePropertyValuesAs(mockAlert1));
    assertThat(alerts.get(1), samePropertyValuesAs(mockAlert2));
  }

  // Verifies controller wiring for $apply in listAlerts.
  // Ensures grouped $apply from request is forwarded into ListApiArgs for
  // alertListService.listAlerts(...). This test does not validate grouping logic itself.
  // Decoding is needed because query params may be URL-encoded.
  @Test
  public void testGetAlertsWithApplyGroupByPassesApplyToService()
      throws MonitoringServiceException, MonitoringOdataException {
    String apply = "groupby((severity),aggregate($count as severityCount))";
    when(alertListService.listAlerts(any(), any()))
        .thenReturn(new Pair(0L, AlertsResponse.grouped(Collections.emptyList())));

    ResponseEntity<ListAlertsApiResponse> response = testRestTemplate.exchange(
        ALERTS_URL + "?$apply=groupby((severity),aggregate($count%20as%20severityCount))",
        HttpMethod.GET, null, ListAlertsApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.OK);

    ArgumentCaptor<ListApiArgs> listApiArgsCaptor = ArgumentCaptor.forClass(ListApiArgs.class);
    Mockito.verify(alertListService).listAlerts(listApiArgsCaptor.capture(), any(HttpServletRequest.class));
    String decodedApply = URLDecoder.decode(listApiArgsCaptor.getValue().getApply(), StandardCharsets.UTF_8);
    assertEquals(decodedApply, apply);
  }

  private Alert generateMockAlert(String extId) {
    Alert.AlertBuilder alertBuilder = Alert.AlertBuilder();
    alertBuilder.extId(extId);
    alertBuilder.isAcknowledged(true);
    alertBuilder.acknowledgedByUsername("admin");
    alertBuilder.acknowledgedTime(OffsetDateTime.ofInstant(Instant.ofEpochMilli(1635276939687277L), ZoneOffset.UTC));
    alertBuilder.isAutoResolved(true);
    alertBuilder.isResolved(true);
    alertBuilder.serviceName("Nutanix");
    alertBuilder.resolvedByUsername("admin");
    alertBuilder.resolvedTime(OffsetDateTime.ofInstant(Instant.ofEpochMilli(1635276939687277L), ZoneOffset.UTC));
    alertBuilder.title("Test Alert for V4 API");
    alertBuilder.alertType("A13030");
    alertBuilder.clusterUUID("ca1bdb0f-333d-4d3a-9b73-f5e8c6423e60");
    alertBuilder.creationTime(OffsetDateTime.ofInstant(Instant.ofEpochMilli(1635276939687277L), ZoneOffset.UTC));
    alertBuilder.lastUpdatedTime(OffsetDateTime.ofInstant(Instant.ofEpochMilli(1635276939687277L), ZoneOffset.UTC));
    alertBuilder.message("This is the default message for alert V4");
    alertBuilder.originatingClusterUUID("ca1bdb0f-333d-4d3a-9b73-f5e8c6423e60");
    alertBuilder.severity(Severity.CRITICAL);
    alertBuilder.isUserDefined(false);
    alertBuilder.classifications(Arrays.asList("SystemAction", "DR"));
    alertBuilder.impactTypes(Arrays.asList(ImpactType.PERFORMANCE, ImpactType.SYSTEM_INDICATOR));

    AlertEntityReference sourceEntity = getEntityReference("vm", "0e6e22b6-34ad-4912-97bc-1975fee156c0", "vm_name1");
    alertBuilder.sourceEntity(sourceEntity);

    List<EntityReference> affectedEntities = new ArrayList<>();
    affectedEntities.add(getAffectedEntityReference("vm", "0e6e22b6-34ad-4912-97bc-1975fee156c0", "vm_name1"));
    affectedEntities.add(getAffectedEntityReference("cluster", "74d52854-dba1-4e57-bb29-dfafbd0bf8a6", "PC_CLUSTER"));
    alertBuilder.affectedEntities(affectedEntities);

    List<SeverityTrail> severityTrails = new ArrayList<>();
    severityTrails.add(getSeverityTrail(Severity.WARNING, OffsetDateTime.ofInstant(Instant.ofEpochMilli(1635275699874273L),
                                                                                   ZoneOffset.UTC)));
    severityTrails.add(getSeverityTrail(Severity.CRITICAL, OffsetDateTime.ofInstant(Instant.ofEpochMilli(1635275866612514L),
                                                                                    ZoneOffset.UTC)));
    alertBuilder.severityTrails(severityTrails);

    List<MetricDetail> metricDetails = new ArrayList<>();
    metricDetails.add(generateMetricDetail("cpu_usage", "ppm", 12345L));
    metricDetails.add(generateMetricDetail("memory_usage", "ppm", 12345L));
    alertBuilder.metricDetails(metricDetails);

    List<Parameter> parameters = new ArrayList<>();
    parameters.add(generateParameter("vm_name", "12345"));
    parameters.add(generateParameter("cluster_name", "abc"));
    alertBuilder.parameters(parameters);

    List<RootCauseAnalysis> rootCauseAnalyses = new ArrayList<>();
    rootCauseAnalyses.add(generateRootCauseAnalysis(
        "One or more services in the cluster are down.",
        "If the reason for the service(s) being down is unknown, run \"ncc health_checks run_all\", perform log collection covering the period of this alert timestamp, and provide the results to Nutanix Support via case attachment for further investigation.",
        "If due to planned maintenance or triage, please ensure the service is started again using \\\"cluster start\\\" as soon as possible. Report any reoccurring issues."
                                                   ));
    alertBuilder.rootCauseAnalysis(rootCauseAnalyses);
    alertBuilder.status(AlertStatus.OPEN);
    return alertBuilder.build();
  }

  private RootCauseAnalysis generateRootCauseAnalysis(String cause, String resolution, String detail) {
    RootCauseAnalysis.RootCauseAnalysisBuilder rootCauseAnalysisBuilder = RootCauseAnalysis.RootCauseAnalysisBuilder();
    rootCauseAnalysisBuilder.cause(cause);
    rootCauseAnalysisBuilder.resolution(resolution);
    rootCauseAnalysisBuilder.detail(detail);
    return rootCauseAnalysisBuilder.build();
  }

  private Parameter generateParameter(String paramName, String paramValue) {
    Parameter.ParameterBuilder parameterBuilder = Parameter.ParameterBuilder();
    parameterBuilder.paramName(paramName);
    StringValue stringValue = new StringValue();
    stringValue.setStringValue(paramValue);
    parameterBuilder.paramValue(stringValue);
    return parameterBuilder.build();
  }

  private MetricDetail generateMetricDetail(String metricName, String unit, Long value) {
    MetricDetail.MetricDetailBuilder metricDetailBuilder = MetricDetail.MetricDetailBuilder();
    metricDetailBuilder.metricName(metricName);
    metricDetailBuilder.metricDisplayName(metricName);
    metricDetailBuilder.unit(unit);
    metricDetailBuilder.triggerTime(OffsetDateTime.ofInstant(Instant.ofEpochMilli(1635275699874273L), ZoneOffset.UTC));
    metricDetailBuilder.triggerWaitTimeSeconds(1635275699874273L);
    metricDetailBuilder.comparisonOperator(ComparisonOperator.EQUAL_TO);
    metricDetailBuilder.conditionType(ConditionType.STATIC_THRESHOLD);
    metricDetailBuilder.metricCategory("Memory");
    metricDetailBuilder.dataType(DataType.LONG);
    IntValue intValue = new IntValue();
    intValue.setIntValue(value);
    metricDetailBuilder.thresholdValue(intValue);
    return metricDetailBuilder.build();
  }

  private SeverityTrail getSeverityTrail(Severity severity, OffsetDateTime timestamp) {
    SeverityTrail.SeverityTrailBuilder severityTrailBuilder = SeverityTrail.SeverityTrailBuilder();
    severityTrailBuilder.severity(severity);
    severityTrailBuilder.severityChangeTime(timestamp);
    return severityTrailBuilder.build();
  }

  private AlertEntityReference getEntityReference(String entityType, String entityUuid, String entityName) {
    AlertEntityReference.AlertEntityReferenceBuilder entityReferenceBuilder = AlertEntityReference.AlertEntityReferenceBuilder();
    entityReferenceBuilder.extId(entityUuid);
    entityReferenceBuilder.type(entityType);
    entityReferenceBuilder.name(entityName);
    return entityReferenceBuilder.build();
  }

  private EntityReference getAffectedEntityReference(String entityType, String entityUuid, String entityName) {
    EntityReference.EntityReferenceBuilder entityReferenceBuilder = EntityReference.EntityReferenceBuilder();
    entityReferenceBuilder.extId(entityUuid);
    entityReferenceBuilder.type(entityType);
    entityReferenceBuilder.name(entityName);
    return entityReferenceBuilder.build();
  }

  // [evalfw] testListAlertsWithExpandFiltersAndCombinedFilter removed for the R3 check; see audit/make_existing_overrides.py

  @Test
  public void testGetAlertByIdWithExpandFilters() throws MonitoringServiceException, MonitoringNotFoundException, MonitoringOdataException {
    String extId = UUID.randomUUID().toString();
    Alert mockAlert = generateMockAlert(extId);

    when(alertListService.getAlertById(any(ListApiArgs.class), any(HttpServletRequest.class)))
        .thenReturn(new Pair<>("1635276939687277", mockAlert));

    String expand = "project,cluster";
    final ResponseEntity<GetAlertApiResponse> response = testRestTemplate.exchange(
        ALERTS_URL_WITH_ID + extId + "?$expand=" + expand, HttpMethod.GET, null, GetAlertApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.OK);
    final GetAlertApiResponse body = response.getBody();
    assertNotNull(body);

    // Verify alertListService.getAlertById was called with correct ListApiArgs
    ArgumentCaptor<ListApiArgs> listApiArgsCaptor = ArgumentCaptor.forClass(ListApiArgs.class);
    Mockito.verify(alertListService).getAlertById(listApiArgsCaptor.capture(), any(HttpServletRequest.class));

    ListApiArgs capturedArgs = listApiArgsCaptor.getValue();

    // Verify the filter is correctly constructed with the extId
    assertEquals(capturedArgs.getFilter(), "extId eq '" + extId + "'");

    // Verify expand parameter is passed correctly
    assertEquals(capturedArgs.getExpand(), expand);
  }

  @Test
  public void testGetAlertByIdWithInvalidExpand() throws MonitoringServiceException, MonitoringNotFoundException, MonitoringOdataException {
    String extId = "4a54f924-fa1a-4a50-898f-f9c88b2ef8cf";
    when(alertListService.getAlertById(any(), any()))
        .thenThrow(new MonitoringOdataException("Failed to parse expand ODATA params",
                   ErrorCode.MONITORING_SERVICE_INVALID_PROPERTY_ERROR));

    final ResponseEntity<GetAlertApiResponse> response = testRestTemplate.exchange(
        ALERTS_URL_WITH_ID + extId + "?$expand=project111", HttpMethod.GET, null, GetAlertApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.BAD_REQUEST);
    final GetAlertApiResponse body = response.getBody();
    assertNotNull(body);
    final ErrorResponse errorResponse = (ErrorResponse) body.getData();
    final List<AppMessage> messageList = (List<AppMessage>) errorResponse.getError();
    assertFalse(messageList.isEmpty());
    final AppMessage appMessage = messageList.get(0);
    assertEquals(appMessage.getCode(), "MON-" + ErrorCode.MONITORING_SERVICE_INVALID_PROPERTY_ERROR.getStandardCode());
  }

  @Test
  public void testListAlertsWithInvalidExpand() throws MonitoringServiceException, MonitoringOdataException {
    when(alertListService.listAlerts(any(), any()))
        .thenThrow(new MonitoringOdataException("Failed to parse expand ODATA params",
                   ErrorCode.MONITORING_SERVICE_INVALID_PROPERTY_ERROR));

    final ResponseEntity<ListAlertsApiResponse> response = testRestTemplate.exchange(
        ALERTS_URL + "?$expand=project111", HttpMethod.GET, null, ListAlertsApiResponse.class);

    assertEquals(response.getStatusCode(), HttpStatus.BAD_REQUEST);
    final ListAlertsApiResponse body = response.getBody();
    assertNotNull(body);
    final ErrorResponse errorResponse = (ErrorResponse) body.getData();
    final List<AppMessage> messageList = (List<AppMessage>) errorResponse.getError();
    assertFalse(messageList.isEmpty());
    final AppMessage appMessage = messageList.get(0);
    assertEquals(appMessage.getCode(), "MON-" + ErrorCode.MONITORING_SERVICE_INVALID_PROPERTY_ERROR.getStandardCode());
  }
}
