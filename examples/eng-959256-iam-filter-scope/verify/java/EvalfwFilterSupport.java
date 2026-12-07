package com.nutanix.monitoring.server.evalfw;

import com.nutanix.monitoring.server.adapters.api.AlertsResponse;
import com.nutanix.monitoring.server.controllers.AlertsApiControllerImpl;
import com.nutanix.monitoring.server.controllers.AuditApiControllerImpl;
import com.nutanix.monitoring.server.odata.MonitoringOdataParser;
import com.nutanix.monitoring.server.services.api.AlertListService;
import com.nutanix.monitoring.server.services.api.AuditsService;
import com.nutanix.monitoring.server.utils.ListApiArgs;
import com.nutanix.odata.core.csdl.CsdlEntityBinding;
import com.nutanix.odata.core.edm.EdmProvider;
import com.nutanix.odata.core.service.ServiceMetadataProvider;
import com.nutanix.odata.core.uri.ParsedQuery;
import com.nutanix.util.base.Pair;
import org.apache.olingo.server.api.uri.queryoption.expression.Binary;
import org.apache.olingo.server.api.uri.queryoption.expression.BinaryOperatorKind;
import org.apache.olingo.server.api.uri.queryoption.expression.Expression;
import org.mockito.ArgumentCaptor;
import org.mockito.Mockito;
import org.springframework.beans.factory.config.BeanDefinition;
import org.springframework.context.annotation.ClassPathScanningCandidateComponentProvider;
import org.springframework.core.type.filter.AssignableTypeFilter;
import org.springframework.http.ResponseEntity;
import org.springframework.http.converter.json.MappingJacksonValue;
import org.springframework.mock.web.MockHttpServletRequest;
import org.springframework.mock.web.MockHttpServletResponse;
import org.springframework.web.context.request.RequestContextHolder;
import org.springframework.web.context.request.ServletRequestAttributes;

import java.lang.reflect.Constructor;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.lang.reflect.Modifier;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.when;

/**
 * Hidden-check support (evalfw task eng-959256). Calls the real list controllers, with a real
 * MonitoringOdataParser and mocked list services, and judges the filter the service receives by its
 * parsed expression tree, not its spelling.
 *
 * The controllers are built by a small constructor resolver, so a fix may add collaborators: a
 * collaborator class with a constructor made of resolvable types is instantiated for real.
 */
public final class EvalfwFilterSupport {
  public static final String ALERTS = "/alertsDb";
  public static final String AUDITS = "/auditsdb";

  private static ServiceMetadataProvider metadata;

  private EvalfwFilterSupport() {}

  /** Outcome of one list call. */
  public static final class Outcome {
    public boolean serviceCalled;
    public String downstreamFilter;
    /** The request's OdataFilter attribute after the call (the controller may extend it). */
    public String iamAfter;
    public int status = -1;
    public Object data;
    public Throwable thrown;

    @Override
    public String toString() {
      return "serviceCalled=" + serviceCalled + " downstreamFilter=" + downstreamFilter + " status=" + status
          + " data=" + (data == null ? null : data.getClass().getSimpleName())
          + (thrown == null ? "" : " thrown=" + thrown);
    }
  }

  /** Where the repo's tests keep the error-message catalog (application.yaml: oas.artifact.base.path). */
  static final String ARTIFACT_BASE_PATH = "src/test/java/com/nutanix/monitoring/server/resources";

  static {
    try {
      Field f = Class.forName("com.nutanix.monitoring.server.utils.AlertCommonResponseFactory")
          .getDeclaredField("artifactBasePath");
      f.setAccessible(true);
      f.set(null, ARTIFACT_BASE_PATH);
    } catch (ReflectiveOperationException e) {
      // the factory changed; error bodies may then lack messages
    }
  }

  public static synchronized MonitoringOdataParser parser() {
    requestContext();
    if (metadata == null) {
      List<CsdlEntityBinding> bindings = new ArrayList<>();
      ClassPathScanningCandidateComponentProvider scanner = new ClassPathScanningCandidateComponentProvider(false);
      scanner.addIncludeFilter(new AssignableTypeFilter(CsdlEntityBinding.class));
      for (BeanDefinition bd : scanner.findCandidateComponents("dp1.mon.edm")) {
        try {
          Class<?> c = Class.forName(bd.getBeanClassName());
          if (!Modifier.isAbstract(c.getModifiers())) {
            bindings.add((CsdlEntityBinding) c.getDeclaredConstructor().newInstance());
          }
        } catch (ReflectiveOperationException | LinkageError e) {
          // not instantiable; production would not register it either
        }
      }
      metadata = new ServiceMetadataProvider(new EdmProvider(bindings));
    }
    return new MonitoringOdataParser(metadata);
  }

