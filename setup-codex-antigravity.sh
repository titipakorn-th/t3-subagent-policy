#!/usr/bin/env bash
# dash and other POSIX shells lack `set -o pipefail`; re-exec under bash when started by one.
if [ -z "${BASH_VERSION:-}" ]; then
  command -v bash >/dev/null 2>&1 || { echo "This script requires bash." >&2; exit 1; }
  exec bash "$0" "$@"
fi
set -euo pipefail

T3_USER_HOME="${HOME:?HOME is not set}"
if ! command -v node >/dev/null 2>&1; then
  for node_bin in "${T3_USER_HOME}"/.nvm/versions/node/*/bin; do
    if [[ -x "${node_bin}/node" ]]; then PATH="${node_bin}:${PATH}"; break; fi
  done
  export PATH
fi
LOCAL_LD_LIB="${T3_USER_HOME}/.local/lib/x86_64-linux-gnu"
if [[ -d "$LOCAL_LD_LIB" ]]; then
  export LD_LIBRARY_PATH="${LOCAL_LD_LIB}${LD_LIBRARY_PATH:+:${LD_LIBRARY_PATH}}"
fi
CLIPROXY_CONFIG="${CLIPROXY_CONFIG:-${T3_USER_HOME}/cliproxyapi/config.yaml}"
CLIPROXY_BASE_URL="${CLIPROXY_BASE_URL:-}"
CODEX_BIN="${CODEX_BIN:-$(command -v codex || true)}"
CODEX_HOME_DIR="${CODEX_HOME:-${T3_USER_HOME}/.codex}"
T3_HOME_DIR="${T3_HOME:-${T3_USER_HOME}/.t3}"
AGY_BIN_DIR="${AGY_BIN_DIR:-${T3_USER_HOME}/.local/bin}"
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BUNDLED_SHIM="${SCRIPT_DIR}/patches/acp_clip_proxy_shim.py"
SETUP_MODE=""

for arg in "$@"; do
  case "$arg" in
    --both) SETUP_MODE="both" ;;
    --codex-only|--codex) SETUP_MODE="codex" ;;
    --antigravity-only|--antigravity) SETUP_MODE="antigravity" ;;
    --help|-h)
      echo "Usage: $0 [--both|--codex-only|--antigravity-only]"
      exit 0
      ;;
    *) echo "Unknown option: $arg" >&2; exit 2 ;;
  esac
done

if [[ -z "$SETUP_MODE" ]]; then
  echo "What would you like to set up?"
  echo "  1) Both Codex and Antigravity ACP (default)"
  echo "  2) Codex only"
  echo "  3) Antigravity ACP only"
  printf "Choose [1-3]: " > /dev/tty
  read -r choice < /dev/tty
  case "${choice:-1}" in
    1) SETUP_MODE="both" ;;
    2) SETUP_MODE="codex" ;;
    3) SETUP_MODE="antigravity" ;;
    *) echo "Choose 1, 2, or 3." >&2; exit 2 ;;
  esac
fi

INSTALL_CODEX=0
INSTALL_ANTIGRAVITY=0
case "$SETUP_MODE" in
  both) INSTALL_CODEX=1; INSTALL_ANTIGRAVITY=1 ;;
  codex) INSTALL_CODEX=1 ;;
  antigravity) INSTALL_ANTIGRAVITY=1 ;;
esac

if [[ "$INSTALL_CODEX" = "1" && -z "$CODEX_BIN" ]]; then
  if [[ -x "${T3_USER_HOME}/.local/bin/codex" ]]; then
    CODEX_BIN="${T3_USER_HOME}/.local/bin/codex"
  else
    echo "Codex CLI was not found. Set CODEX_BIN to its executable path." >&2
    exit 1
  fi
fi

python3 - "$CLIPROXY_CONFIG" "$CLIPROXY_BASE_URL" "$CODEX_HOME_DIR" "$T3_HOME_DIR" "$AGY_BIN_DIR" "$CODEX_BIN" "$BUNDLED_SHIM" "$INSTALL_CODEX" "$INSTALL_ANTIGRAVITY" <<'PY'
import datetime
import filecmp
import glob
import getpass
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

config_path, base_override, codex_home, t3_home, agy_bin_dir, codex_bin, bundled_shim, install_codex, install_antigravity = sys.argv[1:]
install_codex = install_codex == "1"
install_antigravity = install_antigravity == "1"
config_path = os.path.abspath(os.path.expanduser(config_path))
codex_home = os.path.abspath(os.path.expanduser(codex_home))
t3_home = os.path.abspath(os.path.expanduser(t3_home))
agy_bin_dir = os.path.abspath(os.path.expanduser(agy_bin_dir))
bundled_shim = os.path.abspath(os.path.expanduser(bundled_shim))

if install_antigravity:
    # Preflight the T3 Antigravity ACP install before changing Codex credentials.
    acp_tools_root = os.path.join(t3_home, "tools", "antigravity-acp")
    active_candidates = glob.glob(os.path.join(acp_tools_root, "*", "active.json"))
    if not active_candidates:
        raise SystemExit("T3 Antigravity ACP is not installed on this machine.")
    system = platform.system().lower()
    machine = platform.machine().lower()
    os_aliases = {"linux": ("linux",), "darwin": ("darwin", "macos"), "windows": ("windows",)}
    arch_aliases = {
        "x86_64": ("x64", "x86_64", "amd64"),
        "amd64": ("x64", "x86_64", "amd64"),
        "aarch64": ("arm64", "aarch64"),
        "arm64": ("arm64", "aarch64"),
    }
    os_prefixes = os_aliases.get(system, (system,))
    arch_names = arch_aliases.get(machine, (machine,))
    matching_active = [
        path for path in active_candidates
        if any(os.path.basename(os.path.dirname(path)).lower().startswith(os_name + "-") for os_name in os_prefixes)
        and any(arch in os.path.basename(os.path.dirname(path)).lower() for arch in arch_names)
    ]
    if len(matching_active) == 1:
        active_path = matching_active[0]
    elif len(active_candidates) == 1:
        active_path = active_candidates[0]
    else:
        raise SystemExit("Could not uniquely locate this machine's T3 Antigravity ACP installation.")
    linux_tools = os.path.dirname(active_path)
    shim_path = os.path.join(t3_home, "tools", "antigravity-cliproxy", "acp_clip_proxy_shim.py")
    with open(active_path, encoding="utf-8") as f:
        release_id = json.load(f).get("releaseId")
    version_dir = os.path.join(linux_tools, "versions", str(release_id))
    server_binary = os.path.join(version_dir, "antigravity")
    native_server = os.path.isfile(server_binary) and os.access(server_binary, os.X_OK)
    if not native_server:
        server_binary = os.path.join(version_dir, "agy_acp_server.par")
        if not os.path.isfile(server_binary):
            installed_servers = glob.glob(os.path.join(linux_tools, "versions", "*", "agy_acp_server.par"))
            if installed_servers:
                server_binary = max(installed_servers, key=os.path.getmtime)
                version_dir = os.path.dirname(server_binary)
            else:
                installed_servers = glob.glob(os.path.join(linux_tools, "versions", "*", "antigravity"))
                installed_servers = [path for path in installed_servers if os.access(path, os.X_OK)]
                if not installed_servers:
                    raise SystemExit("No installed T3 Antigravity ACP server binary was found.")
                server_binary = max(installed_servers, key=os.path.getmtime)
                version_dir = os.path.dirname(server_binary)
                native_server = True
    if not os.path.isfile(shim_path) and not os.path.isfile(bundled_shim):
        raise SystemExit("The bundled patches/acp_clip_proxy_shim.py file is missing.")
    # The legacy .par server needs --uid= on Linux; the native CLI uses `acp` instead.
    server_args = ["--uid="] if system == "linux" and not native_server else []
try:
    import yaml
except ImportError:
    yaml = None

proxy_config = {}
if os.path.isfile(config_path):
    if yaml is None:
        raise SystemExit("PyYAML is required to read CLIProxyAPI config.yaml (pip install pyyaml).")
    with open(config_path, encoding="utf-8") as f:
        proxy_config = yaml.safe_load(f) or {}

api_key = os.environ.get("CLIPROXY_API_KEY", "")
if not api_key:
    api_keys = (proxy_config.get("access") or {}).get("api-keys") or []
    api_key = api_keys[0] if api_keys and isinstance(api_keys[0], str) else ""
if not api_key:
    # A previous run already stored the key; reuse it so the prompt can be skipped without a TTY.
    stored_key_path = os.path.join(t3_home, "userdata", "secrets", "cliproxyapi-api-key")
    if os.path.isfile(stored_key_path):
        with open(stored_key_path, encoding="utf-8") as f:
            api_key = f.read().strip()
if not api_key:
    api_key = getpass.getpass("CLIProxyAPI client API key: ").strip()
if not api_key:
    raise SystemExit("No CLIProxyAPI API key supplied.")

root_url = base_override.strip().rstrip("/") if base_override else input(
    "CLIProxyAPI base URL (without /v1, e.g. https://proxy.example:8317): "
).strip().rstrip("/")
if root_url.endswith("/v1"):
    root_url = root_url[:-3]
parsed_url = urllib.parse.urlsplit(root_url)
if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
    raise SystemExit("CLIPROXY_BASE_URL must be an absolute http(s) URL.")

# Verify the API key without printing it or the response body.
request = urllib.request.Request(
    root_url + "/v1/models",
    headers={"X-Api-Key": api_key},
)
socks_proxy = os.environ.get("CLIPROXY_SOCKS5_PROXY", "")
try:
    if socks_proxy:
        # urllib has no SOCKS support, so check through the shim's own SOCKS5 connector.
        import importlib.util
        import ssl
        spec = importlib.util.spec_from_file_location("acp_clip_proxy_shim", bundled_shim)
        shim_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(shim_module)
        conn = shim_module.upstream_connection(parsed_url, 8, ssl.create_default_context())
        conn.request("GET", parsed_url.path + "/v1/models", headers={"X-Api-Key": api_key})
        response = conn.getresponse()
        if response.status >= 400:
            raise urllib.error.HTTPError(root_url, response.status, response.reason, response.headers, None)
        model_count = len(json.load(response).get("data", []))
        conn.close()
    else:
        with urllib.request.urlopen(request, timeout=8) as response:
            model_data = json.load(response)
            model_count = len(model_data.get("data", []))
except urllib.error.HTTPError as e:
    raise SystemExit("CLIProxyAPI rejected the key or models request (HTTP {}).".format(e.code))
except Exception as e:
    raise SystemExit("Could not reach CLIProxyAPI at {} ({}). Check CLIPROXY_BASE_URL and network access.".format(root_url, type(e).__name__))

stamp = datetime.datetime.now().strftime("%Y%m%dT%H%M%S")
def backup(path):
    backup_path = path + ".bak-" + stamp
    if os.path.isfile(path) and not os.path.exists(backup_path):
        shutil.copy2(path, backup_path)

def atomic_json(path, value, mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".setup-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, indent=2)
            f.write("\n")
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

configure_claude = False
if install_codex:
    # Configure Codex without changing unrelated settings.
    os.makedirs(codex_home, exist_ok=True)
    codex_config_path = os.path.join(codex_home, "config.toml")
    backup(codex_config_path)
    try:
        with open(codex_config_path, encoding="utf-8") as f:
            toml_text = f.read()
    except FileNotFoundError:
        toml_text = ""

    section = "\n".join([
        "[model_providers.cliproxy]",
        'name = "CLIProxyAPI"',
        "base_url = " + json.dumps(root_url + "/v1"),
        'wire_api = "responses"',
        'http_headers = { "X-Api-Key" = ' + json.dumps(api_key) + " }",
        "requires_openai_auth = true",
    ]) + "\n"
    section_pattern = re.compile(r"(?ms)^\[model_providers\.cliproxy\][ \t]*\n.*?(?=^\[|\Z)")
    if section_pattern.search(toml_text):
        toml_text = section_pattern.sub(section, toml_text, count=1)
    else:
        toml_text = toml_text.rstrip() + ("\n\n" if toml_text.strip() else "") + section

    # Build from Codex's metadata, but expose only model IDs this proxy serves as GPT models.
    catalog_path = os.path.join(codex_home, "cliproxy-models.json")
    without_catalog = re.sub(r"(?m)^model_catalog_json\s*=.*\n?", "", toml_text)
    catalog_home = tempfile.mkdtemp(prefix=".cliproxy-codex-", dir=os.path.dirname(codex_home))
    try:
        os.makedirs(catalog_home, exist_ok=True)
        with open(os.path.join(catalog_home, "config.toml"), "w", encoding="utf-8") as f:
            f.write(without_catalog)
        source_auth = os.path.join(codex_home, "auth.json")
        if os.path.isfile(source_auth):
            shutil.copy2(source_auth, os.path.join(catalog_home, "auth.json"))
            os.chmod(os.path.join(catalog_home, "auth.json"), 0o600)
        catalog_env = os.environ.copy()
        catalog_env["CODEX_HOME"] = catalog_home
        if not os.path.isfile(os.path.join(catalog_home, "auth.json")):
            catalog_login = subprocess.run(
                [codex_bin, "login", "--with-api-key"], input=api_key + "\n",
                text=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=catalog_env,
            )
            if catalog_login.returncode != 0:
                raise SystemExit("Codex could not authenticate the temporary model catalog lookup.")
        catalog_result = subprocess.run(
            [codex_bin, "debug", "models"], capture_output=True, text=True, env=catalog_env
        )
        if catalog_result.returncode != 0:
            raise SystemExit("Could not read Codex model metadata for the CLIProxy catalog.")
        catalog = json.loads(catalog_result.stdout)
        catalog["models"] = [
            model for model in catalog.get("models", [])
            if isinstance(model.get("slug"), str)
            and model["slug"].startswith("gpt-")
            and not model["slug"].startswith("gpt-image-")
        ]
        # Supplement catalog with newer GPT-6.2 models supported upstream
        existing_slugs = {m.get("slug") for m in catalog["models"]}
        astra_template = next((m for m in catalog["models"] if m.get("slug") == "gpt-6-astra"), None)
        sol_template = next((m for m in catalog["models"] if m.get("slug") == "gpt-6.1-sol"), None)
        supplements = []
        if astra_template and "gpt-6.2-astra" not in existing_slugs:
            m = copy.deepcopy(astra_template)
            m["slug"] = "gpt-6.2-astra"
            m["display_name"] = "GPT-6.2-Astra"
            m["description"] = "Frontier intelligence for the most demanding work (GPT-6.2)."
            supplements.append(m)
        if sol_template and "gpt-6.2-sol" not in existing_slugs:
            m = copy.deepcopy(sol_template)
            m["slug"] = "gpt-6.2-sol"
            m["display_name"] = "GPT-6.2-Sol"
            m["description"] = "High performance and efficiency frontier model (GPT-6.2)."
            supplements.append(m)
        if supplements:
            catalog["models"] = supplements + catalog["models"]
        if not catalog["models"] or not any(m["slug"] == "gpt-6-luna" for m in catalog["models"]):
            raise SystemExit("Codex catalog did not contain the configured GPT model.")
        atomic_json(catalog_path, catalog, 0o600)
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        raise SystemExit("Codex returned an invalid model catalog ({}).".format(type(e).__name__))
    finally:
        shutil.rmtree(catalog_home, ignore_errors=True)
    toml_text = without_catalog

    parts = re.split(r"(?m)(?=^\[)", toml_text, maxsplit=1)
    top = parts[0]
    rest = parts[1] if len(parts) > 1 else ""
    model_provider_line = 'model_provider = "cliproxy"'
    if re.search(r"(?m)^model_provider\s*=", top):
        top = re.sub(r"(?m)^model_provider\s*=.*$", model_provider_line, top, count=1)
    else:
        top = top.rstrip() + ("\n" if top.strip() else "") + model_provider_line + "\n"
    catalog_line = "model_catalog_json = " + json.dumps(catalog_path)
    top = top.rstrip() + "\n" + catalog_line + "\n"
    with open(codex_config_path, "w", encoding="utf-8") as f:
        f.write((top + rest).rstrip() + "\n")
    os.chmod(codex_config_path, 0o600)

    auth_path = os.path.join(codex_home, "auth.json")
    backup(auth_path)
    env = os.environ.copy()
    env["CODEX_HOME"] = codex_home
    login = subprocess.run(
        [codex_bin, "login", "--with-api-key"],
        input=api_key + "\n",
        text=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    if login.returncode != 0:
        raise SystemExit("Codex CLIProxy login failed; restore the auth.json backup if needed.")
    if os.path.isfile(auth_path):
        os.chmod(auth_path, 0o600)
    # Claude's gateway discovery sees the merged proxy list; allow only real Claude IDs.
    claude_settings_path = os.path.join(os.path.expanduser("~"), ".claude", "settings.json")
    if os.path.isfile(claude_settings_path):
        with open(claude_settings_path, encoding="utf-8") as f:
            claude_settings = json.load(f)
        claude_env = claude_settings.get("env", {})
        if isinstance(claude_env, dict) and claude_env.get("ANTHROPIC_BASE_URL", "").rstrip("/") == root_url:
            claude_models = sorted({
                model.get("id") for model in model_data.get("data", [])
                if isinstance(model, dict) and isinstance(model.get("id"), str)
                and model["id"].startswith("claude-")
            })
            if not claude_models:
                raise SystemExit("CLIProxyAPI returned no Claude models; refusing to replace Claude's allowlist.")
            backup(claude_settings_path)
            claude_env["CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY"] = "0"
            claude_settings["availableModels"] = claude_models
            claude_settings["enforceAvailableModels"] = True
            claude_settings["modelPicker"] = {
                "replaceBuiltInOptions": True,
                "options": [{"model": model} for model in claude_models],
            }
            atomic_json(claude_settings_path, claude_settings, 0o600)
            configure_claude = True
            claude_model_ids = set(claude_models)
            claude_cache_path = os.path.join(t3_home, "caches", "claudeAgent.json")
            if os.path.isfile(claude_cache_path):
                backup(claude_cache_path)
                with open(claude_cache_path, encoding="utf-8") as f:
                    claude_cache = json.load(f)
                claude_cache["models"] = [m for m in claude_cache.get("models", []) if m.get("slug") in claude_model_ids]
                claude_cache["checkedAt"] = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
                atomic_json(claude_cache_path, claude_cache)
            manifest_path = os.path.join(t3_home, "userdata", "model-manifest.json")
            if os.path.isfile(manifest_path):
                backup(manifest_path)
                with open(manifest_path, encoding="utf-8") as f:
                    manifest = json.load(f)
                provider = manifest.get("manifest", {}).get("providers", {}).get("claudeAgent")
                if isinstance(provider, dict):
                    provider["models"] = [m for m in provider.get("models", []) if m.get("slug") in claude_model_ids]
                    manifest["fetchedAtMs"] = int(datetime.datetime.now().timestamp() * 1000)
                    atomic_json(manifest_path, manifest)
if install_antigravity:
    # The ACP shim reads this private file and passes the key to its Antigravity child.
    secret_dir = os.path.join(t3_home, "userdata", "secrets")
    os.makedirs(secret_dir, mode=0o700, exist_ok=True)
    os.chmod(secret_dir, 0o700)
    secret_path = os.path.join(secret_dir, "cliproxyapi-api-key")
    fd, tmp = tempfile.mkstemp(prefix=".proxy-key-", dir=secret_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(api_key + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, secret_path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

    # Reuse the T3 Antigravity ACP binary and refresh the shim when its bundled copy changed.
    if not os.path.isfile(shim_path) or not filecmp.cmp(shim_path, bundled_shim, shallow=False):
        backup(shim_path)
        os.makedirs(os.path.dirname(shim_path), exist_ok=True)
        shutil.copy2(bundled_shim, shim_path)
        os.chmod(shim_path, 0o755)
    wrapper_path = os.path.join(t3_home, "tools", "antigravity-cliproxy", "antigravity-cliproxy-acp.sh")
    os.makedirs(os.path.dirname(wrapper_path), exist_ok=True)
    backup(wrapper_path)
    # T3's ACP probe never calls authenticate, so the agent must pick its auth method up from settings.
    gemini_home = os.path.join(t3_home, "tools", "antigravity-cliproxy", "gemini-home")
    wrapper = """#!/usr/bin/env bash
    set -euo pipefail
    if [ -f /etc/ssl/certs/ca-certificates.crt ]; then
      export SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
    fi
    export PATH={agy_bin_dir}:"$PATH"
    export CLIPROXY_API_KEY="$(cat {secret_path})"
    export CLIPROXY_CONFIG_PATH={config_path}
    export CLIPROXY_HUB_URL={root_url}{socks_export}
    GEMINI_HOME_DIR={gemini_home}
    unset GEMINI_API_KEY
    mkdir -p "$GEMINI_HOME_DIR/antigravity-acp"
    printf '%s' {auth_settings} > "$GEMINI_HOME_DIR/antigravity-acp/settings.json"
    T3_TOOL_ROOT={linux_tools}
    RELEASE_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["releaseId"])' "$T3_TOOL_ROOT/active.json")"
    VERSION_DIR="$T3_TOOL_ROOT/versions/$RELEASE_ID"
    SERVER_BINARY="$VERSION_DIR/antigravity"
    SERVER_SUBCOMMAND=(acp --app-data-dir . --cli_dir_name antigravity-acp)
    if [ ! -x "$SERVER_BINARY" ]; then
      SERVER_BINARY="$VERSION_DIR/agy_acp_server.par"
      SERVER_SUBCOMMAND=()
    fi
    if [ ! -x "$SERVER_BINARY" ]; then
      SERVER_BINARY=""
      for candidate in "$T3_TOOL_ROOT"/versions/*/agy_acp_server.par; do
        [ -x "$candidate" ] || continue
        if [ -z "$SERVER_BINARY" ] || [ "$candidate" -nt "$SERVER_BINARY" ]; then
          SERVER_BINARY="$candidate"
        fi
      done
      if [ -z "$SERVER_BINARY" ]; then
        SERVER_BINARY="$VERSION_DIR/antigravity"
        SERVER_SUBCOMMAND=(acp --app-data-dir . --cli_dir_name antigravity-acp)
        if [ ! -x "$SERVER_BINARY" ]; then
          SERVER_BINARY=""
          for candidate in "$T3_TOOL_ROOT"/versions/*/antigravity; do
            [ -x "$candidate" ] || continue
            if [ -z "$SERVER_BINARY" ] || [ "$candidate" -nt "$SERVER_BINARY" ]; then
              SERVER_BINARY="$candidate"
            fi
          done
          if [ -n "$SERVER_BINARY" ]; then VERSION_DIR="$(dirname "$SERVER_BINARY")"; fi
        fi
      else
        VERSION_DIR="$(dirname "$SERVER_BINARY")"
      fi
    fi
    if [ ! -x "$SERVER_BINARY" ]; then
      echo "no installed Antigravity ACP server found under $T3_TOOL_ROOT/versions" >&2
      exit 127
    fi
    if [ "${{SERVER_BINARY##*/}}" = "antigravity" ]; then
      unset GEMINI_HOME
      cd "$GEMINI_HOME_DIR"
    else
      export GEMINI_HOME="$GEMINI_HOME_DIR"
      SERVER_SUBCOMMAND=()
    fi
    KEEP_UID={keep_uid}
    NATIVE_SERVER=0
    if [ "${{SERVER_BINARY##*/}}" = "antigravity" ]; then KEEP_UID=0; NATIVE_SERVER=1; fi
    ARGS=()
    for arg in "$@"; do
      case "$arg" in
        -uid) if [ "$NATIVE_SERVER" = "0" ]; then ARGS+=("$arg"); fi ;;
        --uid=*) if [ "$KEEP_UID" = "1" ]; then ARGS+=("$arg"); fi ;;
        *) ARGS+=("$arg") ;;
      esac
    done
    exec python3 {shim_path} "$SERVER_BINARY" "${{SERVER_SUBCOMMAND[@]+"${{SERVER_SUBCOMMAND[@]}}"}}" "${{ARGS[@]+"${{ARGS[@]}}"}}"
    """.format(
        agy_bin_dir=shlex.quote(agy_bin_dir),
        secret_path=shlex.quote(secret_path),
        config_path=shlex.quote(config_path),
        root_url=shlex.quote(root_url),
        socks_export="\n    export CLIPROXY_SOCKS5_PROXY=" + shlex.quote(socks_proxy) if socks_proxy else "",
        gemini_home=shlex.quote(gemini_home),
        auth_settings=shlex.quote(json.dumps({"auth": {"type": "gemini-api-key"}})),
        keep_uid="1" if system == "linux" else "0",
        linux_tools=shlex.quote(linux_tools),
        shim_path=shlex.quote(shim_path),
    )
    with open(wrapper_path, "w", encoding="utf-8") as f:
        f.write(wrapper)
    os.chmod(wrapper_path, 0o755)

    # Keep the known-outdated Gemini choices out of local catalogs; the shim filters future ACP refreshes.
    def obsolete_model(value):
        if not isinstance(value, str):
            return False
        value = value.lower()
        return value in ("gemini-4-argon", "gpt-oss-120b-medium") or value.startswith("gemini-3.1-pro") or (
            value.startswith("gemini-") and "flash" in value and not value.startswith("gemini-3.8-flash")
        )
    manifest_path = os.path.join(t3_home, "userdata", "model-manifest.json")
    if os.path.isfile(manifest_path):
        backup(manifest_path)
        with open(manifest_path, encoding="utf-8") as f:
            manifest = json.load(f)
        root = manifest.get("manifest", {})
        current = root.get("currentModels", {}).get("antigravity", [])
        root.get("currentModels", {}).get("antigravity", [])[:] = [x for x in current if not obsolete_model(x)]
        provider = root.get("providers", {}).get("antigravity", {})
        models = provider.get("models", [])
        provider["models"] = [x for x in models if not obsolete_model(x.get("slug"))]
        manifest["fetchedAtMs"] = int(datetime.datetime.now().timestamp() * 1000)
        atomic_json(manifest_path, manifest)
    for cache_name in ("antigravity.json", "acpRegistry_antigravity_clip.json"):
        cache_path = os.path.join(t3_home, "caches", cache_name)
        if not os.path.isfile(cache_path):
            continue
        backup(cache_path)
        with open(cache_path, encoding="utf-8") as f:
            cache = json.load(f)
        cache["models"] = [m for m in cache.get("models", []) if not obsolete_model(m.get("slug"))]
        if cache_name == "acpRegistry_antigravity_clip.json":
            base_names = {
                "gemini-4-neon": ("Gemini 4 Neon", ("low", "medium", "high", "xhigh")),
                "gemini-4-hydrogen": ("Gemini 4 Hydrogen", ("low", "medium", "high", "xhigh")),
                "gemini-4-carbon": ("Gemini 4 Carbon", ("low", "medium", "high")),
                "gemini-pro-orchestrator-g1-pro": ("Orchestrator (Neon)", ("low", "medium", "high", "xhigh")),
                "gemini-pro-orchestrator-neon": ("Orchestrator (Neon)", ("low", "medium", "high", "xhigh")),
                "gemini-pro-orchestrator-argon": ("Orchestrator (Neon)", ("low", "medium", "high", "xhigh")),
                "gemini-pro-orchestrator": ("Orchestrator (Neon)", ("low", "medium", "high", "xhigh")),
                "claude-opus-5-5": ("Claude Opus 5.5", ("low", "medium", "high")),
                "claude-sonnet-5-5": ("Claude Sonnet 5.5", ("low", "medium", "high")),
            }
            models_by_slug = {}
            for model in cache["models"]:
                slug = model.get("slug")
                base = slug if slug in base_names else next((name for name, (_display, levels) in base_names.items()
                             if slug in {name + "-" + level for level in levels}), None)
                if base:
                    model = dict(model)
                    model["slug"] = base
                    model["name"] = base_names[base][0]
                existing = models_by_slug.setdefault(model.get("slug"), model)
                existing["isDefault"] = existing.get("isDefault", False) or model.get("isDefault", False)
            cache["models"] = list(models_by_slug.values())
        cache["checkedAt"] = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
        atomic_json(cache_path, cache)
if install_codex or install_antigravity:
    settings_path = os.path.join(t3_home, "userdata", "settings.json")
    if os.path.isfile(settings_path):
        backup(settings_path)
        with open(settings_path, encoding="utf-8") as f:
            settings = json.load(f)
        instances = settings.setdefault("providerInstances", {})
        if install_codex:
            codex_instance = instances.get("codex")
            if isinstance(codex_instance, dict):
                codex_instance.setdefault("config", {})["homePath"] = codex_home
        if configure_claude:
            claude_instance = instances.setdefault("claudeAgent", {})
            claude_instance.update({"driver": "claudeAgent", "enabled": True})
        if install_antigravity:
            provider_id = "acpRegistry_antigravity_clip"
            instance = instances.setdefault(provider_id, {})
            instance.update({
                "driver": "acpRegistry",
                "displayName": "Antigravity via CLIProxyAPI",
                "accentColor": "#4285f4",
                "enabled": True,
            })
            instance.setdefault("config", {}).update({
                "source": "local",
                "commandPath": wrapper_path,
                "commandArgs": server_args,
            })
        atomic_json(settings_path, settings, 0o600)

if install_codex:
    print("Codex configured for CLIProxyAPI with X-Api-Key and CLI login.")
if install_antigravity:
    print("Antigravity via CLIProxyAPI ACP provider configured in T3.")
print("CLIProxyAPI endpoint verified; model count: {}.".format(model_count))
print("Backups use suffix .bak-{}; API keys were not printed.".format(stamp))
print("Restart T3 to reload provider settings.")
PY
