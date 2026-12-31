"""Turn incident logs and Alertmanager labels into typed retrieval seeds."""

import json
import re
from dataclasses import dataclass, field

from .entity_resolution import CanonicalEntityResolver
from .extractor import mentions


@dataclass
class IncidentSignal:
    services: list[str] = field(default_factory=list)
    error_codes: list[str] = field(default_factory=list)
    exceptions: list[str] = field(default_factory=list)
    metrics: list[str] = field(default_factory=list)
    k8s_reasons: list[str] = field(default_factory=list)
    normalized_query: str = ""
    seed_entities: list[str] = field(default_factory=list)


def _alert_text(raw):
    if isinstance(raw, str):
        if not raw.lstrip().startswith(("{", "[")):
            return raw
        try:
            parsed = json.loads(raw)
            if not isinstance(parsed, (dict, list)):
                return raw
            raw = parsed
        except ValueError:
            # Block and inline YAML labels are also accepted by the log scanner.
            return raw
    if isinstance(raw, dict):
        alerts = raw.get("alerts", [])
        if not isinstance(alerts, list):
            raise ValueError("Expected a list of alerts")
        raw = [{k: v for k, v in raw.items() if k != "alerts"}, *alerts]
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise ValueError("Expected log text or Alertmanager payload")
    parts = []
    for item in raw:
        for key in ("labels", "commonLabels", "annotations", "commonAnnotations"):
            fields = item.get(key, {})
            if isinstance(fields, dict):
                parts.extend(f"{k}={v}" for k, v in fields.items())
        if not any(
            k in item
            for k in ("labels", "commonLabels", "annotations", "commonAnnotations")
        ):
            parts.extend(f"{k}={v}" for k, v in item.items())
    return "\n".join(parts)


class LogSignatureParser:
    def parse(self, raw) -> IncidentSignal:
        if isinstance(raw, IncidentSignal):
            return raw
        text = _alert_text(raw)
        if not text.strip():
            raise ValueError("Empty query")
        result = IncidentSignal()
        services = result.services
        metrics = result.metrics
        for name, kind in mentions(text):
            if kind == "ERROR_SIGNAL" and name.lower().startswith("http"):
                result.error_codes.append(name[-3:])
            elif kind == "SERVICE":
                services.append(name)
            elif kind == "METRIC":
                metrics.append(name)
        services.extend(
            re.findall(
                r"""\b(?:service(?:_name)?|app|upstream)['"]?\s*[:=]\s*['"]?(?:https?://)?([\w-]+)""",
                text,
                re.I,
            )
        )
        services.extend(
            re.findall(r"\b([\w-]+-(?:svc|service))(?=[.-]|\b)", text, re.I)
        )
        services.extend(
            re.findall(r"\b([A-Za-z][A-Za-z0-9]*(?:Service|Svc))(?=\.)", text)
        )
        metrics.extend(
            re.findall(
                r"""\b(?:alertname|metric|__name__)['"]?\s*[:=]\s*['"]?([\w:.-]+)""",
                text,
                re.I,
            )
        )
        result.error_codes += re.findall(
            r"\b(?:50[234]|ORA-\d+|ERR_\w+|E(?:CONNRESET|CONNREFUSED|TIMEDOUT))\b",
            text,
            re.I,
        )
        if re.search(r"upstream timed out", text, re.I):
            result.error_codes.append("504")
        result.exceptions = re.findall(
            r"\b(?:[A-Za-z_]\w*(?:Exception|Error)|panic|fatal error|runtime error)\b",
            text,
        )
        result.k8s_reasons = re.findall(
            r"\b(?:OOMKilled|CrashLoopBackOff|ImagePullBackOff|Evicted|Readiness probe failed|Exit\s*Code\s*[:=]?\s*137)\b",
            text,
            re.I,
        )
        if re.search(r"exit\s*code\s*[:=]?\s*137", text, re.I):
            result.error_codes.append("137")
            result.k8s_reasons.append("OOMKilled")
        terms = []
        for values, kind in (
            (services, "SERVICE"),
            (metrics, "METRIC"),
            (result.error_codes, "ERROR_SIGNAL"),
            (result.exceptions, "ERROR_SIGNAL"),
            (result.k8s_reasons, "ERROR_SIGNAL"),
        ):
            values[:] = dict.fromkeys(values)
            for value in values:
                if value == "137":
                    continue
                term = (
                    f"HTTP {value}"
                    if values is result.error_codes and value.isdigit()
                    else value
                )
                terms.append(term)
                key = CanonicalEntityResolver.canonical_id(term, kind)
                if key not in result.seed_entities:
                    result.seed_entities.append(key)
        result.normalized_query = " ".join(" ".join([text, *terms]).split())
        return result


class AlertCorrelator(LogSignatureParser):
    def correlate(self, payload) -> IncidentSignal:
        return self.parse(payload)
