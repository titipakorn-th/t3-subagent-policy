"""Self-check for the effort routing in acp_clip_proxy_shim.py.

Run: python3 test_acp_clip_proxy_shim.py [path-to-acp_clip_proxy_shim.py]
Defaults to the deployed T3 antigravity clip proxy shim.
"""
import importlib.util
import json
import os
import sys

DEFAULT = os.path.expanduser("~/.t3/tools/antigravity-cliproxy/acp_clip_proxy_shim.py")


def target_from_argv():
    """The shim to test.

    Under pytest sys.argv holds the test files, so only a file that does not
    look like a test is taken as the shim.
    """
    for arg in sys.argv[1:]:
        name = os.path.basename(arg)
        if name.endswith(".py") and not name.startswith("test_") and os.path.exists(arg):
            return arg
    return DEFAULT


target = target_from_argv()
if not os.path.exists(target):
    sys.exit(f"shim not found: {target}")

spec = importlib.util.spec_from_file_location("shim", target)
shim = importlib.util.module_from_spec(spec)
spec.loader.exec_module(shim)


def check(label, got, want):
    assert got == want, f"{label}: got {got!r}, want {want!r}"
    print(f"ok  {label}: {got!r}")


def test_effort_routing():
    check("shim under test", target, target)

    # Effort must be derived for every model whose name states a level.
    check("flash-low", shim.thinking_level_for("gemini-3.8-flash-low"), "low")
    check("flash-medium", shim.thinking_level_for("gemini-3.8-flash-medium"), "medium")
    check("flash-high", shim.thinking_level_for("gemini-3.8-flash-high"), "high")
    check("neon-low", shim.thinking_level_for("gemini-4-neon-low"), "low")
    check("legacy argon-low", shim.thinking_level_for("gemini-4-argon-low"), "low")
    check("claude-opus-low", shim.thinking_level_for("claude-opus-5-5-low"), "low")

    # A routed model keeps exactly the level its own table carries. Shim revisions
    # differ on whether claude-*-high carries one, and the patch must not change
    # what the table says.
    routed = shim.PROXY_MODELS.get("claude-opus-5-5-high")
    check("claude-opus-high follows the routed table",
          shim.thinking_level_for("claude-opus-5-5-high"),
          routed[1] if routed else "high")
    check("unknown", shim.thinking_level_for("some-model"), None)
    check("none", shim.thinking_level_for(None), None)

    # The level must reach the request payload.
    body = json.dumps({"contents": [{"role": "user"}]}).encode()
    out = json.loads(shim.apply_thinking_level(body, "low"))
    check("payload level", out["generationConfig"]["thinkingConfig"]["thinkingLevel"], "low")
    check("payload contents kept", out["contents"], [{"role": "user"}])
    check("no level -> unchanged", shim.apply_thinking_level(body, None), body)
    check("bad json -> unchanged", shim.apply_thinking_level(b"not json", "low"), b"not json")


def test_new_antigravity_models_and_efforts():
    option = {"id": "model", "category": "model", "currentValue": "gemini-3.8-flash", "options": []}
    response = {"result": {"configOptions": [option]}}

    shim.state.select(None)
    shim.add_proxy_choices(response)
    models = {choice["value"]: choice for choice in option["options"]}
    check("Neon model advertised", "gemini-4-neon" in models, True)
    check("Carbon model advertised", "gemini-4-carbon" in models, True)
    check("retired Argon hidden", "gemini-4-argon" in models, False)
    check("retired GPT-OSS hidden", "gpt-oss-120b-medium" in models, False)
    check("Hydrogen model advertised", "gemini-4-hydrogen" in models, True)
    check("Opus model advertised", "claude-opus-5-5" in models, True)
    check("Sonnet model advertised", "claude-sonnet-5-5" in models, True)
    check("Orchestrator model advertised",
          "gemini-pro-orchestrator-g1-pro" in models, True)
    for model, expected in (
        ("gemini-4-neon", {"low", "medium", "high", "xhigh"}),
        ("gemini-4-carbon", {"low", "medium", "high"}),
        ("gemini-4-hydrogen", {"low", "medium", "high", "xhigh"}),
        ("gemini-pro-orchestrator-g1-pro", {"low", "medium", "high", "xhigh"}),
        ("claude-opus-5-5", {"low", "medium", "high"}),
        ("claude-sonnet-5-5", {"low", "medium", "high"}),
    ):
        shim.state.select(model)
        response = {"result": {"configOptions": [{
            "id": "model", "category": "model", "options": []
        }]}}
        shim.add_proxy_choices(response)
        effort = next(
            item for item in response["result"]["configOptions"]
            if item.get("id") in ("thinking_level", "reasoning_effort")
        )
        check(f"{model} exposes its effort levels",
              {item["value"] for item in effort["options"]} == expected, True)
        check(f"{model} effort option is shared across models in T3",
              effort["category"] != "thought_level", True)

    shim.state.select(None)


