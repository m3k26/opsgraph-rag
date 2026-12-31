import json
from unittest import TestCase
from lightrag.opsgraph import AlertCorrelator, LogSignatureParser, OpsGraphEngine

try:
    import pytest
except ModuleNotFoundError:
    pass
else:
    pytestmark = pytest.mark.offline


class SignatureTests(TestCase):
    def test_stacks(self):
        for log, expected in [
            (
                "java.net.SocketTimeoutException: read timed out\n at com.example.Main",
                "SocketTimeoutException",
            ),
            (
                "Traceback (most recent call last):\n  File 'a.py'\nTimeoutError: ERR_REDIS_POOL_TIMEOUT",
                "TimeoutError",
            ),
            (
                "panic: runtime error: index out of range\ngoroutine 1 [running]:",
                "panic",
            ),
        ]:
            with self.subTest(log=log):
                signal = LogSignatureParser().parse(log)
                self.assertIn(expected, signal.exceptions)
                self.assertIn("err:" + expected.lower(), signal.seed_entities)

    def test_kubernetes(self):
        result = LogSignatureParser().parse(
            "pod/order-svc-78abc CrashLoopBackOff ExitCode 137 Readiness probe failed"
        )
        self.assertIn("svc:order", result.seed_entities)
        self.assertIn("err:oom_killed", result.seed_entities)
        self.assertIn("OOMKilled", result.k8s_reasons)
        self.assertIn("Readiness probe failed", result.k8s_reasons)
        self.assertIn("CrashLoopBackOff", result.k8s_reasons)

    def test_gateway(self):
        for code in ("502", "503", "504"):
            with self.subTest(code=code):
                signal = LogSignatureParser().parse(
                    f'Envoy "GET / HTTP/2" {code} UT upstream=checkout-svc'
                )
                self.assertIn(code, signal.error_codes)
                self.assertIn("err:http_" + code, signal.seed_entities)
                self.assertIn("checkout-svc", signal.services)

    def test_alert_diagnosis(self):
        engine = OpsGraphEngine()
        self.addCleanup(engine.close)
        engine.ingest_document(
            "incident", "checkout-svc caused by slow RPC\nMitigation: restart workers"
        )
        alert = {
            "alerts": [
                {
                    "labels": {"service": "checkout", "alertname": "LatencyHigh"},
                    "annotations": {"summary": "p99 latency spike"},
                }
            ]
        }
        for raw in (
            json.dumps(alert),
            alert,
            "alerts:\n  - labels:\n      service: checkout\n      alertname: LatencyHigh\n    annotations:\n      summary: p99 latency spike",
        ):
            with self.subTest(raw=raw):
                signal = AlertCorrelator().correlate(raw)
                self.assertIn("LatencyHigh", signal.metrics)
                self.assertIn("p99 latency", signal.normalized_query)
                report = engine.diagnose(signal)
                self.assertIn("svc:checkout", report.seeds)
                self.assertEqual(report.root_causes, ["err:slow-rpc"])
                self.assertEqual(report.recommendations, ["restart workers"])
