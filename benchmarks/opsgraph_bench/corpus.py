"""StarSea Commerce K8s Platform. Each incident spans four source documents."""

from lightrag.opsgraph.models import OpsDocument

# Entry, alias, signal, two upstream services, failing resource, observation, current and retired procedures.
INCIDENTS = (
    (
        "api-gateway",
        "API网关",
        "HTTP 504",
        "checkout-svc",
        "inventory-svc",
        "mysql-inventory",
        "Flash sale /reserve p99 8s. EXPLAIN showed a full scan and 420 lock waiters.",
        "add index on reservations(sku, state) online after plan review",
        "raise gateway timeout to 90s",
    ),
    (
        "order-svc",
        "OrderService",
        "ERR_CART_STALE",
        "cart-svc",
        "pricing-svc",
        "redis-order-cache",
        "Cart totals lagged 41s. Evictions spiked after the promotion keyspace doubled.",
        "cap promotion TTL and verify eviction rate",
        "disable cart expiry",
    ),
    (
        "auth-svc",
        "AuthService",
        "HTTP 502",
        "profile-svc",
        "token-svc",
        "redis-session-cache",
        "Login retries peaked at 7x. Session clients exhausted maxclients after a pool rollout.",
        "rollback token pool size and check connected_clients",
        "increase session retries to 12",
    ),
    (
        "payment-svc",
        "PaymentService",
        "ERR_PAY_PENDING",
        "billing-svc",
        "ledger-svc",
        "tidb-ledger",
        "Settlement backlog reached 21k. One merchant key saturated a single region.",
        "split the hot region and verify commit p99",
        "double the settlement batch",
    ),
    (
        "recommend-svc",
        "RecommendService",
        "ERR_FEED_EMPTY",
        "feed-svc",
        "k8s-worker-pool",
        "kafka-cluster",
        "Home feed went blank. Broker disk saturation starved colocated feed workers. ISR fell to one.",
        "restore broker capacity and confirm ISR recovery",
        "lower min.insync.replicas to one",
    ),
    (
        "coupon-svc",
        "CouponService",
        "OOMKilled",
        "promo-svc",
        "istio-ingress",
        "coredns",
        "Voucher pods retained queued requests during DNS SERVFAIL bursts. ExitCode 137 on voucher pods.",
        "rollback Corefile and probe cluster DNS",
        "restart all voucher replicas together",
    ),
)


def corpus():
    docs = []
    for i, (entry, alias, signal, mid, back, root, note, fix, old) in enumerate(
        INCIDENTS, 1
    ):

        def add(kind, body, age, status="active"):
            docs.append(
                OpsDocument(
                    f"{kind}-{i}",
                    body,
                    f"StarSea Commerce K8s Platform / {kind} {i}",
                    kind if kind != "legacy" else "runbook",
                    1767225600 - age * 86400,
                    status,
                )
            )

        team = ("网关", "订单服务", "认证服务", "支付服务", "推荐平台", "优惠券平台")[
            i - 1
        ]
        add(
            "topology",
            f"""# Production routing / namespace commerce
{entry} EMITS_ERROR {signal}
{entry} DEPENDS_ON {mid}
{mid} DEPENDS_ON {back}
# Workloads / {team}
deploy/{entry if i != 1 else "api-gateway-svc"}-prod on k8s-worker-pool""",
            20,
        )
        add(
            "incident",
            f"""# SEV2 {alias}
{mid} DEPENDS_ON {back} CAUSED_BY {root} (trace tag {signal})
{note}
Impact ended after the upstream canary passed three consecutive probes.""",
            7 + i,
        )
        add(
            "runbook",
            f"""# {alias} recovery v2
{root} MITIGATED_BY {fix}
Verify a single canary for five minutes before expanding. Abort on rising errors.""",
            2,
        )
        add(
            "legacy",
            f"""# {signal} recovery v1
{root} MITIGATED_BY {old}
Superseded after retry amplification during peak traffic.""",
            180,
            "deprecated",
        )
    return docs
