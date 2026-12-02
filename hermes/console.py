"""Pterodactyl runtime for Hermes Agent.

1. Settings sync between the panel's startup variables and Hermes (config.yaml / .env in $HERMES_HOME), both ways:
   at start, whichever side changed since the last sync wins (the panel if both did); while running, a change made in
   Hermes (`hermes config set`, `hermes auth`, editing the files) is pushed to the panel, and with a Panel API Key the
   panel is polled so a variable changed there reaches Hermes without a restart.
2. The gateway (messaging platforms, cron, the OpenAI-compatible API server) runs only when HERMES_GATEWAY=1.
3. Console chat: every line typed in the panel console is a message to Hermes. With the gateway it goes through the
   API server (/v1/responses, a named conversation); without it, through `hermes chat` (a named CLI session).
   Console commands: /new, /stop, /help, !<command> (runs a command in the container, e.g. !hermes doctor).

Usage: console.py [hermes]            normal run (the egg's startup command is `hermes`)
       console.py <command...>        run that command instead of the gateway, console chat through `hermes chat`
"""

import hashlib
import json
import os
import queue
import secrets
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

CONTAINER = "/home/container"
HERMES_HOME = os.environ.get("HERMES_HOME", f"{CONTAINER}/.hermes")
CONFIG = os.path.join(HERMES_HOME, "config.yaml")
ENV_FILE = os.path.join(HERMES_HOME, ".env")
STATE_FILE = os.path.join(HERMES_HOME, ".pterodactyl_sync.json")
CONV_FILE = os.path.join(HERMES_HOME, ".console_conversation")
PORT = os.environ.get("API_SERVER_PORT", "8642")
API = f"http://127.0.0.1:{PORT}"
GATEWAY_CMD = ["hermes", "gateway", "run", "--replace", "--external-supervisor"]

BOLD, DIM, CYAN, YELLOW, RED, RESET = "\033[1m", "\033[2m", "\033[36m", "\033[33m", "\033[31m", "\033[0m"
out_lock = threading.Lock()


def say(text: str = "", end: str = "\n") -> None:
    with out_lock:
        sys.stdout.write(text + end)
        sys.stdout.flush()


def note(text: str) -> None:
    say(f"{YELLOW}[console]{RESET} {text}")


def truthy(value) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


# ---------------------------------------------------------------------------------------------------------------- files

def env_read() -> dict:
    values = {}
    try:
        with open(ENV_FILE) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip().removeprefix("export ").strip()
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                    value = value[1:-1]
                values[key] = value
    except OSError:
        pass
    return values


def env_write(key: str, value: str) -> None:
    """Set (or, with an empty value, remove) KEY in .env, keeping every other line."""
    try:
        with open(ENV_FILE) as f:
            lines = f.read().splitlines()
    except OSError:
        lines = []
    kept = [ln for ln in lines if not ln.strip().removeprefix("export ").startswith(f"{key}=")]
    if value:
        kept.append(f"{key}={value}")
    old = os.umask(0o077)
    try:
        with open(ENV_FILE, "w") as f:
            f.write("\n".join(kept) + "\n")
    finally:
        os.umask(old)


def config_read() -> dict:
    try:
        from ruamel.yaml import YAML
        with open(CONFIG) as f:
            return YAML(typ="safe").load(f) or {}
    except Exception:
        return {}


def config_get(cfg: dict, dotted: str) -> str:
    node = cfg
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return ""
        node = node[part]
    return "" if node is None or isinstance(node, (dict, list)) else str(node)


def config_set(dotted: str, value: str) -> bool:
    args = ["hermes", "config", "set", dotted, value] if value else ["hermes", "config", "unset", dotted]
    r = subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, cwd=CONTAINER)
    if r.returncode != 0:
        note(f"could not set {dotted}: {r.stderr.decode(errors='replace').strip()[-200:]}")
    return r.returncode == 0


# ----------------------------------------------------------------------------------------------------------------- sync

def key_env_for(provider: str) -> str | None:
    """The .env name Hermes reads the provider's key from; None = config.yaml model.api_key (custom/auto)."""
    p = (provider or "").strip().lower()
    if p in ("", "auto", "custom"):
        return None
    return {"gemini": "GEMINI_API_KEY", "zai": "ZAI_API_KEY", "huggingface": "HF_TOKEN"}.get(
        p, p.replace("-", "_").upper() + "_API_KEY")


