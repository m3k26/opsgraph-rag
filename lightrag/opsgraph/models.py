"""Value objects shared by extraction, storage and diagnosis."""

from dataclasses import dataclass, field
from math import isfinite

PREFIX = dict(
    SERVICE="svc",
    MIDDLEWARE="mw",
    DATABASE="db",
    INFRA="infra",
    ERROR_SIGNAL="err",
    METRIC="metric",
    RUNBOOK_ACTION="action",
)
RELATIONS = {"CAUSED_BY", "TRIGGERS", "EMITS_ERROR", "DEPENDS_ON", "MITIGATED_BY"}


@dataclass
class OpsDocument:
    doc_id: str
    content: str
    title: str = ""
    doc_type: str = "markdown"
    incident_timestamp: str | float | None = None
    status: str = "active"


@dataclass
class OpsChunk:
    chunk_id: str
    doc_id: str
    text: str
    heading: str = ""
    mentions: list[str] = field(default_factory=list)
    raw_edges: list[tuple[str, str, str]] = field(default_factory=list)


@dataclass
class OpsEntity:
    entity_id: str
    name: str
    entity_type: str
    aliases: set[str] = field(default_factory=set)
    source_chunk_ids: set[str] = field(default_factory=set)
    doc_ids: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        if self.entity_type not in PREFIX:
            raise ValueError(self.entity_type)
        self.aliases = set(self.aliases) | {self.name}
        self.source_chunk_ids = set(self.source_chunk_ids)
        self.doc_ids = set(self.doc_ids)

    def merge(self, other: "OpsEntity") -> None:
        if (self.entity_id, self.entity_type) != (other.entity_id, other.entity_type):
            raise ValueError("Conflicting entity identities")
        self.aliases.update(other.aliases)
        self.source_chunk_ids.update(other.source_chunk_ids)
        self.doc_ids.update(other.doc_ids)


@dataclass(frozen=True)
class CausalEdge:
    source: str
    relation: str
    target: str
    source_chunk_ids: frozenset[str] = frozenset()
    weight: float = 1.0

    def __post_init__(self) -> None:
        if (
            self.relation not in RELATIONS
            or not isfinite(self.weight)
            or self.weight < 0
        ):
            raise ValueError("Invalid relation or weight")
        ids = frozenset(i.strip() for i in self.source_chunk_ids) - {
            "",
            "UNKNOWN",
            "manual_creation",
        }
        object.__setattr__(self, "source_chunk_ids", ids)
        object.__setattr__(self, "weight", max(self.weight, len(ids)))

    @property
    def key(self) -> tuple[str, str, str]:
        return self.source, self.relation, self.target

    def merge(self, other: "CausalEdge") -> "CausalEdge":
        if self.key != other.key:
            raise ValueError("Conflicting edge identities")
        return CausalEdge(
            *self.key,
            self.source_chunk_ids | other.source_chunk_ids,
            max(self.weight, other.weight),
        )


@dataclass
class CausalChain:
    nodes: list[str]
    edges: list[CausalEdge]
    confidence: float

    @property
    def mitigation(self) -> str | None:
        if self.edges and self.edges[-1].relation == "MITIGATED_BY":
            return self.nodes[-1]
        return None

    @property
    def root_cause(self) -> str:
        return self.nodes[-2 if self.mitigation else -1]

    @property
    def chunk_ids(self) -> set[str]:
        return set().union(*(edge.source_chunk_ids for edge in self.edges))


@dataclass
class DiagnosisHit:
    chunk: OpsChunk
    score: float
    ranks: dict[str, int]


@dataclass
class DiagnosisReport:
    query: str
    mode: str
    hits: list[DiagnosisHit]
    chains: list[CausalChain]
    pagerank: dict[str, float]
    seeds: dict[str, float]
    warnings: list[str] = field(default_factory=list)
    root_causes: list[str] = field(default_factory=list)
    recommendations: list[str] = field(default_factory=list)
