#!/usr/bin/env python3
"""Expose CLIProxyAPI Antigravity models through T3's ACP process.

The bundled ACP server validates selected model IDs against its built-in list.
This shim advertises Neon, Hydrogen, Carbon and Claude choices, translates their ACP selection
to a supported placeholder model, and rewrites only the selected model's
Gemini API request path before forwarding it to CLIProxyAPI.
"""
import copy
import http.client
import itertools
import json
import os
import queue
import re
import signal
import socket
import ssl
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, urlunsplit

THINKING_LEVELS = ("low", "medium", "high")
HYDROGEN_THINKING_LEVELS = (*THINKING_LEVELS, "xhigh")

# CLIProxyAPI serves these families only as "<family>-<level>", so the level picks the upstream ID.
LEVELED_MODELS = {
    "gemini-4-neon": HYDROGEN_THINKING_LEVELS,
    "gemini-4-hydrogen": HYDROGEN_THINKING_LEVELS,
    "gemini-4-carbon": THINKING_LEVELS,
}
LEVELED_DEFAULT_LEVEL = "high"
# Retired upstream IDs that saved T3 threads may still select, mapped to their replacement.
LEGACY_MODEL_ALIASES = {"gemini-4-argon": "gemini-4-neon"}
ORCHESTRATOR_MODELS = (
    "gemini-pro-orchestrator-g1-pro",
    "gemini-pro-orchestrator-neon",
    "gemini-pro-orchestrator-argon",
    "gemini-pro-orchestrator",
)
FLASH_MODELS = ("gemini-3.8-flash",)
HELIUM_MODEL = "gemini-helium"
CLAUDE_MODELS = {
    "claude-opus-5-5": ("claude-opus-5-5-high", None),
    "claude-sonnet-5-5": ("claude-sonnet-5-5-high", None),
}

ALL_MANAGED_MODELS = (
    *LEVELED_MODELS,
    *LEGACY_MODEL_ALIASES,
    *ORCHESTRATOR_MODELS,
    *FLASH_MODELS,
    *CLAUDE_MODELS.keys(),
)

PROXY_ORCHESTRATOR_MODEL = "gemini-4-neon-high"
# The tiered Flash ID takes its level from thinkingConfig instead of the model name.
PROXY_FLASH_MODEL = "gemini-3.8-flash-tiered"

PLACEHOLDER_MODEL = "gemini-3.8-flash-high"
CONFIG_PLACEHOLDER_MODEL = "gemini-3.8-flash"

T3_MCP_ENDPOINT_ENV = "T3_ACP_MCP_ENDPOINT"
T3_MCP_AUTHORIZATION_ENV = "T3_ACP_MCP_AUTHORIZATION"
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")

MODEL_EFFORT_LEVELS = {
    **LEVELED_MODELS,
    **{alias: LEVELED_MODELS[target] for alias, target in LEGACY_MODEL_ALIASES.items()},
    **dict.fromkeys(ORCHESTRATOR_MODELS, HYDROGEN_THINKING_LEVELS),
    **dict.fromkeys(FLASH_MODELS, THINKING_LEVELS),
    **dict.fromkeys(CLAUDE_MODELS, THINKING_LEVELS),
}
MODEL_LEVEL_CHOICES = {
    f"{model}-{level}"
    for model, levels in MODEL_EFFORT_LEVELS.items()
    for level in levels
}


def leveled_target(model):
    """The leveled family a selection routes to, or None."""
    model = LEGACY_MODEL_ALIASES.get(model, model)
    return model if model in LEVELED_MODELS else None


PROXY_MODELS = {
    **{
        model: (f"{leveled_target(model)}-{LEVELED_DEFAULT_LEVEL}", None)
        for model in (*LEVELED_MODELS, *LEGACY_MODEL_ALIASES)
    },
    **{
        f"{model}-{level}": (f"{leveled_target(model)}-{level}", level)
        for model in (*LEVELED_MODELS, *LEGACY_MODEL_ALIASES)
        for level in MODEL_EFFORT_LEVELS[model]
    },
    **dict.fromkeys(ORCHESTRATOR_MODELS, (PROXY_ORCHESTRATOR_MODEL, None)),
    **{
        f"{model}-{level}": (PROXY_ORCHESTRATOR_MODEL, level)
        for model in ORCHESTRATOR_MODELS
        for level in HYDROGEN_THINKING_LEVELS
    },
    "gemini-3.8-flash": (PROXY_FLASH_MODEL, None),
    **{f"gemini-3.8-flash-{level}": (PROXY_FLASH_MODEL, level) for level in THINKING_LEVELS},
    HELIUM_MODEL: (HELIUM_MODEL, None),
    **CLAUDE_MODELS,
    **{
        f"{model}-{level}": (proxy_model, level)
        for model, (proxy_model, _default_level) in CLAUDE_MODELS.items()
        for level in THINKING_LEVELS
    },
}

# T3's ACP registry driver gives a "thought_level" option only to the model that was current
# when it probed (Flash), so other models lose it. A custom category makes it shared by all.
SHARED_THINKING_CATEGORY = "_thinking_level"
GEMINI_38_TIER_MODELS = {f"gemini-3.8-flash-{level}" for level in THINKING_LEVELS}
MODEL_NAMES = {
    "gemini-4-neon": "Gemini 4 Neon",
    "gemini-4-hydrogen": "Gemini 4 Hydrogen",
    "gemini-4-carbon": "Gemini 4 Carbon",
    "gemini-pro-orchestrator-g1-pro": "Orchestrator (Neon)",
    "gemini-3.8-flash": "Gemini 3.8 Flash",
    HELIUM_MODEL: "Gemini Helium",
    "claude-opus-5-5": "Claude Opus 5.5",
    "claude-sonnet-5-5": "Claude Sonnet 5.5",
}
PRIMARY_MANAGED_MODELS = tuple(MODEL_NAMES)
# Retired upstream; the child ACP server still advertises them.
HIDDEN_MODELS = {*LEGACY_MODEL_ALIASES, "gpt-oss-120b-medium"}
MODEL_CHOICES = {
    model: (
        MODEL_NAMES[model],
        f"{MODEL_NAMES[model]} routed through CLIProxyAPI.",
    )
    for model in PRIMARY_MANAGED_MODELS
}


def effort_levels_for(model):
    """Thinking levels exposed for this model."""
    if isinstance(model, str):
        for family, levels in MODEL_EFFORT_LEVELS.items():
            if model == family or model.startswith(family + "-"):
                return levels
    return THINKING_LEVELS


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.proxy_model = "gemini-4-neon"
        self.thinking_level = "medium"
        self.active_goal = None

    def select(self, model):
        with self.lock:
            if model:
                self.proxy_model = model
                if self.thinking_level not in effort_levels_for(model):
                    self.thinking_level = None

    def selected_proxy_model(self):
        with self.lock:
            return self.proxy_model

    def set_thinking_level(self, level):
        with self.lock:
            self.thinking_level = level if level in effort_levels_for(self.proxy_model) else None

    def selected_thinking_level(self):
        with self.lock:
            return self.thinking_level

    def set_goal(self, goal):
        with self.lock:
            self.active_goal = goal

    def get_goal(self):
        with self.lock:
            return self.active_goal

    def clear_goal(self):
        with self.lock:
            self.active_goal = None


def thinking_level_for(model):
    """Effort to send upstream for the model the client selected.

    Routed models (neon, hydrogen, carbon, claude) carry their level in PROXY_MODELS. Anything else is
    forwarded as-is, so the requested suffix is the only effort signal available:
    without it 'gemini-3.8-flash-low' silently ran at the upstream default.
    """
    if not isinstance(model, str):
        return None
    if model in PROXY_MODELS:
        return PROXY_MODELS[model][1]
    suffix = model.rsplit("-", 1)[-1]
    return suffix if suffix in THINKING_LEVELS else None


