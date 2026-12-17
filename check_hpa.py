"""Offline preflight for an autoscaling/v2 CPU-utilization HPA."""

import argparse
import json
from pathlib import Path
import re
import sys


class Invalid(ValueError):
    """Input is malformed or outside the supported subset."""


def obj(value, path):
    if not isinstance(value, dict):
        raise Invalid(f"{path}: expected an object")
    return value


def array(value, path):
    if not isinstance(value, list):
        raise Invalid(f"{path}: expected an array")
    return value


def text(value, path):
    if not isinstance(value, str) or not value or value.strip() != value:
        raise Invalid(f"{path}: expected a nonempty, unpadded string")
    return value


def count(value, path, minimum=1):
    if type(value) is not int or not minimum <= value <= 2**31 - 1:
        raise Invalid(f"{path}: expected an int32 >= {minimum}")
    return value


def manifest(value, api, kind, namespace):
    value = obj(value, kind)
    if (value.get("apiVersion"), value.get("kind")) != (api, kind):
        raise Invalid(f"expected a single {api} {kind} object")
    meta = obj(value.get("metadata"), f"{kind}.metadata")
    ns = text(meta.get("namespace", namespace), f"{kind}.metadata.namespace")
    name = text(meta.get("name"), f"{kind}.metadata.name")
    return (ns, name), obj(value.get("spec"), f"{kind}.spec")


def cpu_millis(value, path):
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str):
        raise Invalid(f'{path}: use whole cores or strings such as "0.25" or "250m"')
    milli = re.fullmatch(r"([0-9]{1,19})m", value)
    cores = re.fullmatch(r"([0-9]{1,19})(?:\.([0-9]{1,3}))?", value)
    if milli:
        result = int(milli[1])
    elif cores:
        result = 1000 * int(cores[1]) + int((cores[2] or "").ljust(3, "0"))
    else:
        raise Invalid(f'{path}: use whole cores or strings such as "0.25" or "250m"')
    if result > 2**63 - 1:
        raise Invalid(f"{path}: exceeds the int64 millicore range")
    return result


def cpu_target(spec):
    metrics = array(spec.get("metrics"), "HPA.spec.metrics")
    unsupported = "HPA.spec.metrics: expected exactly one Resource CPU Utilization metric"
    if len(metrics) != 1:
        raise Invalid(unsupported)
    metric = obj(metrics[0], "HPA.spec.metrics[0]")
    if metric.get("type") != "Resource":
        raise Invalid(unsupported)
    resource = obj(metric.get("resource"), "HPA.spec.metrics[0].resource")
    if resource.get("name") != "cpu":
        raise Invalid(unsupported)
    target = obj(resource.get("target"), "HPA.spec.metrics[0].resource.target")
    if target.get("type") != "Utilization" or "value" in target or "averageValue" in target:
        raise Invalid(unsupported)
    return count(target.get("averageUtilization"), "HPA CPU averageUtilization")


def pod_requests(deployment_spec):
    base = "Deployment.spec.template"
    pod = obj(obj(deployment_spec.get("template"), base).get("spec"), f"{base}.spec")
    base += ".spec"
    if "resources" in pod:
        raise Invalid(f"{base}.resources: Pod-level resources are not modeled")
    containers = array(pod.get("containers"), f"{base}.containers")
    if not containers:
        raise Invalid(f"{base}.containers: expected at least one regular container")
    init = array(pod.get("initContainers", []), f"{base}.initContainers")
    names, rows, problems = set(), [], []
    for field, group in (("containers", containers), ("initContainers", init)):
        for index, raw in enumerate(group):
            path = f"{base}.{field}[{index}]"
            container = obj(raw, path)
            name = text(container.get("name"), f"{path}.name")
            if name in names:
                raise Invalid(f"{path}.name: duplicate container {name!r}")
            names.add(name)
            sidecar = field == "initContainers"
            if sidecar and container.get("restartPolicy") != "Always":
                continue
            path += ".resources"
            resources = obj(container.get("resources", {}), path)
            requests = obj(resources.get("requests", {}), f"{path}.requests")
            row = {"name": name, "role": "native_sidecar" if sidecar else "regular"}
            milli = cpu_millis(requests["cpu"], f"{path}.requests.cpu") if "cpu" in requests else None
            row["request_millicores"] = milli
            rows.append(row)
            if not milli:
                code = "missing_cpu_request" if milli is None else "zero_cpu_request"
                problems.append({"code": code, "container": name})
    total = None if problems else sum(row["request_millicores"] for row in rows)
    if total is not None and total > 2**63 - 1:
        raise Invalid("total per-Pod CPU request exceeds the int64 millicore range")
    return rows, total, problems


def check(deployment, hpa, namespace="default"):
    namespace = text(namespace, "namespace fallback")
    deploy_id, deploy_spec = manifest(deployment, "apps/v1", "Deployment", namespace)
    hpa_id, hpa_spec = manifest(hpa, "autoscaling/v2", "HorizontalPodAutoscaler", namespace)
    ref = obj(hpa_spec.get("scaleTargetRef"), "HPA.spec.scaleTargetRef")
    if (ref.get("apiVersion"), ref.get("kind")) != ("apps/v1", "Deployment"):
        raise Invalid("HPA.spec.scaleTargetRef: expected an explicit apps/v1 Deployment")
    target_id = (hpa_id[0], text(ref.get("name"), "HPA.spec.scaleTargetRef.name"))
    minimum = count(hpa_spec.get("minReplicas", 1), "HPA.spec.minReplicas")
    maximum = count(hpa_spec.get("maxReplicas"), "HPA.spec.maxReplicas")
    if minimum > maximum:
        raise Invalid("HPA.spec.minReplicas must not exceed maxReplicas")
    report = {
        "hpa": "/".join(hpa_id),
        "deployment": "/".join(deploy_id),
        "scale_target": "/".join(target_id),
        "min_replicas": minimum,
        "max_replicas": maximum,
        "target_cpu_utilization_percent": cpu_target(hpa_spec),
        "observed_health": "not_checked",
        "warnings": [],
    }
    if target_id != deploy_id:
        return {**report, "preflight": "fail", "problems": [{"code": "target_mismatch"}]}
    if "replicas" in deploy_spec:
        replicas = count(deploy_spec["replicas"], "Deployment.spec.replicas", minimum=0)
        report["warnings"].append("explicit_deployment_replicas")
        if replicas == 0:
            report["warnings"].append("zero_replicas_would_disable_cpu_autoscaling")
    rows, total, problems = pod_requests(deploy_spec)
    return {
        **report,
        "preflight": "fail" if problems else "pass",
        "containers": rows,
        "pod_request_millicores": total,
        "problems": problems,
    }


def unique_object(pairs):
    record = {}
    for key, value in pairs:
        if key in record:
            raise Invalid(f"duplicate JSON key: {key!r}")
        record[key] = value
    return record


def invalid_constant(value):
    raise Invalid(f"invalid JSON constant: {value}")


def load(path):
    with path.open(encoding="utf-8") as stream:
        return json.load(stream, object_pairs_hook=unique_object, parse_constant=invalid_constant)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("deployment", type=Path)
    parser.add_argument("hpa", type=Path)
    parser.add_argument("--namespace", default="default", help="fallback for omitted namespaces")
    args = parser.parse_args(argv)
    try:
        report = check(load(args.deployment), load(args.hpa), args.namespace)
    except (OSError, ValueError, RecursionError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return int(report["preflight"] == "fail")


if __name__ == "__main__":
    raise SystemExit(main())