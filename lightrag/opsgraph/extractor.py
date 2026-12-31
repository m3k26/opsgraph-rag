"""Extract line-level evidence from Markdown prose, fields and relation tables."""

import re
from copy import copy

from .entity_resolution import CanonicalEntityResolver, DEPLOY, OOM, SERVICES
from .models import CausalEdge, OpsChunk, OpsDocument, OpsEntity

_RESOURCE = r"[a-z0-9]+(?:[-_.][a-z0-9]+)*"
_PATTERNS = {
    "ERROR_SIGNAL": rf"{OOM}|http[-_ ]?[45]\d\d|ora-\d+|err_[a-z0-9_]+|"
    r"CrashLoopBackOff|ImagePullBackOff|Evicted|[a-z]+Exception|"
    r"connection timeout|row[- ]lock contention|thread pool exhaustion|"
    r"slow rpc|连接超时|行锁争用|线程池耗尽",
    "DATABASE": rf"(?:mysql|postgres(?:ql)?|tidb|mongodb|oracle)(?:[-_.]{_RESOURCE})?"
    rf"|{_RESOURCE}[-_](?:mysql|postgres|db|tidb)",
    "MIDDLEWARE": rf"(?:redis|kafka|rabbitmq|nginx|envoy)(?:[-_.]{_RESOURCE})?"
    rf"|{_RESOURCE}[-_](?:redis|kafka)",
    "INFRA": rf"coredns|(?:k8s|istio|node|pod)[-/]{_RESOURCE}|kubernetes",
    "SERVICE": rf"{DEPLOY}{_RESOURCE}|{_RESOURCE}[-_](?:svc|service)(?:-prod)?|"
    r"(?-i:[A-Za-z0-9]+(?:Service|Svc))|api[- ]gateway|" + "|".join(SERVICES),
    "METRIC": r"p(?:50|90|95|99)(?: latency)?|cpu usage|memory usage|"
    r"[a-z][a-z0-9_]*_(?:total|seconds|bytes|count|rate|usage|bucket)|"
    r"错误率|延迟",
    "RUNBOOK_ACTION": r"(?:kubectl|rollback|roll back|restart|scale|add index|"
    r"create index|increase|回滚|重启|扩容|添加索引).+",
}
MENTION = re.compile(
    r"(?<![a-z0-9_.-])(?:"
    + "|".join(f"(?P<{kind}>{pattern})" for kind, pattern in _PATTERNS.items())
    + r")(?![a-z0-9_-])",
    re.I,
)
_LINKS = {
    "CAUSED_BY": r"caused[ _-]by|due to|because of|root cause|根因是|源于|由于|<-|←",
    "TRIGGERS": r"triggers?|causes?|leads? to|导致|引发|触发|->|→",
    "DEPENDS_ON": r"depends?[ _-]on|calls?|依赖|调用",
    "EMITS_ERROR": r"emits?(?:[ _-]error)?|returns?|reports?|报错|返回",
    "MITIGATED_BY": r"mitigated[ _-]by|resolved by|fixed by|缓解措施|修复方式",
}
LINK = re.compile("|".join(f"(?P<{k}>{v})" for k, v in _LINKS.items()), re.I)
LABELED_ARROW = re.compile(r"-+\[?(" + "|".join(_LINKS) + r")\]?-+>", re.I)
FIELDS = {
    "service": "SERVICE",
    "服务": "SERVICE",
    "database": "DATABASE",
    "middleware": "MIDDLEWARE",
    "infra": "INFRA",
    "metric": "METRIC",
    "symptom": "ERROR_SIGNAL",
    "error": "ERROR_SIGNAL",
    "症状": "ERROR_SIGNAL",
    "root cause": "CAUSED_BY",
    "根因": "CAUSED_BY",
    "cause": "CAUSED_BY",
    "mitigation": "MITIGATED_BY",
    "remediation": "MITIGATED_BY",
    "action": "MITIGATED_BY",
    "修复": "MITIGATED_BY",
    "处置": "MITIGATED_BY",
    "depends on": "DEPENDS_ON",
    "依赖": "DEPENDS_ON",
}


def mentions(text: str) -> list[tuple[str, str]]:
    return [(m.group(), m.lastgroup) for m in MENTION.finditer(text)]