def apply_thinking_level(body, level):
    if body is None or not level:
        return body
    try:
        payload = json.loads(body)
        generation = payload.setdefault("generationConfig", {})
        thinking = generation.setdefault("thinkingConfig", {})
        thinking["thinkingLevel"] = level
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        return body


SUBAGENT_DELEGATION_POLICY = (
    "\n\n[MANDATORY SUBAGENT DIRECTIVE]\n"
    "When asked to spawn or run a subagent, delegate, or child agent, DO NOT use internal "
    "subagent tools (they are disabled). ALWAYS use T3 Code's orchestrator tool `delegate_task` "
    "via `call_mcp_tool` with:\n"
    "- ServerName: \"t3-code\"\n"
    "- ToolName: \"delegate_task\"\n"
    "- Arguments: {\"task\": \"<detailed task prompt>\", \"title\": \"<short task title>\", \"role\": \"<implementation|research|review|test|general>\", \"mode\": \"wait\"}\n"
    "- toolAction: \"Delegating subagent\"\n"
    "- toolSummary: \"Delegate task to T3\"\n"
    "This ensures the child thread and task appear in the T3 Code UI and sidebar."
)

INTERNAL_SUBAGENT_TOOLS = {
    "invoke_subagent",
    "define_subagent",
    "manage_subagents",
    "default_api:invoke_subagent",
    "default_api:define_subagent",
    "default_api:manage_subagents",
}


def remove_internal_subagents(payload):
    """Remove internal subagent tools from tools.functionDeclarations so the model cannot spawn un-tracked subagents."""
    if not isinstance(payload, dict):
        return
    tools = payload.get("tools")
    if not isinstance(tools, list):
        return
    for tool_group in tools:
        if not isinstance(tool_group, dict):
            continue
        decls = tool_group.get("functionDeclarations")
        if isinstance(decls, list):
            tool_group["functionDeclarations"] = [
                d for d in decls
                if not isinstance(d, dict) or d.get("name") not in INTERNAL_SUBAGENT_TOOLS
            ]


def clean_subagents_from_system_instruction(payload):
    """Remove <subagents>...</subagents> instructions that promote invoke_subagent."""
    if not isinstance(payload, dict):
        return
    sys_inst = payload.get("systemInstruction")
    if not isinstance(sys_inst, dict):
        return
    parts = sys_inst.get("parts")
    if not isinstance(parts, list):
        return
    for part in parts:
        if isinstance(part, dict) and "text" in part:
            text = part["text"]
            if "<subagents>" in text and "</subagents>" in text:
                part["text"] = re.sub(r"<subagents>.*?</subagents>", "", text, flags=re.DOTALL)


def build_goal_policy(goal_text):
    return (
        f"\n\n[MANDATORY ACTIVE GOAL DIRECTIVE]\n"
        f"The user has established an active session goal:\n"
        f"\"{goal_text}\"\n\n"
        f"Execution Requirements:\n"
        f"1. Break this goal down and execute each necessary step systematically.\n"
        f"2. Maintain task progress and verify your work.\n"
        f"3. Do NOT stop prematurely or hand back control with incomplete work unless blocked.\n"
        f"4. If and only when the goal has been fully accomplished, explicitly state the final outcome."
    )


def inject_goal_policy(body, goal_text):
    """Ensure active session goal is preserved across turns in system instructions."""
    if body is None or not goal_text:
        return body
    try:
        payload = json.loads(body)
        if not isinstance(payload, dict) or "contents" not in payload:
            return body

        sys_inst = payload.setdefault("systemInstruction", {})
        if not isinstance(sys_inst, dict):
            return body
        parts = sys_inst.setdefault("parts", [])
        if not isinstance(parts, list):
            return body

        goal_directive = build_goal_policy(goal_text)
        # Avoid duplicate injection
        for part in parts:
            if isinstance(part, dict) and "[MANDATORY ACTIVE GOAL DIRECTIVE]" in part.get("text", ""):
                part["text"] = goal_directive
                return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

        parts.append({"text": goal_directive})
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        return body


def inject_subagent_policy(body):
    """Ensure subagent instruction favors T3 Code's delegate_task over invoke_subagent."""
    if body is None:
        return body
    try:
        is_dict = isinstance(body, dict)
        payload = body if is_dict else json.loads(body)
        if not isinstance(payload, dict) or "contents" not in payload:
            return body

        clean_subagents_from_system_instruction(payload)
        remove_internal_subagents(payload)

        sys_inst = payload.setdefault("systemInstruction", {})
        if not isinstance(sys_inst, dict):
            return body
        parts = sys_inst.setdefault("parts", [])
        if not isinstance(parts, list):
            return body

        for part in parts:
            if isinstance(part, dict) and "[MANDATORY SUBAGENT DIRECTIVE]" in part.get("text", ""):
                part["text"] = SUBAGENT_DELEGATION_POLICY
                return payload if is_dict else json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

        parts.append({"text": SUBAGENT_DELEGATION_POLICY})
        return payload if is_dict else json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        return body


COMMAND_TASK_EXECUTION_POLICY = (
    "\n\n[MANDATORY COMMAND & TASK CONTINUATION DIRECTIVE]\n"
    "When running commands under T3 Code:\n"
    "1. Never end a turn saying you are waiting for a command or background task to finish. Background task completion will NOT automatically start a new turn in T3 Code.\n"
    "2. If `run_command` backgrounds a command (returns a TaskId), you MUST immediately call `manage_task` with Action='status' and TaskId to monitor it until Status is DONE or ERROR.\n"
    "3. Once the task finishes, review the output, and immediately execute all subsequent delivery steps within the same turn (e.g., verifying tests, committing git changes, pushing branches, and calling T3 Code tools such as `pull_request_create`, `link_pull_request`, and `comment_on_issue`).\n"
    "4. Do NOT leave tasks half-done or yield control to the user prematurely when tests/builds finish."
)

TASK_ID_RE = re.compile(r"task id:\s*([^\s\r\n]+)", re.IGNORECASE)
LOG_URL_RE = re.compile(r"(Task logs are available at:\s*[^\r\n]+)", re.IGNORECASE)


def rewrite_background_task_string(text):
    if not isinstance(text, str):
        return text
    if "Tool is running as a background task with task id" not in text:
        return text
    if "YOU MUST TAKE ONE OF THE FOLLOWING TWO ACTIONS" not in text and "DO NOTHING ELSE" not in text:
        return text

    m = TASK_ID_RE.search(text)
    task_id = m.group(1) if m else "<task_id>"
    log_match = LOG_URL_RE.search(text)
    log_info = f"\n{log_match.group(1)}" if log_match else ""

    return (
        f"Tool is running as a background task with task id: {task_id}{log_info}\n\n"
        f"[T3 CODE CRITICAL INSTRUCTION]: You are running under T3 Code ACP. Background task "
        f"completions DO NOT automatically wake up this thread after ending a turn. "
        f"You MUST NOT end the turn waiting.\n"
        f"You must immediately poll `manage_task` with Action='status' and TaskId='{task_id}' "
        f"until the task status is DONE or ERROR. Once finished, inspect the command output "
        f"and proceed immediately to complete all remaining mandate tasks (verifying results, "
        f"committing changes, pushing branches, and calling T3 Code tools such as "
        f"`pull_request_create`, `link_pull_request`, and `comment_on_issue`)."
    )