class Item:
    def __init__(self, var: str, secret: bool, get, put):
        self.var, self.secret, self.get, self.put = var, secret, get, put


def _cfg_item(var: str, dotted: str) -> Item:
    return Item(var, False, lambda cfg, env: config_get(cfg, dotted), lambda v: config_set(dotted, v))


def _env_item(var: str, name: str, secret: bool = True) -> Item:
    return Item(var, secret, lambda cfg, env: env.get(name, ""), lambda v: (env_write(name, v), True)[1])


def _key_get(cfg: dict, env: dict) -> str:
    name = key_env_for(config_get(cfg, "model.provider"))
    return env.get(name, "") if name else config_get(cfg, "model.api_key")


def _key_put(value: str) -> bool:
    name = key_env_for(config_get(config_read(), "model.provider"))
    if name:
        env_write(name, value)
        return True
    return config_set("model.api_key", value)


ITEMS = [
    _cfg_item("HERMES_PROVIDER", "model.provider"),
    _cfg_item("HERMES_MODEL", "model.default"),
    _cfg_item("HERMES_BASE_URL", "model.base_url"),
    Item("PROVIDER_API_KEY", True, _key_get, _key_put),
    _env_item("API_SERVER_KEY", "API_SERVER_KEY"),
    _env_item("API_SERVER_MODEL_NAME", "API_SERVER_MODEL_NAME", secret=False),
    _env_item("MMCP_TOKEN", "MMCP_TOKEN"),
    _cfg_item("MMCP_URL", "mcp_servers.mmcp.url"),
]