  /** buildParsedQuery() reads the current request from RequestContextHolder. */
  public static void requestContext() {
    MockHttpServletRequest request = new MockHttpServletRequest();
    request.setRequestURI("/api/monitoring/v4/serviceability");
    RequestContextHolder.setRequestAttributes(new ServletRequestAttributes(request));
  }

  public static MockHttpServletRequest request(String iamFilter) {
    MockHttpServletRequest request = new MockHttpServletRequest();
    request.setRequestURI("/api/monitoring/v4/serviceability/alerts");
    if (iamFilter != null) {
      request.setAttribute("OdataFilter", iamFilter);
    }
    return request;
  }

  // ---- calling the controllers -------------------------------------------------------------------

  public static Outcome listAlerts(String userFilter, String iamFilter) throws Exception {
    MonitoringOdataParser parser = parser();
    AlertListService svc = Mockito.mock(AlertListService.class);
    ArgumentCaptor<ListApiArgs> cap = ArgumentCaptor.forClass(ListApiArgs.class);
    when(svc.listAlerts(cap.capture(), any()))
        .thenReturn(new Pair<>(0L, AlertsResponse.of(Collections.emptyList())));
    AlertsApiControllerImpl controller = build(AlertsApiControllerImpl.class, parser, svc);
    Outcome out = new Outcome();
    MockHttpServletRequest req = request(iamFilter);
    try {
      ResponseEntity<MappingJacksonValue> resp = controller.listAlerts(null, null, userFilter, null, null, null,
          null, new HashMap<>(), req, new MockHttpServletResponse());
      fill(out, resp);
    } catch (Throwable t) {
      out.thrown = t;
    }
    Object iam = req.getAttribute("OdataFilter");
    out.iamAfter = iam == null ? null : iam.toString();
    if (!cap.getAllValues().isEmpty()) {
      out.serviceCalled = true;
      out.downstreamFilter = cap.getValue().getFilter();
    }
    return out;
  }

  public static Outcome listAudits(String userFilter, String iamFilter) throws Exception {
    MonitoringOdataParser parser = parser();
    AuditsService svc = Mockito.mock(AuditsService.class);
    ArgumentCaptor<ListApiArgs> cap = ArgumentCaptor.forClass(ListApiArgs.class);
    when(svc.listAudits(cap.capture(), any())).thenReturn(new Pair<>(0L, new ArrayList<>()));
    AuditApiControllerImpl controller = build(AuditApiControllerImpl.class, parser, svc);
    Outcome out = new Outcome();
    MockHttpServletRequest req = request(iamFilter);
    try {
      ResponseEntity<MappingJacksonValue> resp = controller.listAudits(null, null, userFilter, null, null, null,
          new HashMap<>(), req, new MockHttpServletResponse());
      fill(out, resp);
    } catch (Throwable t) {
      out.thrown = t;
    }
    Object iam = req.getAttribute("OdataFilter");
    out.iamAfter = iam == null ? null : iam.toString();
    if (!cap.getAllValues().isEmpty()) {
      out.serviceCalled = true;
      out.downstreamFilter = cap.getValue().getFilter();
    }
    return out;
  }

  public static Outcome list(String endpoint, String userFilter, String iamFilter) throws Exception {
    return ALERTS.equals(endpoint) ? listAlerts(userFilter, iamFilter) : listAudits(userFilter, iamFilter);
  }

  private static void fill(Outcome out, ResponseEntity<MappingJacksonValue> resp) {
    out.status = resp.getStatusCode().value();
    Object body = resp.getBody() == null ? null : resp.getBody().getValue();
    if (body != null) {
      try {
        Method m = body.getClass().getMethod("getData");
        out.data = m.invoke(body);
      } catch (ReflectiveOperationException e) {
        out.data = body;
      }
    }
  }

  // ---- a minimal constructor resolver -------------------------------------------------------------