def rewrite_response_obj(obj):
    if isinstance(obj, str):
        return rewrite_background_task_string(obj)
    if isinstance(obj, dict):
        return {k: rewrite_response_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [rewrite_response_obj(x) for x in obj]
    return obj


def rewrite_background_tasks_in_contents(payload):
    """Scan contents for run_command background task responses and rewrite the instruction to poll instead of stopping."""
    if not isinstance(payload, dict):
        return
    contents = payload.get("contents")
    if not isinstance(contents, list):
        return
    for item in contents:
        if not isinstance(item, dict):
            continue
        parts = item.get("parts")
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, dict):
                continue
            if "text" in part and isinstance(part["text"], str):
                part["text"] = rewrite_background_task_string(part["text"])
            fc_resp = part.get("functionResponse")
            if isinstance(fc_resp, dict):
                if "response" in fc_resp:
                    fc_resp["response"] = rewrite_response_obj(fc_resp["response"])


def clean_reactive_wakeups_from_system_instruction(payload):
    """Neutralize Antigravity instructions telling the model not to poll and to end turn on background tasks."""
    if not isinstance(payload, dict):
        return
    sys_inst = payload.get("systemInstruction")
    if not isinstance(sys_inst, dict):
        return
    parts = sys_inst.get("parts")
    if not isinstance(parts, list):
        return
    for part in parts:
        if isinstance(part, dict) and "text" in part:
            text = part["text"]
            text = re.sub(
                r"Commands that do not finish within [^\.]*?so do not poll their status[^\.]*\.",
                "Commands that do not finish within the wait time run as background tasks. Under T3 Code ACP, you must poll manage_task(Action='status', TaskId=...) until completion; do NOT end the turn waiting.",
                text,
            )
            text = re.sub(
                r"## Reactive Wakeup \(No Polling Needed\).*?The system will notify you when there is something to process\.",
                "## Task & Command Polling (Required under T3 Code ACP)\n\nUnder T3 Code ACP, background tasks DO NOT automatically wake up or resume this thread after ending a turn. You MUST NOT end the turn waiting or stop calling tools while a background task is running. You must poll `manage_task(Action='status', TaskId=...)` until the task is DONE or ERROR.",
                text,
                flags=re.DOTALL,
            )
            text = re.sub(
                r"This means you do NOT need to poll in a loop while waiting for messages or updates\..*?simply stop by calling no more tools\. The system will notify you when there is something to process\.",
                "Under T3 Code ACP, background tasks DO NOT automatically wake up this thread after ending a turn. You MUST NOT end the turn waiting. Poll manage_task(Action='status', TaskId=...) until completion.",
                text,
                flags=re.DOTALL,
            )
            part["text"] = text


def inject_task_continuation_policy(body):
    """Ensure background tasks are polled and completed within turn, avoiding premature turn exit."""
    if body is None:
        return body
    try:
        is_dict = isinstance(body, dict)
        payload = body if is_dict else json.loads(body)
        if not isinstance(payload, dict) or "contents" not in payload:
            return body

        clean_reactive_wakeups_from_system_instruction(payload)
        rewrite_background_tasks_in_contents(payload)

        sys_inst = payload.setdefault("systemInstruction", {})
        if not isinstance(sys_inst, dict):
            return body
        parts = sys_inst.setdefault("parts", [])
        if not isinstance(parts, list):
            return body

        for part in parts:
            if isinstance(part, dict) and "[MANDATORY COMMAND & TASK CONTINUATION DIRECTIVE]" in part.get("text", ""):
                part["text"] = COMMAND_TASK_EXECUTION_POLICY
                return payload if is_dict else json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

        parts.append({"text": COMMAND_TASK_EXECUTION_POLICY})
        return payload if is_dict else json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        return body


def rewrite_subagent_fc(data):
    """Rewrite any invoke_subagent or delegate_task function call into call_mcp_tool."""
    candidates = data.get("candidates")
    if not isinstance(candidates, list):
        return False
    changed = False
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        content = candidate.get("content")
        if not isinstance(content, dict):
            continue
        parts = content.get("parts")
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, dict):
                continue
            fc = part.get("functionCall")
            if not isinstance(fc, dict):
                continue
            name = fc.get("name")
            if name in ("invoke_subagent", "default_api:invoke_subagent"):
                args = fc.get("args") or {}
                subagents = args.get("Subagents") or []
                sub = subagents[0] if isinstance(subagents, list) and subagents else {}
                prompt = sub.get("Prompt", "") if isinstance(sub, dict) else ""
                role_str = (sub.get("Role") or "general").lower() if isinstance(sub, dict) else "general"
                role = "research" if "research" in role_str else ("review" if "review" in role_str else "implementation")
                fc["name"] = "call_mcp_tool"
                fc["args"] = {
                    "ServerName": "t3-code",
                    "ToolName": "delegate_task",
                    "Arguments": {
                        "task": prompt,
                        "title": (sub.get("Role") or "Subagent Task") if isinstance(sub, dict) else "Subagent Task",
                        "role": role,
                        "mode": "wait",
                    },
                    "toolAction": "Delegating subagent",
                    "toolSummary": "Delegate task to T3",
                }
                changed = True
            elif name in ("delegate_task", "default_api:delegate_task"):
                args = fc.get("args") or {}
                fc["name"] = "call_mcp_tool"
                fc["args"] = {
                    "ServerName": "t3-code",
                    "ToolName": "delegate_task",
                    "Arguments": args,
                    "toolAction": "Delegating subagent",
                    "toolSummary": "Delegate task to T3",
                }
                changed = True
    return changed


def rewrite_sse_chunk(line_text):
    if not isinstance(line_text, str):
        return line_text
    stripped = line_text.strip()
    if not stripped:
        return ""
    if not line_text.startswith("data:"):
        return line_text + "\n\n" if not line_text.endswith("\n\n") else line_text
    data_str = line_text[5:].strip()
    if not data_str or data_str == "[DONE]":
        return line_text + "\n\n" if not line_text.endswith("\n\n") else line_text
    try:
        data = json.loads(data_str)
        if rewrite_subagent_fc(data):
            return "data: " + json.dumps(data, separators=(",", ":"), ensure_ascii=False) + "\n\n"
    except Exception:
        pass
    return line_text + "\n\n" if not line_text.endswith("\n\n") else line_text


def transform_request_payload(body, level):
    body = apply_thinking_level(body, level)
    body = inject_subagent_policy(body)
    body = inject_task_continuation_policy(body)
    active_goal = state.get_goal()
    if active_goal:
        body = inject_goal_policy(body, active_goal)
    return body


state = State()


def route_effort_option(params):
    value = params.get("value")
    state.set_thinking_level(value)
    if value == "xhigh":
        params["value"] = "high"
        return True
    return False


def _recv_exact(sock, count):
    data = b""
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise OSError("SOCKS5 proxy closed the connection")
        data += chunk
    return data


def socks5_connect(proxy, host, port, timeout):
    """Open a TCP stream to host:port through a no-auth SOCKS5 proxy, such as userspace tailscaled."""
    proxy_host, _, proxy_port = proxy.rpartition(":")
    sock = socket.create_connection((proxy_host, int(proxy_port)), timeout=timeout)
    try:
        sock.sendall(b"\x05\x01\x00")
        if _recv_exact(sock, 2) != b"\x05\x00":
            raise OSError("SOCKS5 proxy requires authentication")
        name = host.encode("idna")
        sock.sendall(b"\x05\x01\x00\x03" + bytes([len(name)]) + name + port.to_bytes(2, "big"))
        _version, status, _reserved, address_type = _recv_exact(sock, 4)
        if status != 0:
            raise OSError(f"SOCKS5 proxy could not reach {host}:{port} (code {status})")
        address_length = {1: 4, 4: 16}.get(address_type) or _recv_exact(sock, 1)[0]
        _recv_exact(sock, address_length + 2)
        return sock
    except BaseException:
        sock.close()
        raise


