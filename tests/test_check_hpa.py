import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from check_hpa import Invalid, check, cpu_millis, load


ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"


class RequestGateTests(unittest.TestCase):
    def setUp(self):
        self.deployment = load(EXAMPLES / "deployment.json")
        self.hpa = load(EXAMPLES / "hpa.json")
        self.pod = self.deployment["spec"]["template"]["spec"]
        self.hpa_spec = self.hpa["spec"]
        self.metric = self.hpa_spec["metrics"][0]

    def test_success_counts_long_running_containers_only(self):
        result = check(self.deployment, self.hpa)
        self.assertEqual(result["preflight"], "pass")
        self.assertEqual(result["pod_request_millicores"], 375)
        self.assertEqual(result["target_cpu_utilization_percent"], 70)
        self.assertEqual(result["containers"], [
            {"name": "web", "role": "regular", "request_millicores": 250},
            {"name": "worker", "role": "regular", "request_millicores": 100},
            {"name": "log-tail", "role": "native_sidecar", "request_millicores": 25},
        ])
        self.assertEqual(result["warnings"], [])
        self.assertEqual(result["problems"], [])

    def test_missing_native_sidecar_request_is_not_inferred_from_limits(self):
        result = check(load(EXAMPLES / "missing-sidecar-request.json"), self.hpa)
        self.assertEqual(result["preflight"], "fail")
        self.assertIsNone(result["pod_request_millicores"])
        self.assertEqual(result["problems"], [{"code": "missing_cpu_request", "container": "log-tail"}])

    def test_missing_and_zero_regular_requests_are_distinct(self):
        del self.pod["containers"][0]["resources"]
        self.pod["containers"][1]["resources"]["requests"]["cpu"] = "0m"
        result = check(self.deployment, self.hpa)
        self.assertEqual(result["problems"], [
            {"code": "missing_cpu_request", "container": "web"},
            {"code": "zero_cpu_request", "container": "worker"},
        ])
        self.assertEqual([row["request_millicores"] for row in result["containers"]], [None, 0, 25])
        self.assertIsNone(result["pod_request_millicores"])

    def test_target_name_and_namespace_must_both_match(self):
        for ns, name in [("elsewhere", "demo-web"), ("demo", "another-app")]:
            with self.subTest(ns=ns, name=name):
                self.deployment["metadata"].update(namespace=ns, name=name)
                result = check(self.deployment, self.hpa)
                self.assertEqual(result["preflight"], "fail")
                self.assertEqual(result["problems"], [{"code": "target_mismatch"}])
                self.assertNotIn("pod_request_millicores", result)

    def test_namespace_fallback_does_not_override_explicit_namespaces(self):
        del self.hpa["metadata"]["namespace"]
        self.assertEqual(check(self.deployment, self.hpa)["preflight"], "fail")
        self.assertEqual(check(self.deployment, self.hpa, "demo")["preflight"], "pass")
        del self.deployment["metadata"]["namespace"]
        self.assertEqual(check(self.deployment, self.hpa)["scale_target"], "default/demo-web")

    def test_default_minimum_and_invalid_bounds(self):
        del self.hpa_spec["minReplicas"]
        self.assertEqual(check(self.deployment, self.hpa)["min_replicas"], 1)
        for minimum, maximum in [(0, 8), (9, 8), (True, 8), (1, "8"), (1, 2**31)]:
            with self.subTest(minimum=minimum, maximum=maximum):
                self.hpa_spec.update(minReplicas=minimum, maxReplicas=maximum)
                with self.assertRaisesRegex(Invalid, "Replicas"):
                    check(self.deployment, self.hpa)

    def test_explicit_replica_warnings_are_not_a_health_check(self):
        self.hpa["status"] = {"conditions": [{"type": "ScalingActive", "status": "False"}]}
        self.deployment["status"] = {"availableReplicas": 0}
        self.deployment["spec"]["replicas"] = 3
        self.assertEqual(check(self.deployment, self.hpa)["warnings"], ["explicit_deployment_replicas"])
        self.deployment["spec"]["replicas"] = 0
        result = check(self.deployment, self.hpa)
        self.assertEqual(result["warnings"], [
            "explicit_deployment_replicas", "zero_replicas_would_disable_cpu_autoscaling",
        ])
        self.assertEqual(result["preflight"], "pass")
        self.assertEqual(result["observed_health"], "not_checked")

    def test_no_empty_target_and_no_unsupported_target_kind(self):
        self.hpa_spec["scaleTargetRef"]["name"] = ""
        with self.assertRaisesRegex(Invalid, "scaleTargetRef.name"):
            check(self.deployment, self.hpa)
        self.hpa_spec["scaleTargetRef"]["kind"] = "StatefulSet"
        with self.assertRaisesRegex(Invalid, "apps/v1 Deployment"):
            check(self.deployment, self.hpa)

    def test_unsupported_metrics_cannot_silently_pass(self):
        average = {"type": "Resource", "resource": {"name": "cpu", "target": {
            "type": "AverageValue", "averageValue": "200m",
        }}}
        for metrics in ([], [self.metric, self.metric], [{"type": "ContainerResource"}], [average]):
            with self.subTest(metrics=metrics):
                self.hpa_spec["metrics"] = metrics
                with self.assertRaisesRegex(Invalid, "one Resource CPU Utilization"):
                    check(self.deployment, self.hpa)

    def test_utilization_can_exceed_100_percent_of_requests(self):
        self.metric["resource"]["target"]["averageUtilization"] = 125
        self.assertEqual(check(self.deployment, self.hpa)["target_cpu_utilization_percent"], 125)

    def test_pod_level_resources_are_unsupported(self):
        self.pod["resources"] = {"requests": {"cpu": "300m"}}
        with self.assertRaisesRegex(Invalid, "Pod-level resources"):
            check(self.deployment, self.hpa)

    def test_duplicate_container_name_is_rejected_across_lists(self):
        self.pod["initContainers"][0]["name"] = "web"
        with self.assertRaisesRegex(Invalid, "duplicate container"):
            check(self.deployment, self.hpa)

    def test_exact_conversion_and_unsupported_cpu_notation(self):
        for quantity, milli in [("0.001", 1), ("1.002", 1002), ("0004m", 4), (2, 2000), ("2", 2000)]:
            with self.subTest(quantity=quantity):
                self.assertEqual(cpu_millis(quantity, "cpu"), milli)
        for quantity in ("0.0009", "1e-3", "-10m", "1m ", "", 0.25, True, None, "9999999999999999999m"):
            with self.subTest(quantity=quantity):
                with self.assertRaisesRegex(Invalid, "cpu"):
                    cpu_millis(quantity, "cpu")

    def test_total_overflow_is_rejected(self):
        self.pod["containers"][0]["resources"]["requests"]["cpu"] = f"{2**63 - 1}m"
        with self.assertRaisesRegex(Invalid, "total per-Pod"):
            check(self.deployment, self.hpa)


