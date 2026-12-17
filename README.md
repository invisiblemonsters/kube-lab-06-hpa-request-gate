# Kubernetes Lab 06: HPA CPU Request Gate

Catch an autoscaler wired to the wrong Deployment, or a new sidecar with no
explicit CPU request, before handing the manifests to Kubernetes. A Pod-wide
CPU utilization metric uses CPU requests as its denominator, not CPU limits.
The gate reports which containers are counted, the total in millicores, and
any container missing a positive request.

[Lab 05](https://github.com/invisiblemonsters/kube-lab-05-deployment-revision-gate)
kept Deployment intent separate from rollout observations. Here, an HPA can
change the live replica count, so a fixed `spec.replicas` in the desired
manifest earns a warning: reapplying it can reset the HPA's count. This lab
checks configuration only; its report always says `observed_health: not_checked`.

## Try it offline

From the repository root, using Python 3.10+ with no dependencies:

```sh
python check_hpa.py examples/deployment.json examples/hpa.json
```

The Pod declares `375m`: `250m` for `web`, `100m` for `worker`, and `25m`
for the restartable `log-tail` init container (`restartPolicy: Always`).
The one-shot `setup` init container does not count. At a target of 70%,
`375m` is the request denominator, not a prediction of the observed usage
or of the next replica count.

```sh
python check_hpa.py examples/missing-sidecar-request.json examples/hpa.json
```

That fixture keeps the sidecar's CPU **limit** but drops its request. The gate
reports `missing_cpu_request` for `log-tail` and leaves the total `null`
instead of giving a misleading partial total.

The two input files are each one JSON manifest: an `apps/v1` Deployment and
an `autoscaling/v2` HPA. The reference must name the Deployment in the HPA's
namespace. `--namespace NAME` sets the fallback for either manifest when its
namespace is omitted (default: `default`); it never overrides an explicit one.
The HPA must have one `Resource`/`cpu`/`Utilization` metric and positive
replica bounds, with `minReplicas` defaulting to 1. A declared zero Deployment
replica count gets a second warning: an actual target at scale zero disables
CPU-based scaling for this type of HPA.

- **0:** The checked request and target contract passes; warnings are advisory.
- **1:** Target mismatch or a missing/zero explicit request. See `problems`.
- **2:** Malformed, unreadable, or unsupported input. See stderr.

## Tests

```sh
python -m unittest discover -s tests -v
```

The suite uses only synthetic manifests and subprocesses, not a cluster.

## Limitations

This is deliberately stricter than admission: it does not infer requests from
limits, namespace defaults, or mutations. It accepts nonnegative integral
cores (integer or string), decimal strings with up to three fractional digits,
and integer `m` strings. It does not implement general Kubernetes quantity
syntax, Pod-level resources, `ContainerResource`, multiple metrics, or full
API schema validation. It looks at a single desired Pod template, not mixed
revisions during rollout. It does not read status, fetch metrics, model HPA
behavior, or predict replica changes. See the [HPA documentation](https://kubernetes.io/docs/concepts/workloads/autoscaling/horizontal-pod-autoscale/)
for those controller behaviors.

MIT licensed.
