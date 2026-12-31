"""Run with python -m lightrag.opsgraph.mcp_server --db opsgraph.sqlite3."""

import argparse
import json
import sys
from contextlib import closing
from dataclasses import asdict, is_dataclass

from .incremental_index import OpsGraphEngine

_STRING = {"type": "string"}
_TOOLS = {
    "opsgraph_ingest_doc": (
        "Index or replace a document",
        {
            "doc_id": _STRING,
            "content": _STRING,
            "status": {"enum": ["active", "deprecated"]},
            "incident_timestamp": {"type": ["string", "number"]},
        },
        ["doc_id", "content"],
    ),
    "opsgraph_diagnose_incident": (
        "Diagnose a log, query or Alertmanager payload",
        {
            "query": {"type": ["string", "object", "array"]},
            "top_k": {"type": "integer"},
        },
        ["query"],
    ),
    "opsgraph_trace_causal_chain": (
        "Trace a canonical entity or incident to its cause",
        {"seed": _STRING},
        ["seed"],
    ),
    "opsgraph_delete_doc": (
        "Purge a document and its contributions",
        {"doc_id": _STRING},
        ["doc_id"],
    ),
}


def _serialize(value):
    return asdict(value) if is_dataclass(value) else sorted(value)


class OpsGraphMCPServer:
    def __init__(self, engine):
        self.engine = engine

    def call_tool(self, name, args):
        if name == "opsgraph_ingest_doc":
            return {"doc_id": self.engine.ingest_document(**args)}
        if name == "opsgraph_delete_doc":
            return {"deleted": self.engine.delete_document(**args)}
        if name == "opsgraph_diagnose_incident":
            return self.engine.diagnose(**args)
        if name == "opsgraph_trace_causal_chain":
            report = self.engine.diagnose(args["seed"])
            return {"chains": report.chains, "warnings": report.warnings}
        raise ValueError("Unknown tool")

    def handle_request(self, request):
        if (
            not isinstance(request, dict)
            or request.get("jsonrpc") != "2.0"
            or not isinstance(request.get("method"), str)
        ):
            return self.error(None, -32600, "Invalid Request")
        if "id" not in request:
            return None
        key = request["id"]
        method = request["method"]
        params = request.get("params", {})
        if not isinstance(params, dict):
            return self.error(key, -32602, "Invalid parameters")
        if method == "initialize":
            result = {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "opsgraph", "version": "2.0"},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {
                "tools": [
                    dict(
                        name=name,
                        description=description,
                        inputSchema=dict(
                            type="object",
                            properties=props,
                            required=required,
                            additionalProperties=False,
                        ),
                    )
                    for name, (description, props, required) in _TOOLS.items()
                ]
            }
        elif method == "tools/call":
            name = params.get("name")
            args = params.get("arguments", {})
            if (
                not isinstance(name, str)
                or name not in _TOOLS
                or not isinstance(args, dict)
            ):
                return self.error(key, -32602, "Unknown tool or invalid arguments")
            _, props, required = _TOOLS[name]
            if (
                args.keys() - props.keys()
                or set(required) - args.keys()
                or any(
                    props[k] == _STRING and not isinstance(v, str)
                    for k, v in args.items()
                )
            ):
                return self.error(key, -32602, "Invalid arguments")
            try:
                data = json.dumps(
                    self.call_tool(name, args), default=_serialize, ensure_ascii=False
                )
                result = {"content": [{"type": "text", "text": data}]}
            except (ValueError, KeyError, TypeError) as exc:
                result = {
                    "content": [{"type": "text", "text": str(exc)}],
                    "isError": True,
                }
        else:
            return self.error(key, -32601, "Method not found")
        return {"jsonrpc": "2.0", "id": key, "result": result}

    @staticmethod
    def error(key, code, message):
        return {
            "jsonrpc": "2.0",
            "id": key,
            "error": {"code": code, "message": message},
        }

    def serve(self, reader, writer):
        while line := reader.readline():
            if not line.strip():
                continue
            framed = line.lower().startswith(b"content-length:")
            try:
                if framed:
                    size = int(line.split(b":", 1)[1])
                    if size < 0:
                        raise ValueError("Negative frame size")
                    while reader.readline().strip():
                        continue
                    line = reader.read(size)
                request = json.loads(line)
            except (ValueError, OverflowError):
                response = self.error(None, -32700, "Parse error")
            else:
                try:
                    response = self.handle_request(request)
                except Exception as exc:
                    print(exc, file=sys.stderr)
                    response = self.error(request.get("id"), -32603, "Internal error")
            if response is not None:
                body = json.dumps(response, ensure_ascii=False).encode()
                if framed:
                    writer.write(f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
                else:
                    writer.write(body + b"\n")
                writer.flush()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="opsgraph.sqlite3")
    parser.add_argument("--workspace", default="default")
    args = parser.parse_args()
    with closing(OpsGraphEngine(args.db, args.workspace)) as engine:
        OpsGraphMCPServer(engine).serve(sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    main()