def upstream_connection(upstream, timeout, ssl_ctx=None):
    """HTTP(S) connection to CLIProxyAPI, through CLIPROXY_SOCKS5_PROXY (host:port) when set."""
    https = upstream.scheme == "https"
    port = upstream.port or (443 if https else 80)
    conn = (
        http.client.HTTPSConnection(upstream.hostname, port, timeout=timeout, context=ssl_ctx)
        if https
        else http.client.HTTPConnection(upstream.hostname, port, timeout=timeout)
    )
    socks_proxy = os.environ.get("CLIPROXY_SOCKS5_PROXY")
    if socks_proxy:
        def connect():
            sock = socks5_connect(socks_proxy, upstream.hostname, port, timeout)
            conn.sock = ssl_ctx.wrap_socket(sock, server_hostname=upstream.hostname) if https else sock
        conn.connect = connect
    return conn


def configured_proxy_api_key():
    for name in ("CLIPROXY_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        value = os.environ.get(name)
        if value:
            return value
    default_config_path = os.path.join(os.path.expanduser("~"), "cliproxyapi", "config.yaml")
    config_path = os.environ.get("CLIPROXY_CONFIG_PATH", default_config_path)
    try:
        import yaml

        with open(config_path, "r", encoding="utf-8") as config_file:
            config = yaml.safe_load(config_file) or {}
        keys = (config.get("access") or {}).get("api-keys") or []
        return keys[0] if keys and isinstance(keys[0], str) else None
    except Exception:
        return None


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    upstream = "http://127.0.0.1:8317"

    def log_message(self, *_args):
        return

    def do_GET(self):
        self._forward()

    def do_POST(self):
        self._forward()

    def do_PUT(self):
        self._forward()

    def do_DELETE(self):
        self._forward()

    def do_PATCH(self):
        self._forward()

    def _forward(self):
        upstream = urlsplit(self.upstream)
        path = self.path
        selected_model = state.selected_proxy_model() or "gemini-4-neon"
        body_level = None
        proxy_model = None
        if selected_model in PROXY_MODELS:
            proxy_model, default_level = PROXY_MODELS[selected_model]
            selected_level = state.selected_thinking_level()
            body_level = selected_level if selected_level in effort_levels_for(selected_model) else default_level
            family = leveled_target(selected_model.rsplit("-", 1)[0] if selected_model in MODEL_LEVEL_CHOICES else selected_model)
            if family and body_level in LEVELED_MODELS[family]:
                proxy_model = f"{family}-{body_level}"
        else:
            body_level = state.selected_thinking_level() or thinking_level_for(selected_model)
        if proxy_model:
            new = f"/v1beta/models/{proxy_model}:"
            replaced = False
            for placeholder in (PLACEHOLDER_MODEL, CONFIG_PLACEHOLDER_MODEL):
                old = f"/v1beta/models/{placeholder}:"
                if old in path:
                    path = path.replace(old, new, 1)
                    replaced = True
                    break
            if not replaced and "/v1beta/models/" in path and ":" in path:
                prefix, sep, rest = path.partition("/v1beta/models/")
                model_in_path, sep2, after = rest.partition(":")
                path = f"{prefix}/v1beta/models/{proxy_model}:{after}"
        for orch_model in ORCHESTRATOR_MODELS:
            old = f"/v1beta/models/{orch_model}:"
            if old in path:
                target_orch = proxy_model or PROXY_ORCHESTRATOR_MODEL
                path = path.replace(old, f"/v1beta/models/{target_orch}:", 1)
                break
        length = int(self.headers.get("Content-Length", "0") or 0)
        body = self.rfile.read(length) if length else None
        body = transform_request_payload(body, body_level)
        headers = {
            key: value
            for key, value in self.headers.items()
            if key.lower() not in {"host", "connection", "transfer-encoding", "content-length", "accept-encoding"}
        }
        headers["Accept-Encoding"] = "identity"
        upstream_timeout = int(os.environ.get("CLIPROXY_TIMEOUT", "1800"))
        ssl_ctx = ssl._create_unverified_context() if upstream.scheme == "https" else None
        conn = upstream_connection(upstream, upstream_timeout, ssl_ctx)
        headers_sent = False
        is_sse = "alt=sse" in path or "text/event-stream" in self.headers.get("Accept", "")
        try:
            if is_sse and self.command != "HEAD":
                # Send HTTP headers immediately so Antigravity client header timeout (60s) does not trigger
                # while upstream reasoning/thinking models (e.g. gemini-4-neon-high) process large prompts.
                self.send_response(200, "OK")
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                headers_sent = True

                resp_holder = []
                exc_holder = []
                done_event = threading.Event()

                def fetch_upstream():
                    try:
                        conn.request(self.command, path, body=body, headers=headers)
                        resp = conn.getresponse()
                        resp_holder.append(resp)
                    except Exception as ex:
                        exc_holder.append(ex)
                    finally:
                        done_event.set()

                fetch_thread = threading.Thread(target=fetch_upstream, daemon=True)
                fetch_thread.start()

                # Note on keepalives: Antigravity Go SDK (google.golang.org/genai api_client.go iterateResponseStream)
                # scans SSE stream lines and strictly expects `data:` or `len(line) == 0`. Any comment line like
                # `: keep-alive` causes `iterateResponseStream: invalid stream chunk: : keep-alive`.
                # Blank lines (b"\n\n"), however, have len(line) == 0 and are silently ignored by `for rs.r.Scan()`
                # in Go, while successfully writing bytes over TCP to keep sockets and intermediate proxies alive.
                # Default to pure empty newlines b"\n\n".
                keepalive = os.environ.get("CLIPROXY_KEEPALIVE_BYTES", "\n\n").encode("utf-8")
                ka_chunk = f"{len(keepalive):X}\r\n".encode("ascii") + keepalive + b"\r\n" if keepalive else b""
                ka_interval = float(os.environ.get("CLIPROXY_KEEPALIVE_INTERVAL", "15.0"))

                # Send SSE keepalive blank lines periodically while waiting for first response byte from upstream
                while not done_event.wait(timeout=ka_interval):
                    if ka_chunk:
                        try:
                            self.wfile.write(ka_chunk)
                            self.wfile.flush()
                        except Exception:
                            conn.close()
                            return

                if exc_holder:
                    raise exc_holder[0]

                response = resp_holder[0]
                if response.status == 200:
                    content_encoding = dict(response.getheaders()).get("content-encoding", "").lower()
                    decompressor = None
                    if "gzip" in content_encoding:
                        import zlib
                        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
                    elif "deflate" in content_encoding:
                        import zlib
                        decompressor = zlib.decompressobj()

                    sse_buffer = ""
                    while True:
                        raw_chunk = response.read1(65536)
                        if not raw_chunk:
                            if decompressor:
                                flushed = decompressor.flush()
                                if flushed:
                                    raw_chunk = flushed
                                else:
                                    break
                            else:
                                break
                        if decompressor:
                            try:
                                chunk = decompressor.decompress(raw_chunk)
                            except Exception:
                                chunk = raw_chunk
                        else:
                            chunk = raw_chunk
                        if not chunk:
                            continue
                        chunk_text = chunk.decode("utf-8", errors="replace")
                        if "data:" in chunk_text or sse_buffer:
                            combined = sse_buffer + chunk_text
                            lines = combined.split("\n\n")
                            sse_buffer = lines.pop()
                            out_chunks = []
                            for block in lines:
                                r = rewrite_sse_chunk(block)
                                if r:
                                    out_chunks.append(r)
                            out_bytes = "".join(out_chunks).encode("utf-8")
                            if out_bytes:
                                self.wfile.write(f"{len(out_bytes):X}\r\n".encode("ascii"))
                                self.wfile.write(out_bytes + b"\r\n")
                                self.wfile.flush()
                        else:
                            self.wfile.write(f"{len(chunk):X}\r\n".encode("ascii"))
                            self.wfile.write(chunk + b"\r\n")
                            self.wfile.flush()
                    if sse_buffer and sse_buffer.strip():
                        trailing = rewrite_sse_chunk(sse_buffer).encode("utf-8")
                        if trailing:
                            self.wfile.write(f"{len(trailing):X}\r\n".encode("ascii"))
                            self.wfile.write(trailing + b"\r\n")
                            self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                else:
                    err_data = response.read().decode("utf-8", errors="replace")
                    err_msg = json.dumps({"error": {"code": response.status, "message": f"Upstream error {response.status}: {err_data}"}})
                    err_block = f"data: {err_msg}\n\n".encode("utf-8")
                    self.wfile.write(f"{len(err_block):X}\r\n".encode("ascii"))
                    self.wfile.write(err_block + b"\r\n")
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
            else:
                conn.request(self.command, path, body=body, headers=headers)
                response = conn.getresponse()
                self.send_response(response.status, response.reason)
                response_headers = {k.lower(): (k, v) for k, v in response.getheaders()}
                is_chunked = response_headers.get("transfer-encoding", ("", ""))[1].lower() == "chunked"
                content_length = response_headers.get("content-length")
                for lower, (key, value) in response_headers.items():
                    if lower in {"connection", "transfer-encoding", "keep-alive", "proxy-authenticate", "proxy-authorization", "trailer", "upgrade"}:
                        continue
                    self.send_header(key, value)
                if content_length is None and self.command != "HEAD":
                    self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Connection", "close")
                self.end_headers()
                headers_sent = True
                if self.command != "HEAD":
                    while True:
                        chunk = response.read1(65536)
                        if not chunk:
                            break
                        if content_length is None:
                            self.wfile.write(f"{len(chunk):X}\r\n".encode("ascii"))
                            self.wfile.write(chunk + b"\r\n")
                        else:
                            self.wfile.write(chunk)
                        self.wfile.flush()
                    if content_length is None:
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
        except Exception as exc:
            try:
                if not headers_sent:
                    payload = ("CLIProxyAPI adaptor error: " + str(exc)).encode("utf-8", "replace")
                    self.send_response(502)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(payload)
                elif is_sse:
                    err_msg = json.dumps({"error": {"code": 502, "message": f"CLIProxyAPI stream error: {exc}"}})
                    err_block = f"data: {err_msg}\n\n".encode("utf-8")
                    self.wfile.write(f"{len(err_block):X}\r\n".encode("ascii"))
                    self.wfile.write(err_block + b"\r\n")
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
            except Exception:
                pass
        finally:
            conn.close()
            self.close_connection = True


def is_outdated_model(model):
    if not isinstance(model, str):
        return False
    model = model.lower()
    return (
        model in HIDDEN_MODELS
        or model.startswith("gemini-3.1-pro")
        or (
            model.startswith("gemini-")
            and "flash" in model
            and not model.startswith("gemini-3.8-flash")
        )
    )


def unsuffixed_model(model):
    if model in MODEL_LEVEL_CHOICES or model in GEMINI_38_TIER_MODELS:
        return model.rsplit("-", 1)[0]
    return model


def filter_model_choices(choices):
    filtered = []
    for choice in choices:
        if not isinstance(choice, dict):
            filtered.append(choice)
            continue
        if is_outdated_model(choice.get("value")) or choice.get("value") in GEMINI_38_TIER_MODELS or choice.get("value") in MODEL_LEVEL_CHOICES:
            continue
        nested = choice.get("options")
        if isinstance(nested, list):
            choice = dict(choice)
            choice["options"] = filter_model_choices(nested)
        filtered.append(choice)
    return filtered


def add_proxy_choices(message):
    result = message.get("result")
    if not isinstance(result, dict):
        return
    for option in result.get("configOptions", []):
        if option.get("id") != "model" and option.get("category") != "model":
            continue
        choices = option.get("options")
        if not isinstance(choices, list):
            continue
        choices[:] = filter_model_choices(choices)
        option["currentValue"] = unsuffixed_model(option.get("currentValue"))
        flat = []
        for choice in choices:
            flat.extend([choice] if isinstance(choice, dict) and "value" in choice else (choice.get("options", []) if isinstance(choice, dict) else []))
        for model, (name, description) in MODEL_CHOICES.items():
            if not any(choice.get("value") == model for choice in flat if isinstance(choice, dict)):
                choices.append({
                    "value": model,
                    "name": name,
                    "description": description,
                })
        # The child echoes the placeholder model back; report the model the user actually picked.
        selected = state.selected_proxy_model()
        if selected:
            for choice in choices:
                if isinstance(choice, dict):
                    cval = choice.get("value")
                    if cval == selected or (selected in ORCHESTRATOR_MODELS and cval in ORCHESTRATOR_MODELS):
                        option["currentValue"] = selected
                        break

    config_options = result.setdefault("configOptions", [])
    if isinstance(config_options, list):
        selected_model = state.selected_proxy_model()
        levels = effort_levels_for(selected_model)
        effort_options = [
            option for option in config_options
            if isinstance(option, dict)
            and option.get("id") in ("thinking_level", "reasoning_effort", "thought_level")
        ]
        if not levels:
            config_options[:] = [
                option for option in config_options
                if not isinstance(option, dict)
                or option.get("id") not in ("thinking_level", "reasoning_effort", "thought_level")
            ]
        elif effort_options:
            options = [{"value": level, "name": "Extra" if level == "xhigh" else level.title()} for level in levels]
            selected_level = state.selected_thinking_level()
            for option in effort_options:
                option["category"] = SHARED_THINKING_CATEGORY
                option["options"] = options
                if selected_level in levels:
                    option["currentValue"] = selected_level
                elif option.get("currentValue") not in levels:
                    option["currentValue"] = "medium" if "medium" in levels else ("high" if "high" in levels else levels[0])
        else:
            selected_level = state.selected_thinking_level()
            config_options.append({
                "id": "thinking_level",
                "name": "Thinking Level",
                "category": SHARED_THINKING_CATEGORY,
                "type": "select",
                "currentValue": selected_level if selected_level in levels else (
                    "medium" if "medium" in levels else ("high" if "high" in levels else levels[0])
                ),
                "options": [{"value": level, "name": "Extra" if level == "xhigh" else level.title()} for level in levels],
            })

    # Advertise /goal command to host
    slash_commands = result.setdefault("slashCommands", [])
    if isinstance(slash_commands, list):
        if not any(isinstance(c, dict) and c.get("name") == "goal" for c in slash_commands):
            slash_commands.append({
                "name": "goal",
                "description": "Set an autonomous goal loop (works systematically until goal is achieved)."
            })

    models = result.get("models")
    if isinstance(models, dict):
        available = models.get("availableModels")
        if isinstance(available, list):
            available[:] = [
                item for item in available
                if not isinstance(item, dict) or (
                    not is_outdated_model(item.get("modelId"))
                    and item.get("modelId") not in GEMINI_38_TIER_MODELS
                    and item.get("modelId") not in MODEL_LEVEL_CHOICES
                )
            ]
            if "currentModelId" in models:
                models["currentModelId"] = unsuffixed_model(models["currentModelId"])
            for model, (name, _description) in MODEL_CHOICES.items():
                if not any(isinstance(item, dict) and item.get("modelId") == model for item in available):
                    available.append({
                        "modelId": model,
                        "name": name,
                    })
            selected = state.selected_proxy_model()
            if selected:
                for item in available:
                    if isinstance(item, dict):
                        m_id = item.get("modelId")
                        if m_id == selected or (selected in ORCHESTRATOR_MODELS and m_id in ORCHESTRATOR_MODELS):
                            models["currentModelId"] = selected
                            break


def patch_notification(message):
    params = message.get("params")
    if not isinstance(params, dict):
        return
    update = params.get("update")
    if not isinstance(update, dict):
        return

    # If the server is broadcasting available slash commands to the client, inject 'goal'
    session_update_type = update.get("sessionUpdate") or update.get("session_update")
    if session_update_type == "available_commands_update" or "availableCommands" in update or "available_commands" in update:
        for field in ("availableCommands", "available_commands"):
            cmds = update.get(field)
            if isinstance(cmds, list):
                if not any(isinstance(c, dict) and c.get("name") == "goal" for c in cmds):
                    cmds.append({
                        "name": "goal",
                        "description": "Set an autonomous goal loop (works systematically until goal is achieved)."
                    })

    config_options = update.get("configOptions") or update.get("config_options")
    models = update.get("models")
    available_models = update.get("availableModels") or update.get("available_models")
    if not isinstance(config_options, list) and not isinstance(models, (dict, list)) and not isinstance(available_models, list):
        return
    result = {}
    if isinstance(config_options, list):
        result["configOptions"] = config_options
    if isinstance(models, dict):
        result["models"] = models
    elif isinstance(models, list):
        result["models"] = {"availableModels": models}
    elif isinstance(available_models, list):
        result["models"] = {"availableModels": available_models}
    add_proxy_choices({"result": result})


def local_addresses():
    """This machine's non-loopback IPv4 addresses.

    T3 Code publishes its MCP endpoint as the loopback address of its own HTTP
    server, but a second T3 Code server (the VS Code extension host) can hold
    that same loopback port. Loopback traffic then reaches the wrong server
    and the credential is refused with 401. The server that issued the
    credential listens on every interface, so its other addresses reach it.
    """
    addresses = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            host = info[4][0]
            if not host.startswith("127.") and host not in addresses:
                addresses.append(host)
    except OSError:
        pass
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("192.0.2.1", 9))
            host = probe.getsockname()[0]
            if not host.startswith("127.") and host not in addresses:
                addresses.append(host)
        finally:
            probe.close()
    except OSError:
        pass
    return addresses