class OpsExtractor:
    def extract(
        self, document: OpsDocument
    ) -> tuple[list[OpsChunk], list[OpsEntity], list[CausalEdge]]:
        resolver = CanonicalEntityResolver()
        chunks = []
        edges = {}
        heading = ""
        service = symptom = cause = None
        columns = []

        for number, line in enumerate(document.content.splitlines(), 1):
            line = re.sub(r"^\s*(?:[-*+]\s+|\d+[.)]\s+)", "", line).strip()
            if not line or line.startswith(("~~~", "```")):
                continue
            clean = line.replace("`", "").replace("**", "")
            clean = LABELED_ARROW.sub(r" \1 ", clean)
            is_heading = clean.startswith("#")
            if is_heading:
                heading = clean.lstrip("# ").strip(":：")
                clean = heading
                if line.startswith("# "):
                    service = symptom = cause = None
            chunk = OpsChunk(
                f"{document.doc_id}:{number}", document.doc_id, line, heading
            )

            def record(value: str, kind: str = "") -> OpsEntity:
                found = mentions(value)
                if kind == "RUNBOOK_ACTION" or not found:
                    name, category = value.strip(" .。"), kind or "ERROR_SIGNAL"
                else:
                    name, category = found[0]
                chunk.mentions.append(name)
                # Keep this occurrence's spelling for the unresolved baseline.
                occurrence = copy(
                    resolver.resolve(name, category, chunk.chunk_id, document.doc_id)
                )
                occurrence.name = name
                return occurrence

            def connect(left: OpsEntity, relation: str, right: OpsEntity) -> None:
                if left.entity_id == right.entity_id:
                    return
                left.source_chunk_ids.add(chunk.chunk_id)
                edge = CausalEdge(
                    left.entity_id, relation, right.entity_id, {chunk.chunk_id}
                )
                edges[edge.key] = (
                    edges[edge.key].merge(edge) if edge.key in edges else edge
                )
                chunk.raw_edges.append((left.name, relation, right.name))

            if "|" in clean:
                cells = [v.strip() for v in clean.strip("|").split("|")]
                if all(re.fullmatch(r"[:-]+", v) for v in cells):
                    continue
                if cells[0].lower() in {
                    "service",
                    "source",
                    "caller",
                    "服务",
                    "symptom",
                }:
                    columns = cells
                    continue
                if len(cells) == 2 and len(columns) == 2:
                    clean = f"{cells[0]} {columns[1]} {cells[1]}"
                else:
                    clean = " ".join(cells)
            else:
                columns = []

            label, *body = re.split("[:：]", clean, maxsplit=1)
            field = (
                FIELDS.get(label.lower().strip())
                if body
                else FIELDS.get(heading.lower())
            )
            value = body[0].strip() if body and field else clean
            if is_heading and field and not body:
                continue
            if not value:
                continue
            chunks.append(chunk)
            if field == "MITIGATED_BY" or re.match(
                _PATTERNS["RUNBOOK_ACTION"], value, re.I
            ):
                action = record(value, "RUNBOOK_ACTION")
                if anchor := cause or symptom or service:
                    connect(anchor, "MITIGATED_BY", action)
                continue

            parts = list(LINK.finditer(value))
            if parts and value[: parts[0].start()].strip(" -["):
                left = record(value[: parts[0].start()].strip(" -[]"))
                for i, match in enumerate(parts):
                    relation = match.lastgroup
                    end = parts[i + 1].start() if i + 1 < len(parts) else len(value)
                    tail = value[match.end() : end].strip(" :：-[]")
                    if relation == "MITIGATED_BY":
                        tail = value[match.end() :].strip(" :：-[]")
                    if not tail:
                        break
                    kind = {
                        "DEPENDS_ON": "SERVICE",
                        "MITIGATED_BY": "RUNBOOK_ACTION",
                    }.get(relation, "")
                    right = record(tail, kind)
                    connect(left, relation, right)
                    if relation == "CAUSED_BY":
                        symptom, cause = left, right
                    elif relation == "TRIGGERS":
                        cause, symptom = left, right
                    elif relation == "EMITS_ERROR":
                        service, symptom, cause = left, right, None
                    elif relation == "MITIGATED_BY":
                        break
                    left = right
                continue

            found = mentions(value)
            if not found and field:
                found = [
                    (
                        value,
                        field
                        if field in _PATTERNS
                        else "SERVICE"
                        if field == "DEPENDS_ON"
                        else "ERROR_SIGNAL",
                    )
                ]
            for name, kind in found:
                entity = record(name, kind)
                if field == "CAUSED_BY":
                    cause = entity
                    if anchor := symptom or service:
                        connect(anchor, field, entity)
                elif field == "DEPENDS_ON" and service:
                    connect(service, field, entity)
                elif kind == "SERVICE":
                    service = entity
                elif kind == "ERROR_SIGNAL":
                    symptom, cause = entity, None
                    if service:
                        connect(service, "EMITS_ERROR", entity)
        return chunks, list(resolver.entities.values()), list(edges.values())