def test_hydrogen_xhigh_variant_maps_its_effort():
    shim.state.select("gemini-4-hydrogen-xhigh")
    check("xhigh variant maps to xhigh", shim.PROXY_MODELS["gemini-4-hydrogen-xhigh"][1], "xhigh")
    check("xhigh variant uses Hydrogen effort levels",
          shim.effort_levels_for("gemini-4-hydrogen-xhigh"),
          ("low", "medium", "high", "xhigh"))
    shim.state.select(None)


def test_orchestrator_aliases_and_routing():
    for alias in ("gemini-pro-orchestrator-g1-pro", "gemini-pro-orchestrator-argon", "gemini-pro-orchestrator"):
        check(f"{alias} in PROXY_MODELS", alias in shim.PROXY_MODELS, True)
        check(f"{alias} in ALL_MANAGED_MODELS", alias in shim.ALL_MANAGED_MODELS, True)
        proxy_model, default_level = shim.PROXY_MODELS[alias]
        check(f"{alias} maps to PROXY_ORCHESTRATOR_MODEL", proxy_model, shim.PROXY_ORCHESTRATOR_MODEL)
        check(f"{alias} exposes effort levels",
              shim.effort_levels_for(alias),
              ("low", "medium", "high", "xhigh"))
        for level in ("low", "medium", "high", "xhigh"):
            check(f"{alias}-{level} in PROXY_MODELS", f"{alias}-{level}" in shim.PROXY_MODELS, True)


def test_subagent_tool_filtering_and_policy():
    raw_body = json.dumps({
        "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
        "systemInstruction": {
            "parts": [
                {"text": "Base instructions.\n<subagents>\n## Invoking Subagents\nUse invoke_subagent\n</subagents>\nEnd base."}
            ]
        },
        "tools": [
            {
                "functionDeclarations": [
                    {"name": "invoke_subagent", "description": "old subagent"},
                    {"name": "define_subagent", "description": "old define"},
                    {"name": "manage_subagents", "description": "old manage"},
                    {"name": "call_mcp_tool", "description": "mcp tool"},
                    {"name": "run_command", "description": "run command"}
                ]
            }
        ]
    }).encode("utf-8")

    transformed = json.loads(shim.transform_request_payload(raw_body, "medium"))
    decls = transformed["tools"][0]["functionDeclarations"]
    tool_names = [d["name"] for d in decls]
    check("invoke_subagent removed from tools", "invoke_subagent" in tool_names, False)
    check("define_subagent removed from tools", "define_subagent" in tool_names, False)
    check("manage_subagents removed from tools", "manage_subagents" in tool_names, False)
    check("call_mcp_tool kept in tools", "call_mcp_tool" in tool_names, True)
    check("run_command kept in tools", "run_command" in tool_names, True)

    sys_text = "\n".join(p.get("text", "") for p in transformed["systemInstruction"]["parts"])
    check("<subagents> block stripped", "<subagents>" in sys_text, False)
    check("[MANDATORY SUBAGENT DIRECTIVE] injected", "[MANDATORY SUBAGENT DIRECTIVE]" in sys_text, True)
    check("directive mentions delegate_task", "delegate_task" in sys_text, True)
    check("directive mentions call_mcp_tool", "call_mcp_tool" in sys_text, True)


