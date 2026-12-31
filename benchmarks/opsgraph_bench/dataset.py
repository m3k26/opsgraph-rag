"""Independent annotations in symptom-to-cause order. Chunk numbers are 1-based."""

from dataclasses import dataclass
import json

PATHS = (
    (
        "err:http_504",
        "svc:api-gateway",
        "svc:checkout",
        "svc:inventory",
        "db:mysql-inventory",
    ),
    (
        "err:err_cart_stale",
        "svc:order",
        "svc:cart",
        "svc:pricing",
        "mw:redis-order-cache",
    ),
    ("err:http_502", "svc:auth", "svc:profile", "svc:token", "mw:redis-session-cache"),
    (
        "err:err_pay_pending",
        "svc:payment",
        "svc:billing",
        "svc:ledger",
        "db:tidb-ledger",
    ),
    (
        "err:err_feed_empty",
        "svc:recommend",
        "svc:feed",
        "infra:k8s-worker-pool",
        "mw:kafka-cluster",
    ),
    (
        "err:oom_killed",
        "svc:coupon",
        "svc:promo",
        "infra:istio-ingress",
        "infra:coredns",
    ),
)
# Independent identity classes used to audit the stored aliases.
ALIASES = (
    ("api-gateway", "网关", "API网关", "deploy/api-gateway-svc-prod"),
    ("order-svc", "OrderService", "deploy/order-svc-prod", "订单服务"),
    ("auth-svc", "AuthService", "deploy/auth-svc-prod", "认证服务"),
    ("payment-svc", "PaymentService", "deploy/payment-svc-prod", "支付服务"),
    ("recommend-svc", "RecommendService", "deploy/recommend-svc-prod"),
    ("coupon-svc", "CouponService", "deploy/coupon-svc-prod"),
    ("OOMKilled", "ExitCode 137", "内存溢出强杀"),
)


@dataclass(frozen=True)
class Case:
    category: str
    query: str
    incident: int
    path: tuple[str, ...]

    @property
    def evidence(self):
        i = self.incident
        return (
            f"topology-{i}:2",
            f"topology-{i}:3",
            f"incident-{i}:2",
            f"runbook-{i}:2",
        )[-len(self.path) :]


def cases():
    result = []
    for i, (path, queries) in enumerate(
        zip(
            PATHS,
            (
                (
                    "网关",
                    "deploy/checkout-svc-prod",
                    "api-gateway 请求超时",
                    "HTTP 504 at edge",
                    "java.net.SocketTimeoutException: HTTP 504\n at Gateway.route(Gateway.java:92)",
                ),
                (
                    "订单服务 缓存失效",
                    "deploy/cart-svc-prod",
                    "OrderService totals frozen",
                    "ERR_CART_STALE after refresh",
                    "panic: ERR_CART_STALE\ngoroutine 17 [running]:\nmain.cart()\n /srv/main.go:81",
                ),
                (
                    "认证服务 缓存失效",
                    "deploy/profile-svc-prod",
                    "auth-svc login failed",
                    "HTTP 502 signing in",
                    "Warning Unhealthy pod/auth-svc-9 Readiness probe failed: HTTP 502",
                ),
                (
                    "支付服务",
                    "deploy/billing-svc-prod",
                    "PaymentService confirmation stalled",
                    "ERR_PAY_PENDING on submit",
                    "java.lang.IllegalStateException: ERR_PAY_PENDING\n at Charge.submit(Charge.java:44)",
                ),
                (
                    "deploy/recommend-svc-prod",
                    "FeedService",
                    "RecommendService blank tiles",
                    "ERR_FEED_EMPTY on mobile",
                    "Warning BackOff pod/recommend-svc-7 CrashLoopBackOff ERR_FEED_EMPTY",
                ),
                (
                    "ExitCode 137",
                    "PromoService",
                    "coupon-svc pods restarting",
                    "OOMKilled during voucher sale",
                    "Warning Killing pod/coupon-svc-2 Last State: OOMKilled Exit Code: 137",
                ),
            ),
            strict=True,
        ),
        1,
    ):
        first, second, service, error, log = queries
        alert = json.dumps(
            {
                "status": "firing",
                "alerts": [
                    {
                        "labels": {
                            "service": service.split()[0],
                            "alertname": "HighFailureRate",
                        },
                        "annotations": {"summary": error},
                    }
                ],
            }
        )
        for group, q, start in (
            ("A", first, 0 if i == 6 else 1),
            ("A", second, 2),
            ("B", service, 1),
            ("B", error, 0),
            ("C", log, 0),
            ("C", alert, 0),
        ):
            result.append(Case(group, q, i, path[start:]))
    return sorted(result, key=lambda c: c.category)
