import asyncio
import json
import sys
from io import BytesIO
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, Mock, patch

from lightrag.opsgraph import LightRAGCustomKGBridge, OpsGraphEngine
from lightrag.opsgraph.mcp_server import OpsGraphMCPServer
from lightrag.api.routers.opsgraph_routes import create_opsgraph_routes

try:
    import pytest
except ModuleNotFoundError:
    pass
else:
    pytestmark = pytest.mark.offline


class InterfaceTests(TestCase):
    def setUp(self):
        self.engine = OpsGraphEngine()
        self.addCleanup(self.engine.close)

    def test_bridge(self):
        self.engine.ingest_document("a", "order-svc emits HTTP 504")
        self.engine.ingest_document("b", "OrderService emits HTTP 504")
        bridge = LightRAGCustomKGBridge(self.engine)
        kg = bridge.export_to_custom_kg("default")
        self.assertEqual(set(kg), {"chunks", "entities", "relationships"})
        self.assertEqual({c["source_id"] for c in kg["chunks"]}, {"a:1", "b:1"})
        self.assertEqual(
            {n["entity_name"] for n in kg["entities"]}, {"svc:order", "err:http_504"}
        )
        (edge,) = kg["relationships"]
        self.assertEqual(
            (edge["src_id"], edge["tgt_id"], edge["keywords"]),
            ("svc:order", "err:http_504", "EMITS_ERROR"),
        )
        self.assertEqual(edge["source_id"], "a:1<SEP>b:1")
        self.assertGreaterEqual(edge["weight"], 2)
        rag = SimpleNamespace(ainsert_custom_kg=AsyncMock())
        asyncio.run(bridge.push_to_lightrag(rag, "default"))
        rag.ainsert_custom_kg.assert_awaited_once_with(kg)
        with self.assertRaises(ValueError):
            bridge.export_to_custom_kg("other")

    def test_stdio(self):
        def request(i, method, **params):
            return json.dumps(
                dict(jsonrpc="2.0", id=i, method=method, params=params),
                ensure_ascii=False,
            ).encode()

        reader = BytesIO()
        reader.write(request(0, "initialize") + b"\n")
        reader.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        reader.write(request(1, "tools/list") + b"\n")
        frame = request(
            2,
            "tools/call",
            name="opsgraph_ingest_doc",
            arguments=dict(doc_id="run", content="HTTP 504 mitigated by restart 工作"),
        )
        reader.write(f"Content-Length: {len(frame)}\r\n\r\n".encode() + frame)
        reader.write(
            request(
                3,
                "tools/call",
                name="opsgraph_diagnose_incident",
                arguments={"query": "504"},
            )
            + b"\n"
        )
        reader.write(
            request(
                4,
                "tools/call",
                name="opsgraph_trace_causal_chain",
                arguments={"seed": "err:http_504"},
            )
            + b"\n"
        )
        reader.write(
            request(
                5, "tools/call", name="opsgraph_delete_doc", arguments={"doc_id": "run"}
            )
            + b"\n"
        )
        reader.seek(0)
        output = BytesIO()
        OpsGraphMCPServer(self.engine).serve(reader, output)
        output.seek(0)
        self.assertIn("tools", json.loads(output.readline())["result"]["capabilities"])
        self.assertEqual(len(json.loads(output.readline())["result"]["tools"]), 4)
        length = int(output.readline().split(b":")[1])
        self.assertEqual(output.readline(), b"\r\n")
        self.assertEqual(json.loads(output.read(length))["id"], 2)

        def result():
            return json.loads(
                json.loads(output.readline())["result"]["content"][0]["text"]
            )

        self.assertEqual(result()["recommendations"], ["restart 工作"])
        self.assertEqual(
            result()["chains"][0]["nodes"], ["err:http_504", "action:restart 工作"]
        )
        self.assertTrue(result()["deleted"])
        self.assertEqual(self.engine.stats()["documents"], 0)

    def test_routes(self):
        with TemporaryDirectory() as directory:
            auth = Mock(return_value=lambda: True)
            utils = SimpleNamespace(get_combined_auth_dependency=auth)
            with patch.dict(sys.modules, {"lightrag.api.utils_api": utils}):
                try:
                    import fastapi
                except ModuleNotFoundError:
                    with self.assertRaises(ModuleNotFoundError):
                        create_opsgraph_routes(working_dir=directory)
                    return
                rag = SimpleNamespace(workspace="test", ainsert_custom_kg=AsyncMock())
                router = create_opsgraph_routes(
                    rag, api_key="secret", working_dir=directory
                )
                auth.assert_called_once_with("secret")
                self.assertTrue(all(r.dependencies for r in router.routes))
                self.assertEqual(
                    {r.path for r in router.routes},
                    {
                        "/opsgraph/" + k
                        for k in (
                            "health",
                            "stats",
                            "documents",
                            "documents/{doc_id}",
                            "diagnose",
                            "subgraph",
                            "sync-custom-kg",
                        )
                    },
                )
                from fastapi.testclient import TestClient

                app = fastapi.FastAPI()
                app.include_router(router)
                with TestClient(app) as client:
                    self.assertEqual(
                        client.post(
                            "/opsgraph/documents",
                            json={
                                "doc_id": "a",
                                "content": "HTTP 504 caused by slow RPC",
                            },
                        ).status_code,
                        200,
                    )
                    self.assertEqual(
                        client.post("/opsgraph/diagnose", json={"query": "504"}).json()[
                            "root_causes"
                        ],
                        ["err:slow-rpc"],
                    )
                    self.assertEqual(
                        client.get("/opsgraph/health").json()["workspace"], "test"
                    )
                    graph = client.get(
                        "/opsgraph/subgraph", params={"seed": "err:http_504"}
                    ).json()
                    self.assertEqual(graph["edges"][0]["target"], "err:slow-rpc")
                    self.assertEqual(
                        client.post("/opsgraph/sync-custom-kg").status_code, 200
                    )
                    rag.ainsert_custom_kg.assert_awaited_once()
                    self.assertEqual(
                        client.delete("/opsgraph/documents/a").status_code, 200
                    )
                    self.assertEqual(
                        client.get("/opsgraph/stats").json()["entities"], 0
                    )
