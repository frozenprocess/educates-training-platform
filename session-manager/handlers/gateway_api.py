"""Helpers for emitting HTTPRoute resources alongside or instead of Ingress
resources during the Gateway API migration.

Phases 5-7 of the migration plan use these helpers to convert per-session,
per-environment and per-portal Ingress bodies into HTTPRoute bodies that
attach to the shared educates Gateway provisioned by the educates-gateway
ytt sub-package.

The conversion is intentionally lossy: a number of nginx-specific Ingress
annotations have no portable Gateway API equivalent and are dropped with a
log message. See developer-docs/gateway-api-migration.md for the full
translation table.
"""

import logging

from .helpers import xget

logger = logging.getLogger("educates.gateway_api")


_PATH_TYPE_TO_MATCH_TYPE = {
    "Prefix": "PathPrefix",
    "Exact": "Exact",
    "ImplementationSpecific": "PathPrefix",
}


def should_use_gateway_api(spec, *, global_default):
    """Resolve the per-resource Gateway API toggle.

    spec is the Ingress sub-block from a CRD instance (e.g.
    spec.portal.ingress for TrainingPortal). When the resource carries
    `gatewayApi.enabled: true|false` that explicit value wins; otherwise
    the cluster-wide default is used.
    """

    explicit = xget(spec, "gatewayApi.enabled")
    if explicit is None:
        return bool(global_default)
    return bool(explicit)


def httproutes_from_ingress(
    ingress_body,
    *,
    gateway_name,
    gateway_namespace,
    gateway_listener,
):
    """Convert one Ingress body into a list of HTTPRoute bodies.

    Each `spec.rules[]` entry on the Ingress (one host) produces one
    HTTPRoute. With a single rule the HTTPRoute keeps the Ingress name; with
    multiple rules each HTTPRoute gets a `-<index>` suffix so the names
    remain unique within the namespace.

    Caller is responsible for creating the resulting HTTPRoute objects in
    the same namespace as the Ingress so namespace-level garbage collection
    cleans them up alongside the Ingress when the parent CR is deleted.
    """

    metadata = ingress_body.get("metadata", {})
    spec = ingress_body.get("spec", {})

    name_base = metadata["name"]
    namespace = metadata["namespace"]
    labels = dict(metadata.get("labels", {}))
    annotations = dict(metadata.get("annotations", {}))

    timeouts = _timeouts_from_annotations(annotations)
    _warn_on_dropped_annotations(name_base, namespace, annotations)

    parent_ref = {
        "name": gateway_name,
        "namespace": gateway_namespace,
        "sectionName": gateway_listener,
    }

    rules_in = spec.get("rules", [])
    httproutes = []

    for index, rule in enumerate(rules_in):
        host = rule.get("host")
        paths = xget(rule, "http.paths", [])

        if not host:
            logger.warning(
                "Skipping rule %d on Ingress %s/%s: empty host (default "
                "backend rules cannot be expressed as an HTTPRoute).",
                index,
                namespace,
                name_base,
            )
            continue

        suffix = "" if len(rules_in) == 1 else f"-{index}"
        httproute_rules = [
            _httproute_rule_from_ingress_path(path, timeouts) for path in paths
        ]

        httproutes.append(
            {
                "apiVersion": "gateway.networking.k8s.io/v1",
                "kind": "HTTPRoute",
                "metadata": {
                    "name": f"{name_base}{suffix}",
                    "namespace": namespace,
                    "labels": labels,
                },
                "spec": {
                    "parentRefs": [parent_ref],
                    "hostnames": [host],
                    "rules": httproute_rules,
                },
            }
        )

    return httproutes


def _httproute_rule_from_ingress_path(path, timeouts):
    backend_service = xget(path, "backend.service", {})
    rule = {
        "matches": [
            {
                "path": {
                    "type": _PATH_TYPE_TO_MATCH_TYPE.get(
                        path.get("pathType", "Prefix"), "PathPrefix"
                    ),
                    "value": path.get("path", "/"),
                }
            }
        ],
        "backendRefs": [
            {
                "name": backend_service.get("name"),
                "port": xget(backend_service, "port.number"),
            }
        ],
    }
    if timeouts:
        rule["timeouts"] = dict(timeouts)
    return rule


def _timeouts_from_annotations(annotations):
    """Translate nginx / contour timeout annotations into HTTPRoute timeouts.

    The HTTPRoute `timeouts.request` field is the end-to-end client request
    timeout (matches contour's `response-timeout` and nginx's
    `proxy-send-timeout`). `timeouts.backendRequest` covers each individual
    upstream attempt (matches nginx's `proxy-read-timeout`).
    """

    timeouts = {}

    contour_response = annotations.get("projectcontour.io/response-timeout")
    nginx_send = annotations.get("nginx.ingress.kubernetes.io/proxy-send-timeout")
    if contour_response:
        timeouts["request"] = contour_response
    elif nginx_send:
        timeouts["request"] = f"{nginx_send}s"

    nginx_read = annotations.get("nginx.ingress.kubernetes.io/proxy-read-timeout")
    if nginx_read:
        timeouts["backendRequest"] = f"{nginx_read}s"

    return timeouts


_DROPPED_WITH_NOTE = {
    # SSL redirect is now handled by the catch-all redirect HTTPRoute that
    # the educates-gateway package attaches to the HTTP listener. Dropping
    # silently - this is exactly the right behavior on the Gateway path.
    "ingress.kubernetes.io/force-ssl-redirect": None,
    "nginx.ingress.kubernetes.io/ssl-redirect": None,
    "nginx.ingress.kubernetes.io/force-ssl-redirect": None,
    # Modern Contour proxies websockets transparently in HTTPRoute mode; the
    # explicit annotation is no longer needed. Logged as info, not warning.
    "projectcontour.io/websocket-routes": "info",
    # CORS has no portable Gateway API equivalent. Caller must add explicit
    # ResponseHeaderModifier filters per route, or move CORS into the
    # workshop application.
    "nginx.ingress.kubernetes.io/enable-cors": "warning",
    # proxy-body-size is a listener-level setting on Gateway API. Configure
    # it via ContourConfiguration (or split the registry onto its own
    # Gateway / listener) - it cannot be expressed per HTTPRoute.
    "nginx.ingress.kubernetes.io/proxy-body-size": "warning",
}


def _warn_on_dropped_annotations(name, namespace, annotations):
    for key, level in _DROPPED_WITH_NOTE.items():
        if key not in annotations:
            continue
        if level == "warning":
            logger.warning(
                "Ingress %s/%s annotation %s has no portable Gateway API "
                "equivalent and was dropped from the generated HTTPRoute. "
                "Configure equivalent behavior on the shared Gateway or "
                "via per-route filters.",
                namespace,
                name,
                key,
            )
        elif level == "info":
            logger.info(
                "Ingress %s/%s annotation %s is no longer required: modern "
                "Contour handles this transparently in HTTPRoute mode.",
                namespace,
                name,
                key,
            )