  @SuppressWarnings("unchecked")
  static <T> T build(Class<T> type, MonitoringOdataParser parser, Object service) throws Exception {
    Map<Class<?>, Object> known = new HashMap<>();
    known.put(MonitoringOdataParser.class, parser);
    known.put(ServiceMetadataProvider.class, metadata);
    known.put(service.getClass().getInterfaces()[0], service);
    T obj = (T) resolve(type, known, 0);
    // Field-injected collaborators (@Autowired fields) that the constructor left null.
    for (Class<?> c = type; c != null && c != Object.class; c = c.getSuperclass()) {
      for (Field f : c.getDeclaredFields()) {
        if (Modifier.isStatic(f.getModifiers()) || f.getType().isPrimitive()) {
          continue;
        }
        f.setAccessible(true);
        if (f.get(obj) == null) {
          Object v = resolveOrNull(f.getType(), known, 1);
          if (v != null) {
            f.set(obj, v);
          }
        }
      }
    }
    return obj;
  }

  private static Object resolveOrNull(Class<?> t, Map<Class<?>, Object> known, int depth) {
    try {
      return resolve(t, known, depth);
    } catch (Exception e) {
      return null;
    }
  }

  private static Object resolve(Class<?> t, Map<Class<?>, Object> known, int depth) throws Exception {
    for (Map.Entry<Class<?>, Object> e : known.entrySet()) {
      if (t.isAssignableFrom(e.getKey())) {
        return e.getValue();
      }
    }
    if (t.getName().startsWith("java.") || t.isInterface() || Modifier.isAbstract(t.getModifiers()) || depth > 4) {
      if (t.isInterface() && t.getName().startsWith("com.nutanix.monitoring")) {
        return Mockito.mock(t);
      }
      throw new IllegalArgumentException("cannot build " + t);
    }
    Constructor<?>[] ctors = t.getDeclaredConstructors();
    java.util.Arrays.sort(ctors, (a, b) -> b.getParameterCount() - a.getParameterCount());
    Exception last = null;
    for (Constructor<?> c : ctors) {
      try {
        Class<?>[] ps = c.getParameterTypes();
        Object[] args = new Object[ps.length];
        for (int i = 0; i < ps.length; i++) {
          args[i] = resolve(ps[i], known, depth + 1);
        }
        c.setAccessible(true);
        Object o = c.newInstance(args);
        known.put(t, o);
        return o;
      } catch (Exception e) {
        last = e;
      }
    }
    throw last != null ? last : new IllegalArgumentException("no constructor for " + t);
  }

  // ---- judging a filter by its expression tree ----------------------------------------------------

  public static Expression parse(String endpoint, String filter) throws Exception {
    requestContext();
    ParsedQuery q = parser().buildParsedQuery(endpoint, filter, null, null, null, null, null);
    return q.getFilterInfo().getFilterOption().getExpression();
  }

  /** Top-level AND conjuncts of a filter, each in a canonical form. */
  public static List<String> conjuncts(String endpoint, String filter) throws Exception {
    List<String> out = new ArrayList<>();
    collect(parse(endpoint, filter), out);
    return out;
  }

  private static void collect(Expression e, List<String> out) {
    if (e instanceof Binary && ((Binary) e).getOperator() == BinaryOperatorKind.AND) {
      collect(((Binary) e).getLeftOperand(), out);
      collect(((Binary) e).getRightOperand(), out);
    } else {
      out.add(String.valueOf(e));
    }
  }

  /**
   * Is `combined` exactly (user filter) AND (IAM filter), up to grouping, order and spelling? That is,
   * its top-level AND conjuncts are the user filter's conjuncts plus the IAM filter's conjuncts.
   * Returns null if so, else a reason.
   */
  public static String scopedProblem(String endpoint, String combined, String userFilter, String iamFilter) {
    if (combined == null) {
      return "the list service received no filter at all";
    }
    List<String> got;
    try {
      got = conjuncts(endpoint, combined);
    } catch (Exception e) {
      return "the filter passed downstream does not parse: " + e;
    }
    try {
      List<String> iam = conjuncts(endpoint, iamFilter);
      if (!got.containsAll(iam)) {
        return "IAM filter is not a top-level AND conjunct: conjuncts " + got + " do not include " + iam;
      }
      if (userFilter != null) {
        List<String> user = conjuncts(endpoint, userFilter);
        if (!got.containsAll(user)) {
          return "user filter is not applied as a conjunct: " + got + " do not include " + user;
        }
        List<String> want = new ArrayList<>(user);
        want.addAll(iam);
        if (!new java.util.HashSet<>(want).containsAll(got)) {
          return "unexpected extra conjuncts in " + got + " (expected only " + want + ")";
        }
      }
    } catch (Exception e) {
      return "test filter did not parse (task bug): " + e;
    }
    return null;
  }
}