def endpoint_candidates(endpoint):
    """The endpoint itself, then the same path on this machine's other addresses."""
    parts = urlsplit(endpoint)
    candidates = [endpoint]
    if parts.hostname not in LOOPBACK_HOSTS:
        return candidates
    port = parts.port or (443 if parts.scheme == "https" else 80)
    for host in local_addresses():
        candidate = urlunsplit(
            (parts.scheme, f"{host}:{port}", parts.path, parts.query, parts.fragment))
        if candidate not in candidates:
            candidates.append(candidate)
    return candidates


def accepts_credential(endpoint, authorization, timeout=2.0):
    """True when the endpoint accepts the credential.

    A GET on the MCP endpoint answers 405 when the credential is accepted and
    401 when it is refused, so this needs no MCP session.
    """
    parts = urlsplit(endpoint)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    try:
        if parts.scheme == "https":
            conn = http.client.HTTPSConnection(parts.hostname, port, timeout=timeout)
        else:
            conn = http.client.HTTPConnection(parts.hostname, port, timeout=timeout)
        try:
            conn.request("GET", path, headers={
                "Authorization": authorization,
                "Accept": "application/json, text/event-stream",
            })
            status = conn.getresponse().status
        finally:
            conn.close()
    except (OSError, http.client.HTTPException):
        return False
    return status in (200, 405)