class Panel:
    """The panel's client API for this server's startup variables (needs PANEL_URL + PANEL_API_KEY)."""

    def __init__(self) -> None:
        self.url = os.environ.get("PANEL_URL", "").rstrip("/")
        self.key = os.environ.get("PANEL_API_KEY", "")
        self.server = os.environ.get("P_SERVER_UUID", "")
        self.warned: set[str] = set()

    @property
    def enabled(self) -> bool:
        return bool(self.url and self.key and self.server)

    def _call(self, method: str, path: str, body: dict | None = None) -> dict | None:
        req = urllib.request.Request(
            f"{self.url}/api/client/servers/{self.server}{path}", method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {self.key}", "Accept": "application/json",
                     "Content-Type": "application/json", "User-Agent": "hermes-pterodactyl"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            note(f"panel API {method} {path}: HTTP {e.code} {detail}")
        except (urllib.error.URLError, OSError, ValueError) as e:
            note(f"panel API {method} {path}: {e}")
        return None

    def put(self, var: str, value: str) -> bool:
        if not self.enabled:
            if var not in self.warned:
                self.warned.add(var)
                note(f"{var} changed in Hermes; set Panel URL and Panel API Key to sync it back to the panel")
            return False
        return self._call("PUT", "/startup/variable", {"key": var, "value": value}) is not None

    def variables(self) -> dict | None:
        data = self._call("GET", "/startup") if self.enabled else None
        if data is None:
            return None
        out = {}
        for entry in data.get("data", []):
            attrs = entry.get("attributes", entry)
            name = attrs.get("env_variable")
            if name:
                value = attrs.get("server_value")
                out[name] = "" if value is None else str(value)
        return out


class Sync:
    def __init__(self, panel: Panel) -> None:
        self.panel = panel
        self.lock = threading.Lock()
        try:
            with open(STATE_FILE) as f:
                self.state: dict = json.load(f)
        except (OSError, ValueError):
            self.state = {}
        self.mtimes = self._mtimes()

    def _save(self) -> None:
        old = os.umask(0o077)
        try:
            with open(STATE_FILE, "w") as f:
                json.dump(self.state, f, indent=1)
        except OSError:
            pass
        finally:
            os.umask(old)

    @staticmethod
    def _mtimes() -> tuple:
        out = []
        for p in (CONFIG, ENV_FILE):
            try:
                out.append(os.stat(p).st_mtime_ns)
            except OSError:
                out.append(0)
        return tuple(out)

    @staticmethod
    def _show(item: Item, value: str) -> str:
        return "(set)" if item.secret and value else (value or "(empty)")

    def startup(self, panel_values: dict) -> None:
        """Three-way merge against the last synced value. Empty values never clear the other side."""
        with self.lock:
            for item in ITEMS:
                cfg, env = config_read(), env_read()
                p, h, s = panel_values.get(item.var, ""), item.get(cfg, env), self.state.get(item.var)
                if item.var == "MMCP_URL" and not (panel_values.get("MMCP_TOKEN") or env.get("MMCP_TOKEN")):
                    if p or h:
                        note("MMCP_URL is set but MMCP_TOKEN is empty: leaving the mmcp MCP server out")
                    continue
                if p == h:
                    self.state[item.var] = digest(p)
                    continue
                panel_changed = s is None or digest(p) != s
                if p and (panel_changed or not h):
                    if item.put(p):
                        note(f"{item.var} -> Hermes: {self._show(item, p)}")
                        self.state[item.var] = digest(p)
                elif h:
                    if self.panel.put(item.var, h):
                        note(f"{item.var} -> panel: {self._show(item, h)}")
                        self.state[item.var] = digest(h)
            cfg = config_read()
            if config_get(cfg, "mcp_servers.mmcp.url") and not config_get(cfg, "mcp_servers.mmcp.headers.Authorization"):
                config_set("mcp_servers.mmcp.headers.Authorization", "Bearer ${MMCP_TOKEN}")
            self._save()
            self.mtimes = self._mtimes()

    def ensure_api_key(self) -> str:
        key = env_read().get("API_SERVER_KEY", "")
        if len(key) >= 16:
            return key
        key = secrets.token_hex(32)
        with self.lock:
            env_write("API_SERVER_KEY", key)
            note("generated an API Server Key (the gateway's API server needs one)")
            if self.panel.put("API_SERVER_KEY", key):
                self.state["API_SERVER_KEY"] = digest(key)
                self._save()
            self.mtimes = self._mtimes()
        return key

    def hermes_changed(self) -> None:
        """config.yaml or .env changed: push what differs from the last sync to the panel."""
        with self.lock:
            now = self._mtimes()
            if now == self.mtimes:
                return
            self.mtimes = now
            cfg, env = config_read(), env_read()
            for item in ITEMS:
                h = item.get(cfg, env)
                if h and digest(h) != self.state.get(item.var) and self.panel.put(item.var, h):
                    note(f"{item.var} -> panel: {self._show(item, h)}")
                    self.state[item.var] = digest(h)
            self._save()

    def panel_changed(self) -> None:
        """Poll the panel: apply variables changed there since the last sync."""
        values = self.panel.variables()
        if values is None:
            return
        with self.lock:
            cfg, env = config_read(), env_read()
            restart = False
            for item in ITEMS:
                p = values.get(item.var, "")
                if not p or digest(p) == self.state.get(item.var) or p == item.get(cfg, env):
                    if p:
                        self.state[item.var] = digest(p)
                    continue
                if item.put(p):
                    note(f"{item.var} -> Hermes: {self._show(item, p)}")
                    self.state[item.var] = digest(p)
                    restart = restart or item.var.startswith(("API_SERVER", "MMCP"))
                cfg, env = config_read(), env_read()
            if restart:
                note("restart the server for the gateway to use the new API server / MMCP settings")
            self._save()
            self.mtimes = self._mtimes()

    def watch(self, stop: threading.Event) -> None:
        last_poll = 0.0
        while not stop.wait(3):
            try:
                self.hermes_changed()
                if self.panel.enabled and time.monotonic() - last_poll >= 15:
                    last_poll = time.monotonic()
                    self.panel_changed()
            except Exception as e:  # never let the watcher take the console down
                note(f"sync: {e}")


# ----------------------------------------------------------------------------------------------------------------- chat

def conversation(new: bool = False) -> str:
    if not new:
        try:
            with open(CONV_FILE) as f:
                name = f.read().strip()
                if name:
                    return name
        except OSError:
            pass
    name = time.strftime("console-%Y%m%d-%H%M%S")
    try:
        with open(CONV_FILE, "w") as f:
            f.write(name + "\n")
    except OSError:
        pass
    return name


class Chat:
    def __init__(self, api_key: str | None) -> None:
        self.api_key = api_key  # None = no API server: use `hermes chat`
        self.conv = conversation()
        self.current = None  # open HTTP response or CLI process, so /stop can end it

    def stop(self) -> None:
        cur = self.current
        try:
            if isinstance(cur, subprocess.Popen):
                cur.send_signal(signal.SIGINT)
            elif cur is not None:
                cur.close()
        except Exception:
            pass

    def send(self, text: str) -> None:
        say(f"{BOLD}{CYAN}hermes>{RESET} ", end="")
        if self.api_key:
            self._send_api(text)
        else:
            self._send_cli(text)
        say("")

    def _send_api(self, text: str) -> None:
        model = env_read().get("API_SERVER_MODEL_NAME") or os.environ.get("API_SERVER_MODEL_NAME", "hermes-agent")
        body = json.dumps({"model": model, "input": text, "conversation": self.conv,
                           "store": True, "stream": True}).encode()
        req = urllib.request.Request(f"{API}/v1/responses", data=body, method="POST", headers={
            "Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json",
            "Accept": "text/event-stream"})
        try:
            r = urllib.request.urlopen(req, timeout=900)
        except urllib.error.HTTPError as e:
            say(f"{RED}HTTP {e.code}: {e.read().decode(errors='replace')[:500]}{RESET}", end="")
            return
        except (urllib.error.URLError, OSError) as e:
            say(f"{RED}{e}{RESET}", end="")
            return
        self.current, wrote, event = r, False, ""
        try:
            for raw in r:
                line = raw.decode(errors="replace").rstrip("\r\n")
                if not line or line.startswith(":"):
                    continue
                if line.startswith("event:"):
                    event = line[6:].strip()
                    continue
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    ev = json.loads(data)
                except ValueError:
                    continue
                kind = ev.get("type") or event
                if kind == "response.output_text.delta":
                    say(ev.get("delta", ""), end="")
                    wrote = True
                elif kind == "response.output_item.added" and (ev.get("item") or {}).get("type") == "function_call":
                    say(f"{chr(10) if wrote else ''}{DIM}  [tool] {ev['item'].get('name', '?')}{RESET}")
                    wrote = False
                elif kind in ("response.failed", "error"):
                    err = (ev.get("response") or {}).get("error") or ev.get("error") or ev
                    say(f"\n{RED}error: {json.dumps(err)[:500]}{RESET}", end="")
                elif kind == "response.completed":
                    break
        except (OSError, ValueError, AttributeError):
            pass  # /stop closed the stream, or the gateway went away
        finally:
            self.current = None
            try:
                r.close()
            except Exception:
                pass

    def _send_cli(self, text: str) -> None:
        cmd = ["hermes", "chat", "--continue", self.conv, "--create-if-missing", "--query-file", "-",
               "--format", "stream-json"]
        try:
            p = subprocess.Popen(cmd, cwd=CONTAINER, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE)
        except OSError as e:
            say(f"{RED}{e}{RESET}", end="")
            return
        self.current = p
        errors: list[str] = []
        threading.Thread(target=lambda: errors.extend(
            ln.decode(errors="replace").rstrip() for ln in p.stderr), daemon=True).start()
        try:
            p.stdin.write(text.encode())
            p.stdin.close()
        except OSError:
            pass
        wrote, failed = False, False
        for raw in p.stdout:
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            kind = ev.get("type")
            if kind == "text":
                say(ev.get("text", ""), end="")
                wrote = True
            elif kind == "tool_use":
                say(f"{chr(10) if wrote else ''}{DIM}  [tool] {ev.get('name', '?')}{RESET}")
                wrote = False
            elif kind == "result":
                if ev.get("error"):
                    failed = True
                    say(f"\n{RED}error: {str(ev['error'])[:500]}{RESET}", end="")
                elif not wrote and ev.get("text"):
                    say(ev["text"], end="")
        code = p.wait()
        self.current = None
        if code not in (0, 130) and not failed:
            tail = [ln for ln in errors if ln and "out of sync" not in ln][-5:]
            say(f"\n{RED}hermes chat exited {code}{(': ' + ' | '.join(tail)) if tail else ''}{RESET}", end="")


def run_command(cmd: str, timeout: int = 600) -> None:
    """!<command>: run a shell command in the container (no stdin) and stream its output."""
    if not cmd:
        return
    say(f"{BOLD}${RESET} {cmd}")
    try:
        p = subprocess.Popen(["bash", "-c", cmd], cwd=CONTAINER, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError as e:
        note(f"could not run: {e}")
        return
    timer = threading.Timer(timeout, p.kill)
    timer.start()
    try:
        for raw in p.stdout:
            say(raw.decode(errors="replace").rstrip("\n"))
        code = p.wait()
    finally:
        timer.cancel()
    if code:
        note(f"exit code {code}")


def wait_ready(child: subprocess.Popen) -> bool:
    while child.poll() is None:
        try:
            with urllib.request.urlopen(f"{API}/health", timeout=3) as r:
                if r.status == 200:
                    return True
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(1)
    return False


# ----------------------------------------------------------------------------------------------------------------- main

def main() -> int:
    args = sys.argv[1:]
    normal = args in ([], ["hermes"])
    gateway_on = normal and truthy(os.environ.get("HERMES_GATEWAY", "0"))

    # The panel sends whole lines: don't echo them back through the TTY, we print our own "you>" line.
    if sys.stdin.isatty():
        try:
            import termios
            attrs = termios.tcgetattr(sys.stdin)
            attrs[3] &= ~termios.ECHO
            termios.tcsetattr(sys.stdin, termios.TCSANOW, attrs)
        except Exception:
            pass

    panel = Panel()
    sync = Sync(panel)
    panel_values = {item.var: os.environ.get(item.var, "") for item in ITEMS}
    sync.startup(panel_values)

    api_key = sync.ensure_api_key() if gateway_on else None
    if gateway_on:
        os.environ["API_SERVER_KEY"] = api_key  # .env holds the same value; Hermes loads it with override

    child = None
    stopping = threading.Event()

    def on_signal(signum, _frame):
        stopping.set()
        if child is not None and child.poll() is None:
            try:
                child.send_signal(signal.SIGINT if signum == signal.SIGINT else signal.SIGTERM)
            except ProcessLookupError:
                pass

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)

    if gateway_on:
        child = subprocess.Popen(GATEWAY_CMD, cwd=CONTAINER)
        if not wait_ready(child):
            return child.wait()
    elif not normal:
        child = subprocess.Popen(args, cwd=CONTAINER)

    threading.Thread(target=sync.watch, args=(stopping,), daemon=True).start()

    chat_on = truthy(os.environ.get("CONSOLE_CHAT", "1"))
    mode = "gateway + API server on :" + PORT if gateway_on else ("custom command" if child else "gateway off")
    if not chat_on:
        note(f"Hermes ready ({mode}; console chat off).")
    else:
        note(f"Hermes ready ({mode}). Type a message to chat (conversation {conversation()}). "
             "/new, /stop, /help, !<command>")

    chat = Chat(api_key if gateway_on else None)
    lines: "queue.Queue[str | None]" = queue.Queue()

    def reader() -> None:
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            if line == "/stop":
                chat.stop()
                note("stopped the current reply")
                continue
            lines.put(line)
        lines.put(None)

    if chat_on:
        threading.Thread(target=reader, daemon=True).start()

    while not stopping.is_set() and (child is None or child.poll() is None):
        try:
            line = lines.get(timeout=1)
        except queue.Empty:
            continue
        if line is None:  # stdin closed: keep running until stopped
            lines = queue.Queue()
            continue
        if line in ("/help", "help", "?"):
            note("Type to chat with Hermes. /new starts a new conversation, /stop abandons the reply in progress, "
                 "!<command> runs a command in the container (e.g. !hermes doctor, !hermes config set model.default <id>), "
                 "the panel's Stop button stops the server.")
        elif line == "/new":
            chat.conv = conversation(new=True)
            note(f"new conversation {chat.conv}")
        elif line.startswith("!"):
            run_command(line[1:].strip())
            sync.hermes_changed()  # e.g. !hermes config set model.default ...: push right away
        else:
            say(f"{BOLD}you>{RESET} {line}")
            chat.send(line)

    chat.stop()
    if child is None:
        return 0
    while True:
        try:
            return child.wait()
        except KeyboardInterrupt:
            continue


if __name__ == "__main__":
    sys.exit(main())