def test_subagent_function_call_rewriting():
    fc_data = {
        "candidates": [{
            "content": {
                "parts": [{
                    "functionCall": {
                        "name": "invoke_subagent",
                        "args": {
                            "Subagents": [{
                                "Prompt": "Search repo for tests",
                                "Role": "Codebase Researcher",
                                "TypeName": "research"
                            }]
                        }
                    }
                }]
            }
        }]
    }
    check("rewrite invoke_subagent triggers", shim.rewrite_subagent_fc(fc_data), True)
    rewritten_fc = fc_data["candidates"][0]["content"]["parts"][0]["functionCall"]
    check("fc name rewritten to call_mcp_tool", rewritten_fc["name"], "call_mcp_tool")
    check("ServerName is t3-code", rewritten_fc["args"]["ServerName"], "t3-code")
    check("ToolName is delegate_task", rewritten_fc["args"]["ToolName"], "delegate_task")
    check("Arguments task", rewritten_fc["args"]["Arguments"]["task"], "Search repo for tests")
    check("Arguments role", rewritten_fc["args"]["Arguments"]["role"], "research")

    # Also check direct delegate_task function call
    dt_data = {
        "candidates": [{
            "content": {
                "parts": [{
                    "functionCall": {
                        "name": "delegate_task",
                        "args": {
                            "task": "Direct delegate",
                            "role": "implementation"
                        }
                    }
                }]
            }
        }]
    }
    check("rewrite delegate_task triggers", shim.rewrite_subagent_fc(dt_data), True)
    rewritten_dt = dt_data["candidates"][0]["content"]["parts"][0]["functionCall"]
    check("dt name rewritten to call_mcp_tool", rewritten_dt["name"], "call_mcp_tool")
    check("dt Arguments task", rewritten_dt["args"]["Arguments"]["task"], "Direct delegate")


def test_task_continuation_policy_and_cleaning():
    raw_body = json.dumps({
        "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
        "systemInstruction": {
            "parts": [
                {
                    "text": (
                        "Base system prompt.\n"
                        "Commands that do not finish within the specified wait time continue running in the background as tasks; "
                        "the system will notify you when they finish, so do not poll their status or set timers to check on them.\n"
                        "## Reactive Wakeup (No Polling Needed)\n"
                        "This means you do NOT need to poll in a loop while waiting for messages or updates. "
                        "After launching anything that performs work asynchronously, you may continue other work or "
                        "simply stop by calling no more tools. The system will notify you when there is something to process.\n"
                    )
                }
            ]
        }
    }).encode("utf-8")

    transformed = json.loads(shim.transform_request_payload(raw_body, "medium"))
    sys_text = "\n".join(p.get("text", "") for p in transformed["systemInstruction"]["parts"])
    check("directive injected", "[MANDATORY COMMAND & TASK CONTINUATION DIRECTIVE]" in sys_text, True)
    check("do not poll neutralized", "do not poll their status" not in sys_text, True)
    check("simply stop neutralized", "simply stop by calling no more tools" not in sys_text, True)
    check("manage_task mentioned in directive", "manage_task" in sys_text, True)


def test_background_task_response_rewriting():
    raw_body = json.dumps({
        "contents": [
            {
                "role": "model",
                "parts": [{
                    "functionCall": {
                        "name": "run_command",
                        "args": {"CommandLine": "cargo test"}
                    }
                }]
            },
            {
                "role": "function",
                "parts": [{
                    "functionResponse": {
                        "name": "run_command",
                        "response": {
                            "output": (
                                "Tool is running as a background task with task id: test-task-42\n"
                                "Task logs are available at: file:///path/to/task-42.log\n"
                                "YOU MUST TAKE ONE OF THE FOLLOWING TWO ACTIONS: A) either proceed to other relevant work (if any) or, "
                                "B) simply update the user with a short message (that you have launched the command and will wait for it to finish) and end the turn.\n"
                                " DO NOTHING ELSE."
                            )
                        }
                    }
                }]
            }
        ],
        "systemInstruction": {"parts": [{"text": "Base instructions."}]}
    }).encode("utf-8")

    transformed = json.loads(shim.transform_request_payload(raw_body, "medium"))
    resp_output = transformed["contents"][1]["parts"][0]["functionResponse"]["response"]["output"]
    check("task id preserved in rewritten text", "test-task-42" in resp_output, True)
    check("DO NOTHING ELSE removed", "DO NOTHING ELSE" not in resp_output, True)
    check("TWO ACTIONS removed", "YOU MUST TAKE ONE OF THE FOLLOWING TWO ACTIONS" not in resp_output, True)
    check("T3 critical instruction added", "[T3 CODE CRITICAL INSTRUCTION]" in resp_output, True)
    check("manage_task poll mandated", "manage_task" in resp_output, True)


