"""Typed identity keys are the hard gate. Similarity only ranks query matches."""

import re
import unicodedata
from difflib import SequenceMatcher

from .models import PREFIX, OpsEntity

SERVICES = {
    "结算服务": "checkout",
    "订单服务": "order",
    "支付服务": "payment",
    "库存服务": "inventory",
    "用户服务": "user",
    "认证服务": "auth",
    "网关": "api-gateway",
    "API网关": "api-gateway",
}
OOM = r"oom[-_ ]?killed|exit[-_ ]?code\s*[:=]?\s*137|容器内存溢出终止|内存溢出强杀"
DEPLOY = r"(?:deploy(?:ment)?(?:\.apps)?|svc|service)/"


def slug(name: str, kind: str) -> str:
    name = unicodedata.normalize("NFKC", name).strip()
    if kind == "SERVICE":
        name = re.sub("^" + DEPLOY, "", name, flags=re.I)
        name = SERVICES.get(name, name)
        name = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "-", name)
        name = re.sub(r"[-_ ](?:svc|service)(?:[-_ ]prod)?$", "", name, flags=re.I)
    if kind == "ERROR_SIGNAL":
        if re.fullmatch(OOM, name, re.I):
            return "oom_killed"
        if match := re.fullmatch(r"http[-_ ]?([45]\d\d)", name, re.I):
            return "http_" + match[1]
    if kind in {"RUNBOOK_ACTION", "METRIC"}:
        return " ".join(name.split())
    return re.sub(r"\s+", "-", name.casefold())


class CanonicalEntityResolver:
    def __init__(self) -> None:
        self.entities: dict[str, OpsEntity] = {}

    @staticmethod
    def canonical_id(name: str, entity_type: str) -> str:
        key = slug(name, entity_type)
        if not key:
            raise ValueError("Empty entity name")
        return f"{PREFIX[entity_type]}:{key}"

    def resolve(
        self, name: str, entity_type: str, chunk_id: str = "", doc_id: str = ""
    ) -> OpsEntity:
        key = self.canonical_id(name, entity_type)
        entity = self.entities.setdefault(key, OpsEntity(key, name, entity_type))
        entity.aliases.add(name)
        if chunk_id:
            entity.source_chunk_ids.add(chunk_id)
        if doc_id:
            entity.doc_ids.add(doc_id)
        return entity

    @staticmethod
    def confidence(name: str, entity: OpsEntity) -> float:
        if (
            CanonicalEntityResolver.canonical_id(name, entity.entity_type)
            != entity.entity_id
        ):
            return 0.0

        def tokens(value: str) -> set[str]:
            return set(re.findall(r"[a-z0-9]+|[\u3400-\u9fff]+", value.casefold()))

        left = tokens(name)
        best = 0.0
        for alias in entity.aliases:
            right = tokens(alias)
            jaccard = len(left & right) / max(1, len(left | right))
            edit = SequenceMatcher(None, name.casefold(), alias.casefold()).ratio()
            best = max(best, 0.8 + 0.1 * jaccard + 0.1 * edit)
        return best