class CliTests(unittest.TestCase):
    @staticmethod
    def run_cli(deployment, *args):
        return subprocess.run(
            [sys.executable, str(ROOT / "check_hpa.py"), str(deployment), str(EXAMPLES / "hpa.json"), *args],
            capture_output=True, timeout=10,
        )

    def test_exit_codes_and_json_output_for_both_fixtures(self):
        for name, code, state in [("deployment", 0, "pass"), ("missing-sidecar-request", 1, "fail")]:
            with self.subTest(name=name):
                proc = self.run_cli(EXAMPLES / f"{name}.json")
                self.assertEqual(proc.returncode, code, proc.stderr)
                self.assertEqual(proc.stderr, b"")
                self.assertEqual(json.loads(proc.stdout)["preflight"], state)

    def test_invalid_json_does_not_emit_a_passing_report(self):
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "bad.json"
            for data, diagnostic in [(b"{", b"error:"), (b'{"x":1,"x":2}', b"duplicate JSON key"),
                                     (b'{"value": NaN}', b"invalid JSON constant")]:
                with self.subTest(data=data):
                    path.write_bytes(data)
                    proc = self.run_cli(path)
                    self.assertEqual(proc.returncode, 2)
                    self.assertIn(diagnostic, proc.stderr)
                    self.assertEqual(proc.stdout, b"")


if __name__ == "__main__":
    unittest.main()