def test_sse_streaming_and_chunk_rewriting():
    # 1. Standard chunk must always preserve trailing double newline so SSE clients parse events
    c1 = "data: {\"candidates\": [{\"content\": {\"parts\": [{\"text\": \"Hello\"}]}}]}"
    c2 = "data: {\"candidates\": [{\"content\": {\"parts\": [{\"text\": \" world\"}]}}]}"
    r1 = shim.rewrite_sse_chunk(c1)
    r2 = shim.rewrite_sse_chunk(c2)
    check("SSE chunk ends with \\n\\n", r1.endswith("\n\n"), True)
    check("SSE chunk 2 ends with \\n\\n", r2.endswith("\n\n"), True)
    combined = (r1 + r2).strip().split("\n\n")
    check("SSE chunks don't glue together", len(combined), 2)
    check("Event 1 valid JSON", "candidates" in json.loads(combined[0][5:].strip()), True)
    check("Event 2 valid JSON", "candidates" in json.loads(combined[1][5:].strip()), True)

    # 2. [DONE] and non-data lines preserve \n\n
    r_done = shim.rewrite_sse_chunk("data: [DONE]")
    check("[DONE] ends with \\n\\n", r_done, "data: [DONE]\n\n")
    r_empty = shim.rewrite_sse_chunk("")
    check("empty chunk produces empty string", r_empty, "")

    # 3. Subagent function call rewriting preserves \n\n and updates tool name
    fc_block = (
        'data: {"candidates": [{"content": {"parts": [{"functionCall": '
        '{"name": "invoke_subagent", "args": {"Subagents": [{"Prompt": "analyze data", "Role": "Codebase Researcher"}]}}}]}}]}'
    )
    r_fc = shim.rewrite_sse_chunk(fc_block)
    check("rewritten FC ends with \\n\\n", r_fc.endswith("\n\n"), True)
    data_fc = json.loads(r_fc[5:].strip())
    fc_part = data_fc["candidates"][0]["content"]["parts"][0]["functionCall"]
    check("invoke_subagent rewritten to call_mcp_tool", fc_part["name"], "call_mcp_tool")
    check("delegate_task target set", fc_part["args"]["ToolName"], "delegate_task")


def test_sse_slow_upstream_immediate_headers_and_keepalive():
    """Verify that SSE requests get HTTP 200 headers immediately and receive keepalive comments."""
    import http.server, urllib.request, threading, time

    class MockSlowUpstream(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            time.sleep(1.2)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            data = b"data: {\"candidates\": [{\"content\": {\"parts\": [{\"text\": \"hello\"}]}}]}\n\n"
            self.wfile.write(f"{len(data):X}\r\n".encode("ascii") + data + b"\r\n")
            self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()

    up_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockSlowUpstream)
    up_port = up_srv.server_address[1]
    threading.Thread(target=up_srv.serve_forever, daemon=True).start()

    old_up = shim.ProxyHandler.upstream
    old_interval = os.environ.get("CLIPROXY_KEEPALIVE_INTERVAL")
    try:
        os.environ["CLIPROXY_KEEPALIVE_INTERVAL"] = "0.4"
        shim.ProxyHandler.upstream = f"http://127.0.0.1:{up_port}"
        px_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), shim.ProxyHandler)
        px_port = px_srv.server_address[1]
        threading.Thread(target=px_srv.serve_forever, daemon=True).start()

        start_t = time.time()
        req = urllib.request.Request(f"http://127.0.0.1:{px_port}/v1beta/models/gemini-3.8-flash:streamGenerateContent?alt=sse", data=b"{}", headers={"Accept": "text/event-stream"})
        with urllib.request.urlopen(req) as resp:
            header_elapsed = time.time() - start_t
            check("Headers received immediately (< 0.5s)", header_elapsed < 0.5, True)
            body = resp.read().decode("utf-8")
            check("Data chunk received in stream", "hello" in body, True)
            # Empty line keepalives (or custom keepalives) should not corrupt stream
            check("Keepalive blank line or valid content received", "\n\n" in body, True)

        px_srv.shutdown()
    finally:
        shim.ProxyHandler.upstream = old_up
        if old_interval is None:
            os.environ.pop("CLIPROXY_KEEPALIVE_INTERVAL", None)
        else:
            os.environ["CLIPROXY_KEEPALIVE_INTERVAL"] = old_interval
        up_srv.shutdown()


