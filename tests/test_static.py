"""F1: static guarantees that only gateway.py can reach the network, and secrets never come from env vars."""
import ast
from pathlib import Path

PKG = Path(__file__).resolve().parent.parent / "dmr"

NETWORK_MODULES = {"httpx", "requests", "urllib3", "aiohttp", "socket", "ssl", "http", "ftplib", "smtplib",
                   "telnetlib", "xmlrpc", "websocket", "websockets", "pycurl", "subprocess", "asyncio"}
NETWORK_SUBMODULES = {"urllib.request"}


def imports(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                yield a.name, node
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            yield node.module, node
            for a in node.names:
                yield f"{node.module}.{a.name}", node


def type_checking_only(tree, target):
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and getattr(node.test, "id", None) == "TYPE_CHECKING":
            if any(target is n for n in ast.walk(node)):
                return True
    return False


def test_only_gateway_imports_network_libraries():
    offenders = []
    for f in PKG.glob("*.py"):
        if f.name == "gateway.py":
            continue
        tree = ast.parse(f.read_text(encoding="utf-8"))
        for name, node in imports(tree):
            if f.name == "control.py" and name == "subprocess":  # starts the bot itself; no network
                continue
            if (name.split(".")[0] in NETWORK_MODULES or name in NETWORK_SUBMODULES) \
                    and not type_checking_only(tree, node):
                offenders.append(f"{f.name}: {name}")
    assert offenders == []


def test_only_control_starts_processes():
    for f in PKG.glob("*.py"):
        src = f.read_text(encoding="utf-8")
        if f.name != "control.py":
            for bad in ("Popen", "os.system", "os.spawn", "os.startfile", "os.kill", "TerminateProcess"):
                assert bad not in src, f"{f.name} uses {bad}"


def test_mcp_bridge_cannot_reach_keys_or_network():
    """Import the MCP server in a clean interpreter and list every project module it pulls in."""
    import subprocess
    import sys

    code = ("import sys, dmr.mcp_server; "
            "print(','.join(sorted(m for m in sys.modules if m.startswith(('dmr', 'httpx', 'nacl')))))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                         cwd=str(PKG.parent)).stdout.strip().split(",")
    assert set(out) <= {"dmr", "dmr.mcp_server", "dmr.control", "dmr.config", "dmr.fees", "dmr.money",
                        "dmr.portfolio"}, out
    for name in ("mcp_server.py", "control.py"):
        src = (PKG / name).read_text(encoding="utf-8")
        tree = ast.parse(src)
        rel = {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.level == 1 for a in n.names}
        rel |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.level == 1 and n.module}
        assert not rel & {"keystore", "gateway", "collect", "bot", "dmarket", "account", "db"}, (name, rel)
        assert "DMarketSigner" not in src and "getpass" not in src and "CredRead" not in src
    src = (PKG / "mcp_server.py").read_text(encoding="utf-8")
    assert "mode=ro" in src and "db.connect" not in src


def test_no_dynamic_import_or_exec():
    for f in PKG.glob("*.py"):
        src = f.read_text(encoding="utf-8")
        for bad in ("__import__", "importlib", "exec(", "eval("):
            assert bad not in src, f"{f.name} uses {bad}"


def test_secrets_never_read_from_environment():
    for f in PKG.glob("*.py"):
        src = f.read_text(encoding="utf-8")
        assert "environ" not in src and "getenv" not in src, f"{f.name} reads environment variables"


def test_only_keystore_handles_credentials():
    """Keys enter the process only through keystore.prompt_signer (hidden prompt, level A)."""
    for f in PKG.glob("*.py"):
        src = f.read_text(encoding="utf-8")
        tree = ast.parse(src)
        names = {n for n, _ in imports(tree)}
        if f.name != "keystore.py":
            assert "getpass" not in names, f"{f.name} imports getpass"
        if f.name not in ("keystore.py", "gateway.py"):
            assert "DMarketSigner(" not in src, f"{f.name} constructs a signer"
        if f.name != "keystore.py":
            assert "ctypes" not in names, f"{f.name} imports ctypes"
            for bad in ("CredRead", "CredWrite", "CredDelete", "advapi32"):
                assert bad not in src, f"{f.name} touches the Credential Manager"
        for bad in ("keyring", "winreg", ".env"):
            assert bad not in src, f"{f.name} references {bad}"


def test_root_launcher_has_no_logic_beyond_starting_the_bot():
    src = (PKG.parent / "bot.py").read_text(encoding="utf-8")
    for bad in ("DMarketSigner", "getpass", "httpx", "ctypes", "environ", "offers-buy", "batchCreate"):
        assert bad not in src
    assert "from dmr.bot import main" in src


def test_no_trading_or_write_code_paths():
    """No module mentions a trading endpoint path except as data in the gateway's documentation."""
    trading = ("offers-buy", "batchCreate", "batchUpdate", "batchDelete", "user-targets/create",
               "user-targets/delete", "withdraw-assets", "deposit-assets", "p2p/")
    for f in PKG.glob("*.py"):
        src = f.read_text(encoding="utf-8")
        for t in trading:
            assert t not in src, f"{f.name} references trading endpoint {t}"


def test_gitignore_keeps_data_out_of_version_control():
    gi = (PKG.parent / ".gitignore").read_text(encoding="utf-8").split()
    for pattern in ("data/", "*.sqlite3", ".venv/"):
        assert pattern in gi