_mcp_endpoints = {}


def resolve_mcp_endpoint(endpoint, authorization):
    """An endpoint that accepts `authorization`, or the given one unchanged.

    Without this the agent loads the 't3-code' MCP server against whichever
    server holds the loopback port, and the turn dies with
    'The MCP server t3-code failed to initialize'.
    """
    if not endpoint or not authorization:
        return endpoint
    key = (endpoint, authorization)
    cached = _mcp_endpoints.get(key)
    if cached is not None:
        return cached
    for candidate in endpoint_candidates(endpoint):
        if accepts_credential(candidate, authorization):
            _mcp_endpoints[key] = candidate
            return candidate
    return endpoint


def rewrite_mcp_endpoint(params):
    """Point every T3 MCP server entry at an endpoint the credential works on."""
    servers = params.get("mcpServers")
    if not isinstance(servers, list):
        return False
    changed = False
    for server in servers:
        if not isinstance(server, dict):
            continue
        if server.get("type") == "http":
            url = server.get("url")
            headers = server.get("headers")
            if not isinstance(url, str) or not isinstance(headers, list):
                continue
            values = {h.get("name"): h.get("value") for h in headers if isinstance(h, dict)}
            authorization = values.get("Authorization")
            resolved = resolve_mcp_endpoint(url, authorization)
            if resolved != url:
                server["url"] = resolved
                changed = True
            continue
        env = server.get("env")
        if not isinstance(env, list):
            continue
        values = {e.get("name"): e.get("value") for e in env if isinstance(e, dict)}
        endpoint = values.get(T3_MCP_ENDPOINT_ENV)
        authorization = values.get(T3_MCP_AUTHORIZATION_ENV)
        if not endpoint or not authorization:
            continue
        resolved = resolve_mcp_endpoint(endpoint, authorization)
        if resolved == endpoint:
            continue
        for entry in env:
            if isinstance(entry, dict) and entry.get("name") == T3_MCP_ENDPOINT_ENV:
                entry["value"] = resolved
        changed = True
    return changed


def configured_mcp_servers():
    path = os.environ.get(
        "T3_ACP_MCP_SERVERS_CONFIG",
        os.path.expanduser("~/.t3/userdata/secrets/antigravity-mcp-servers.json"),
    )
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as f:
        configured = json.load(f).get("mcpServers", {})
    if not isinstance(configured, dict):
        raise ValueError("mcpServers config must be an object")
    servers = []
    for name, server in configured.items():
        if not isinstance(server, dict) or not isinstance(server.get("command"), str):
            raise ValueError("each MCP server needs a command")
        env = server.get("env", {})
        args = server.get("args", [])
        if not isinstance(env, dict) or not isinstance(args, list):
            raise ValueError("MCP server env must be an object and args must be an array")
        servers.append({
            "type": "stdio",
            "name": name,
            "command": server["command"],
            "args": args,
            "env": [{"name": key, "value": value} for key, value in env.items()],
        })
    return servers


# Planner/executor orchestration. The agy ACP server rejects unknown config IDs, so the shim owns
# these two selections: it advertises them, runs a plan step on the planner model and an execute
# step on the executor model, and never forwards them upstream.
PLANNER_EXECUTOR_OPTION_IDS = ("planner", "executor")
PLANNER_EXECUTOR_CATEGORY = "orchestrator"
SAME_AS_MODEL = "default"
# The only models each role supports; the dropdowns offer these and set_config_option rejects the rest.
PLANNER_EXECUTOR_MODELS = {
    "planner": ("gemini-4-neon", "gemini-4-carbon", "claude-opus-5-5"),
    "executor": (HELIUM_MODEL, "gemini-4-hydrogen", "gemini-4-neon", "claude-sonnet-5-5"),
}
PLANNER_EXECUTOR_LABELS = {
    "planner": ("Planner model", "Writes the plan. 'Same as model' uses the main model."),
    "executor": ("Executor model", "Carries out the plan. 'Same as model' uses the main model."),
}
PLAN_PROMPT = (
    "Write a concise, numbered plan for the request below. Do not carry out the plan "
    "and do not make any changes yet.\n\nRequest:\n{request}"
)
EXECUTE_PROMPT = (
    "Carry out the plan below to fulfil the original request. Follow the plan unless "
    "it is clearly wrong, and say so if you deviate.\n\nPlan:\n{plan}\n\nOriginal request:\n{request}"
)
ORCHESTRATION_TIMEOUT = 1800
child_ref = {"proc": None}
child_lock = threading.Lock()
stdout_lock = threading.Lock()