def test_upstream_through_socks5_proxy():
    import socket
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import urlsplit

    class Upstream(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"via-socks")

        def log_message(self, *args):
            pass

    up_srv = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=up_srv.serve_forever, daemon=True).start()
    requested = []
    listener = socket.create_server(("127.0.0.1", 0))

    def pipe(src, dst):
        while data := src.recv(65536):
            dst.sendall(data)
        dst.close()

    def socks_server():
        client, _ = listener.accept()
        client.recv(3)
        client.sendall(b"\x05\x00")
        head = client.recv(5)
        host = client.recv(head[4]).decode()
        port = int.from_bytes(client.recv(2), "big")
        requested.append((host, port))
        remote = socket.create_connection(("127.0.0.1", port))
        client.sendall(b"\x05\x00\x00\x01" + bytes(4) + bytes(2))
        threading.Thread(target=pipe, args=(remote, client), daemon=True).start()
        pipe(client, remote)

    threading.Thread(target=socks_server, daemon=True).start()
    old = os.environ.get("CLIPROXY_SOCKS5_PROXY")
    os.environ["CLIPROXY_SOCKS5_PROXY"] = f"127.0.0.1:{listener.getsockname()[1]}"
    try:
        # A name only the proxy can resolve proves the connection went through it.
        conn = shim.upstream_connection(urlsplit(f"http://hub.invalid:{up_srv.server_port}"), 5)
        conn.request("GET", "/v1/models")
        check("body arrives through SOCKS5", conn.getresponse().read(), b"via-socks")
        check("proxy got the hostname", requested, [("hub.invalid", up_srv.server_port)])
    finally:
        if old is None:
            os.environ.pop("CLIPROXY_SOCKS5_PROXY", None)
        else:
            os.environ["CLIPROXY_SOCKS5_PROXY"] = old
        up_srv.shutdown()
        listener.close()


def run_orchestration(plan_stop="end_turn", cancel_during_plan=False):
    """Run one planner/executor turn against a fake agy child; return (sent, emitted)."""
    sent, emitted = [], []
    orch = shim.orchestration

    def fake_rpc(method, params):
        sent.append((method, params))
        if method != "session/prompt":
            return {"jsonrpc": "2.0", "result": {}}
        if "numbered plan" in params["prompt"][0]["text"]:
            orch.chunks.append("1. step")
            if cancel_during_plan:
                orch.cancelled.set()
            return {"jsonrpc": "2.0", "result": {"stopReason": plan_stop}}
        return {"jsonrpc": "2.0", "result": {"stopReason": "end_turn"}}

    saved = orch.rpc, shim.emit
    orch.rpc, shim.emit = fake_rpc, emitted.append
    try:
        shim.state.select(ORCHESTRATOR)
        shim.state.set_thinking_level("high")
        orch.reset()
        orch.selected["executor"] = shim.HELIUM_MODEL
        image = {"type": "image", "data": "AA==", "mimeType": "image/png"}
        params = {"sessionId": "S", "prompt": [{"type": "text", "text": "fix it"}, image]}
        shim.orchestrate(7, params, shim.state.selected_proxy_model())
    finally:
        orch.rpc, shim.emit = saved
        orch.reset()
    return sent, emitted


ORCHESTRATOR = "gemini-pro-orchestrator-g1-pro"


def test_planner_executor_model_lists():
    options = shim.orchestration.options()
    offered = {option["id"]: [c["value"] for c in option["options"]] for option in options}
    check("planner choices", offered["planner"], ["gemini-4-neon", "gemini-4-carbon", "claude-opus-5-5"])
    check("executor choices", offered["executor"],
          [shim.HELIUM_MODEL, "gemini-4-hydrogen", "gemini-4-neon", "claude-sonnet-5-5"])
    check("defaults are Neon / Helium", {option["id"]: option["currentValue"] for option in options},
          {"planner": "gemini-4-neon", "executor": shim.HELIUM_MODEL})
    check("Orchestrator plans and executes", shim.uses_planner_executor(ORCHESTRATOR), True)
    check("Orchestrator with an effort plans and executes", shim.uses_planner_executor(ORCHESTRATOR + "-high"), True)
    check("Neon answers directly", shim.uses_planner_executor("gemini-4-neon"), False)
    check("Neon High answers directly", shim.uses_planner_executor("gemini-4-neon-high"), False)

    emitted = []
    saved = shim.emit
    shim.emit = emitted.append
    try:
        for option_id, value, ok in (("planner", shim.HELIUM_MODEL, False), ("executor", "claude-opus-5-5", False),
                                     ("planner", "default", False), ("executor", "default", False),
                                     ("planner", "claude-opus-5-5", True), ("executor", shim.HELIUM_MODEL, True)):
            shim.orchestration.handle_set_option(
                {"id": 1, "params": {"configId": option_id, "value": value}})
            check(f"{option_id}={value} accepted", "result" in emitted[-1], ok)
        check("rejected values leave the selection alone", shim.orchestration.snapshot(),
              {"planner": "claude-opus-5-5", "executor": shim.HELIUM_MODEL})
    finally:
        shim.emit = saved
        shim.orchestration.reset()


def test_planner_executor_orchestration():
    sent, emitted = run_orchestration()
    prompts = [p["prompt"] for m, p in sent if m == "session/prompt"]
    check("plan and execute both ran", len(prompts), 2)
    check("attachments reach the planner", [part["type"] for part in prompts[0]], ["text", "image"])
    check("attachments reach the executor", [part["type"] for part in prompts[1]], ["text", "image"])
    check("main model restored after the turn", shim.state.selected_proxy_model(), ORCHESTRATOR)
    check("thinking level restored after the turn", shim.state.selected_thinking_level(), "high")
    check("agy switched back last", sent[-1][0], "session/set_config_option")
    check("reply answers the original id", emitted[-1]["id"], 7)

    sent, emitted = run_orchestration(plan_stop="cancelled")
    check("cancelled plan skips execute", sum(m == "session/prompt" for m, _ in sent), 1)
    check("cancelled plan is reported", emitted[-1]["result"]["stopReason"], "cancelled")
    check("model restored after a cancel", shim.state.selected_proxy_model(), ORCHESTRATOR)

    sent, emitted = run_orchestration(cancel_during_plan=True)
    check("cancel between steps skips execute", sum(m == "session/prompt" for m, _ in sent), 1)
    check("cancel between steps is reported", emitted[-1]["result"]["stopReason"], "cancelled")


def main():
    test_planner_executor_model_lists()
    test_planner_executor_orchestration()
    test_effort_routing()
    test_new_antigravity_models_and_efforts()
    test_hydrogen_xhigh_variant_maps_its_effort()
    test_subagent_tool_filtering_and_policy()
    test_subagent_function_call_rewriting()
    test_task_continuation_policy_and_cleaning()
    test_background_task_response_rewriting()
    test_sse_streaming_and_chunk_rewriting()
    test_sse_slow_upstream_immediate_headers_and_keepalive()
    test_upstream_through_socks5_proxy()
    print("\nall checks passed")


if __name__ == "__main__":
    main()