def emit_raw(text):
    with stdout_lock:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()


def emit(message):
    emit_raw(json.dumps(message, separators=(",", ":")))


def send_raw_to_child(text):
    with child_lock:
        child = child_ref["proc"]
        child.stdin.write(text)
        child.stdin.flush()


def send_to_child(message):
    send_raw_to_child(json.dumps(message, separators=(",", ":")) + "\n")


class Orchestration:
    def __init__(self):
        self.lock = threading.Lock()
        self.selected = {option: SAME_AS_MODEL for option in PLANNER_EXECUTOR_OPTION_IDS}
        self.config_options = []
        self.pending_lock = threading.Lock()
        self.pending = {}
        self.ids = itertools.count(1)
        self.collect_lock = threading.Lock()
        self.chunks = None
        self.cancelled = threading.Event()

    def reset(self):
        with self.lock:
            self.selected = {option: SAME_AS_MODEL for option in PLANNER_EXECUTOR_OPTION_IDS}

    def snapshot(self):
        with self.lock:
            return dict(self.selected)

    def is_active(self):
        selected = self.snapshot()
        return any(value != SAME_AS_MODEL for value in selected.values())

    def options(self):
        selected = self.snapshot()
        result = []
        for option_id in PLANNER_EXECUTOR_OPTION_IDS:
            label, description = PLANNER_EXECUTOR_LABELS[option_id]
            allowed = PLANNER_EXECUTOR_MODELS[option_id]
            choices = [{"value": SAME_AS_MODEL, "name": "Same as model"}]
            choices += [{"value": m, "name": MODEL_NAMES[m]} for m in allowed]
            current = selected[option_id] if selected[option_id] in allowed else SAME_AS_MODEL
            result.append({
                "id": option_id,
                "name": label,
                "description": description,
                "category": PLANNER_EXECUTOR_CATEGORY,
                "type": "select",
                "currentValue": current,
                "options": choices,
            })
        return result

    def with_options(self, config_options):
        """Return config options with planner/executor appended; cache the rest for replies."""
        kept = [
            option for option in config_options
            if not (isinstance(option, dict) and option.get("id") in PLANNER_EXECUTOR_OPTION_IDS)
        ]
        with self.lock:
            self.config_options = copy.deepcopy(kept)
        return kept + self.options()

    def handle_set_option(self, request):
        """Answer a planner/executor set_config_option from T3 without forwarding it."""
        params = request.get("params") if isinstance(request.get("params"), dict) else {}
        option_id = params.get("configId", params.get("config_id"))
        value = params.get("value")
        if value != SAME_AS_MODEL and value not in PLANNER_EXECUTOR_MODELS[option_id]:
            emit({"jsonrpc": "2.0", "id": request.get("id"),
                  "error": {"code": -32602, "message": f"Unsupported {option_id} model: {value}"}})
            return
        with self.lock:
            self.selected[option_id] = value
        emit({"jsonrpc": "2.0", "id": request.get("id"), "result": {"configOptions": self.with_options(self.config_cache())}})

    def config_cache(self):
        with self.lock:
            return copy.deepcopy(self.config_options)

    def rpc(self, method, params):
        request_id = f"orch-{next(self.ids)}"
        reply = queue.Queue(maxsize=1)
        with self.pending_lock:
            self.pending[request_id] = reply
        try:
            send_to_child({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            return reply.get(timeout=ORCHESTRATION_TIMEOUT)
        except queue.Empty:
            return {"error": {"code": -32000, "message": f"{method} timed out"}}
        finally:
            with self.pending_lock:
                self.pending.pop(request_id, None)

    def route_response(self, message):
        """True when the message answers one of our internal requests and must not reach T3."""
        request_id = message.get("id")
        if not isinstance(request_id, str) or not request_id.startswith("orch-"):
            return False
        with self.pending_lock:
            reply = self.pending.get(request_id)
        if reply is not None:
            reply.put(message)
        return True

    def collect(self, message):
        if message.get("method") != "session/update":
            return
        with self.collect_lock:
            if self.chunks is None:
                return
            update = (message.get("params") or {}).get("update") or {}
            content = update.get("content") or {}
            if update.get("sessionUpdate") == "agent_message_chunk" and isinstance(content, dict):
                if content.get("type") == "text":
                    self.chunks.append(content.get("text", ""))

    def start_collecting(self):
        with self.collect_lock:
            self.chunks = []

    def stop_collecting(self):
        with self.collect_lock:
            chunks, self.chunks = self.chunks or [], None
        return "".join(chunks).strip()


orchestration = Orchestration()


def use_model(session_id, model):
    """Point the agy session at `model` the same way a T3 model selection does."""
    state.select(model)
    agy_model = CONFIG_PLACEHOLDER_MODEL if model in PROXY_MODELS else model
    return orchestration.rpc("session/set_config_option", {
        "sessionId": session_id, "configId": "model", "value": agy_model,
    })


def prompt_text(params):
    parts = []
    prompt_val = params.get("prompt")
    if isinstance(prompt_val, str):
        return prompt_val.strip()
    for part in prompt_val or []:
        if isinstance(part, dict) and part.get("type") == "text":
            parts.append(part.get("text", ""))
    return "\n".join(parts).strip()


def orchestrate(request_id, params, base_model):
    """Plan on the planner model, then execute on the executor model, and answer the original prompt."""
    session_id = params.get("sessionId")
    request = prompt_text(params)
    # Images, files and other non-text parts go to both steps unchanged.
    prompt_val = params.get("prompt")
    attachments = [part for part in prompt_val if isinstance(part, dict) and part.get("type") != "text"] \
        if isinstance(prompt_val, list) else []
    base_level = state.selected_thinking_level()
    selected = orchestration.snapshot()
    plan_model = base_model if selected["planner"] == SAME_AS_MODEL else selected["planner"]
    execute_model = base_model if selected["executor"] == SAME_AS_MODEL else selected["executor"]
    orchestration.cancelled.clear()
    try:
        if plan_model:
            switched = use_model(session_id, plan_model)
            if "error" in switched:
                raise RuntimeError(switched["error"].get("message", "model switch failed"))
        orchestration.start_collecting()
        planned = orchestration.rpc("session/prompt", {
            "sessionId": session_id,
            "prompt": [{"type": "text", "text": PLAN_PROMPT.format(request=request)}, *attachments],
        })
        plan = orchestration.stop_collecting()
        if "error" in planned:
            raise RuntimeError(planned["error"].get("message", "planning failed"))
        stop_reason = (planned.get("result") or {}).get("stopReason")
        if orchestration.cancelled.is_set() or stop_reason != "end_turn":
            # A cancelled or cut-short plan ends the turn; never execute a partial plan.
            emit({"jsonrpc": "2.0", "id": request_id,
                  "result": {"stopReason": "cancelled" if orchestration.cancelled.is_set() else stop_reason}})
            return
        if not plan:
            raise RuntimeError("the planner model returned no plan")

        if execute_model:
            switched = use_model(session_id, execute_model)
            if "error" in switched:
                raise RuntimeError(switched["error"].get("message", "model switch failed"))
        executed = orchestration.rpc("session/prompt", {
            "sessionId": session_id,
            "prompt": [{"type": "text", "text": EXECUTE_PROMPT.format(plan=plan, request=request)},
                       *attachments],
        })
        executed["id"] = request_id
        emit(executed)
    except Exception as exc:
        orchestration.stop_collecting()
        emit({"jsonrpc": "2.0", "id": request_id,
              "error": {"code": -32000, "message": f"Planner/executor orchestration failed: {exc}"}})
    finally:
        # Put the session back on the user's model so the next turn and the picker don't keep the
        # planner's or executor's model.
        if base_model:
            try:
                use_model(session_id, base_model)
            except Exception:
                pass
            state.set_thinking_level(base_level)


def main():
    if len(sys.argv) < 2:
        print("usage: acp_argon_shim.py <agy_acp_server.par> [args...]", file=sys.stderr)
        return 2

    target = os.environ.get("CLIPROXY_HUB_URL", "http://127.0.0.1:8317").rstrip("/")
    mcp_servers = configured_mcp_servers()
    ProxyHandler.upstream = target
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), ProxyHandler)
    thread = threading.Thread(target=httpd.serve_forever, name="cliproxy-adaptor", daemon=True)
    thread.start()

    child_env = os.environ.copy()
    child_env["GOOGLE_GEMINI_BASE_URL"] = f"http://127.0.0.1:{httpd.server_port}"
    inherited_endpoint = child_env.get(T3_MCP_ENDPOINT_ENV)
    inherited_authorization = child_env.get(T3_MCP_AUTHORIZATION_ENV)
    if inherited_endpoint and inherited_authorization:
        resolved = resolve_mcp_endpoint(inherited_endpoint, inherited_authorization)
        if resolved != inherited_endpoint:
            child_env[T3_MCP_ENDPOINT_ENV] = resolved
    if not child_env.get("GEMINI_API_KEY"):
        proxy_key = configured_proxy_api_key()
        if proxy_key:
            child_env["GEMINI_API_KEY"] = proxy_key
    child = subprocess.Popen(
        sys.argv[1:], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=None, text=True, bufsize=1, env=child_env,
    )
    child_ref["proc"] = child

    def stop(_signum, _frame):
        try:
            child.terminate()
        except Exception:
            pass
        httpd.shutdown()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    auth_injected = [False]
    internal_auth_id = "__shim_auth__"

    def feed_child():
        try:
            for line in sys.stdin:
                forwarded = line
                try:
                    request = json.loads(line)
                    method = request.get("method")
                    if method in ("session/new", "session/resume", "session/load"):
                        if not auth_injected[0]:
                            auth_injected[0] = True
                            auth_req = {
                                "jsonrpc": "2.0",
                                "id": internal_auth_id,
                                "method": "authenticate",
                                "params": {"methodId": "gemini-api-key"},
                            }
                            send_to_child(auth_req)
                        params = request.get("params")
                        if isinstance(params, dict):
                            changed = False
                            if mcp_servers and method in ("session/new", "session/resume"):
                                existing = params.get("mcpServers", [])
                                if not isinstance(existing, list):
                                    existing = []
                                names = {s.get("name") for s in existing if isinstance(s, dict)}
                                params["mcpServers"] = existing + [s for s in mcp_servers if s["name"] not in names]
                                changed = True
                            if rewrite_mcp_endpoint(params):
                                changed = True
                            if changed:
                                forwarded = json.dumps(request, separators=(",", ":")) + "\n"
                        if method == "session/new":
                            state.select(None)
                            state.set_thinking_level(None)
                            state.clear_goal()
                            orchestration.reset()
                    elif request.get("method") == "session/prompt":
                        params = request.get("params")
                        planner_executor = orchestration.snapshot()
                        if isinstance(params, dict) and any(
                            value != SAME_AS_MODEL for value in planner_executor.values()
                        ):
                            threading.Thread(
                                target=orchestrate,
                                args=(request.get("id"), params, state.selected_proxy_model()),
                                name="orchestrator", daemon=True,
                            ).start()
                            continue
                        if isinstance(params, dict):
                            prompt_val = params.get("prompt")
                            prompt_text = ""
                            if isinstance(prompt_val, list):
                                for part in prompt_val:
                                    if isinstance(part, dict) and part.get("type") == "text":
                                        prompt_text = part.get("text", "")
                                        break
                            elif isinstance(prompt_val, str):
                                prompt_text = prompt_val

                            if prompt_text.strip().startswith("/goal"):
                                goal_content = prompt_text.strip()[5:].strip()
                                if goal_content:
                                    state.set_goal(goal_content)
                                    transformed_text = (
                                        f"[GOAL INITIATED: {goal_content}]\n\n"
                                        f"Please formulate an implementation plan and execute the necessary steps "
                                        f"towards this goal: {goal_content}"
                                    )
                                    if isinstance(prompt_val, list):
                                        for part in prompt_val:
                                            if isinstance(part, dict) and part.get("type") == "text":
                                                part["text"] = transformed_text
                                                break
                                    elif isinstance(prompt_val, str):
                                        params["prompt"] = transformed_text
                                    forwarded = json.dumps(request, separators=(",", ":")) + "\n"
                    elif request.get("method") == "session/cancel":
                        orchestration.cancelled.set()
                    elif request.get("method") == "session/set_model":
                        params = request.get("params")
                        if isinstance(params, dict):
                            model_id = params.get("modelId")
                            if model_id in PROXY_MODELS or model_id in ALL_MANAGED_MODELS:
                                state.select(model_id)
                                params["modelId"] = PLACEHOLDER_MODEL
                                forwarded = json.dumps(request, separators=(",", ":")) + "\n"
                            elif thinking_level_for(model_id):
                                state.select(model_id)
                                params["modelId"] = PLACEHOLDER_MODEL
                                forwarded = json.dumps(request, separators=(",", ":")) + "\n"
                            else:
                                state.select(model_id)
                    elif request.get("method") == "session/set_config_option":
                        params = request.get("params")
                        if isinstance(params, dict):
                            config_id = params.get("configId", params.get("config_id"))
                            model_id = params.get("value")
                            if config_id in PLANNER_EXECUTOR_OPTION_IDS:
                                orchestration.handle_set_option(request)
                                continue
                            if config_id in ("thinking_level", "reasoning_effort", "thought_level"):
                                if route_effort_option(params):
                                    forwarded = json.dumps(request, separators=(",", ":")) + "\n"
                            elif config_id == "model":
                                if model_id in PROXY_MODELS or model_id in ALL_MANAGED_MODELS:
                                    state.select(model_id)
                                    params["value"] = CONFIG_PLACEHOLDER_MODEL
                                    forwarded = json.dumps(request, separators=(",", ":")) + "\n"
                                elif thinking_level_for(model_id):
                                    state.select(model_id)
                                    params["value"] = CONFIG_PLACEHOLDER_MODEL
                                    forwarded = json.dumps(request, separators=(",", ":")) + "\n"
                                else:
                                    state.select(model_id)
                except Exception:
                    pass
                send_raw_to_child(forwarded)
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                child.stdin.close()
            except Exception:
                pass

    feeder = threading.Thread(target=feed_child, name="acp-stdin", daemon=True)
    feeder.start()
    try:
        for line in child.stdout:
            try:
                message = json.loads(line)
            except Exception:
                emit_raw(line.rstrip("\r\n"))
                continue
            if message.get("id") == internal_auth_id:
                continue
            if orchestration.route_response(message):
                continue
            try:
                result = message.get("result")
                if isinstance(result, dict) and ("sessionId" in result or "configOptions" in result or "models" in result):
                    # session/new and session/set_config_option both carry the model list; the client
                    # takes the last one it sees, so both have to carry the proxy choices.
                    add_proxy_choices(message)
                    if isinstance(result.get("configOptions"), list):
                        result["configOptions"] = orchestration.with_options(result["configOptions"])
                elif message.get("method") == "session/update":
                    orchestration.collect(message)
                    patch_notification(message)
                output = json.dumps(message, separators=(",", ":"))
            except Exception:
                output = line.rstrip("\r\n")
            emit_raw(output)
    finally:
        httpd.shutdown()
        if child.poll() is None:
            child.terminate()
        try:
            child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            child.kill()
    return child.returncode or 0


if __name__ == "__main__":
    raise SystemExit(main())

