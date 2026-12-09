"""Real native installer acceptance on isolated disposable Docker state."""
from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time

from switchboard_shared import deployment as shared


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT
ACCEPTANCE = ROOT / "scripts" / "check_silverbullet_http.py"


class AcceptanceError(RuntimeError):
    pass


def _safe_docker_failure(stderr: str) -> str:
    """Classify known Compose/daemon failures without leaking stderr or secrets."""
    message = stderr.casefold()
    patterns = (
        ("dependency failed to start", "Compose dependency could not start"),
        ("didn't complete successfully", "one-shot dependency exited unsuccessfully"),
        ("invalid mount config", "Docker rejected a bind mount"),
        ("not a directory", "bind mount source/target type mismatch"),
        ("permission denied", "Docker or mounted file access denied"),
        ("no such image", "required Docker image is unavailable"),
        ("failed to create task", "container runtime failed to create task"),
        ("unknown flag", "Docker Compose rejected an option"),
    )
    for substring, label in patterns:
        if substring in message:
            return " (" + label + ")"
    return ""


def command(*args: str, cwd: Path | None = None, env: dict | None = None,
            input_text: str | None = None,
            timeout_s: int = 180) -> str:
    # Do not echo raw Compose/exec errors: credential values can appear in
    # interpolation diagnostics or stack traces from the test container.
    try:
        result = subprocess.run(
            args, cwd=cwd, env=env, input=input_text,
            capture_output=True, text=True, timeout=timeout_s,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AcceptanceError(f"{args[0]} exceeded {timeout_s}s" if isinstance(exc, subprocess.TimeoutExpired)
                              else f"{args[0]} failed: {type(exc).__name__}") from exc
    if result.returncode:
        # Never surface raw daemon/Compose stderr: it may include secrets from
        # interpolation or a failing command's arguments.
        diagnostic = _safe_docker_failure(result.stderr) if args[0] == "docker" else ""
        # This opt-in MCP checker prints only fixed operation labels and exception
        # class names, never raw tool errors, page content or credentials.
        if args[:3] == ("docker", "exec", "-i"):
            safe_steps = {
                "connect", "catalog", "read-sentinel", "create-wiki",
                "read-created", "filesystem-search", "list-feedback",
                "resolve-feedback", "update-page", "reject-stale-etag",
                "read-after-stale", "capture-note", "complete",
            }
            markers = re.findall(
                r"(?m)^E2E_ACCEPT_FAIL:([a-z-]{1,40}):([A-Za-z][A-Za-z0-9_]{0,50})$",
                result.stdout,
            )
            if markers:
                stage, kind = markers[-1]
                if stage in safe_steps:
                    diagnostic = f" (MCP acceptance failed at {stage}: {kind})"
        raise AcceptanceError(f"{args[0]} exited with status {result.returncode}{diagnostic}")
    return result.stdout.strip()


def docker(*args: str, **kwargs) -> str:
    return command("docker", *args, **kwargs)


def _bootstrap_failure(container: str) -> str:
    """Extract only our allowlisted diagnostic marker, never raw container logs.

    Docker logs might contain credentials from unexpected upstream failure
    messages, so the acceptance tool must not print logs verbatim.
    """
    try:
        proc = subprocess.run(["docker", "logs", "--tail", "80", container],
                              capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return "Bootstrap exited unsuccessfully (logs unavailable)"
    combined = (proc.stdout + "\n" + proc.stderr)[-24000:]
    markers = re.findall(
        r"SilverBullet bootstrap failed at ([a-z][a-z-]{0,60}): "
        r"([A-Za-z][A-Za-z0-9_]{0,60}) \[([a-z][a-z0-9-]{0,60})\]",
        combined,
    )
    if markers:
        phase, name, reason = markers[-1]
        return f"Bootstrap failed during {phase} ({name}, reason={reason})"
    legacy = re.findall(
        r"SilverBullet bootstrap failed at ([a-z][a-z-]{0,60}): ([A-Za-z][A-Za-z0-9_]{0,60})",
        combined,
    )
    if legacy:
        phase, name = legacy[-1]
        return f"Bootstrap failed during {phase} ({name})"
    last_phase = re.findall(r"SilverBullet bootstrap phase: ([a-z][a-z-]{0,60})", combined)
    if last_phase:
        return f"Bootstrap stopped during {last_phase[-1]} (see host Docker logs)"
    return "Bootstrap exited unsuccessfully (no safe diagnostic marker found)"


def _probe(container: str) -> None:
    code = """
import asyncio
import os
from pathlib import Path
from fastmcp import Client
async def main():
    token = Path(os.environ["SILVERBULLET_MCP_TOKEN_FILE"]).read_text().strip()
    async with Client("http://127.0.0.1:8773/mcp", timeout=5, auth=token) as client:
        tools = await client.list_tools()
        assert {t.name for t in tools} == {
            "notes_search", "notes_read_page", "notes_capture", "notes_query_pages",
            "notes_create_wiki_page", "notes_update_page",
            "notes_list_agent_feedback", "notes_resolve_agent_feedback",
            "notes_overview", "notes_search_status", "notes_search_ranked",
            "notes_related_pages", "notes_list_pages", "notes_backlinks",
            "notes_edit_page", "notes_move_page", "notes_delete_page",
        }
asyncio.run(main())
"""
    docker("exec", "-i", container, "python", "-", input_text=code)


def _v3_search_probe(container: str) -> None:
    """Verify actual SilverBullet 3 discovery and server-side full-text index."""
    code = """
import asyncio, os, json
from pathlib import Path
from fastmcp import Client

def decode(result):
    if result.is_error:
        raise ValueError("SilverBullet 3 MCP call failed")
    data = result.structured_content
    if data is None:
        data = json.loads(result.content[0].text)
    if isinstance(data, dict) and set(data) == {"result"}:
        data = data["result"]
    return data

async def main():
    token = Path(os.environ["SILVERBULLET_MCP_TOKEN_FILE"]).read_text().strip()
    async with Client("http://127.0.0.1:8773/mcp", timeout=25, auth=token) as client:
        overview = decode(await client.call_tool("notes_overview", {}))
        assert overview["version"] == 1
        assert "outline" in overview
        status = decode(await client.call_tool("notes_search_status", {}))
        assert isinstance(status["capabilities"], dict)
        match = None
        for _ in range(15):
            result = decode(await client.call_tool("notes_search_ranked", {
                "query": "Disposable add-on acceptance", "mode": "phrase", "limit": 10,
            }))
            if any(row["page"] == "Wiki/E2E-Sentinel" for row in result["items"]):
                match = result
                break
            await asyncio.sleep(1)
        assert match is not None, "Indexed search missed disposable knowledge"
        page = "News/Acceptance"
        body = "---\\ndate: 2026-11-27\\n---\\n# Report space unique sentinel\\n"
        args = {"space": "reports", "page": page, "content": body, "idempotent": True}
        assert decode(await client.call_tool("notes_create_wiki_page", args))["created"]
        assert not decode(await client.call_tool("notes_create_wiki_page", args))["created"]
        docs = decode(await client.call_tool("notes_query_pages", {
            "space": "reports", "prefix": "News", "date_from": "2026-11-27",
            "date_to": "2026-11-27", "include_content": True,
        }))
        assert docs["total"] == 1 and docs["items"][0]["page"] == page
        root = decode(await client.call_tool("notes_search", {"query": "Report space unique sentinel"}))
        assert root["total"] == 0
        report = decode(await client.call_tool("notes_search", {"space": "reports", "query": "Report space unique sentinel"}))
        assert report["total"] == 1
        for _ in range(15):
            result = decode(await client.call_tool("notes_search_ranked", {
                "space": "reports", "query": "Report space unique sentinel", "mode": "phrase",
            }))
            if any(row["page"] == page for row in result["items"]):
                break
            await asyncio.sleep(1)
        else:
            raise AssertionError("Reports full-text index missed report")
        root = decode(await client.call_tool("notes_search_ranked", {
            "query": "Report space unique sentinel", "mode": "phrase",
        }))
        assert not any(row["page"] == page for row in root["items"])
asyncio.run(main())
"""
    docker("exec", "-i", container, "python", "-", input_text=code)


def _mcp_auth_probe(container: str) -> None:
    """Real HTTP 401 for missing/incorrect MCP service credential."""
    code = """
import httpx
url = "http://127.0.0.1:8773/mcp"
request = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "negative-auth-probe", "version": "1"},
    },
}
headers = {"Accept": "application/json, text/event-stream"}
with httpx.Client(timeout=6, trust_env=False) as client:
    anonymous = client.post(url, json=request, headers=headers)
    assert anonymous.status_code == 401, anonymous.status_code
    denied = client.post(url, json=request,
        headers={**headers, "Authorization": "Bearer invalid-candidate-token"})
    assert denied.status_code == 401, denied.status_code
"""
    docker("exec", "-i", container, "python", "-", input_text=code)


def _api_probe(container: str) -> None:
    code = """
import httpx, os
from pathlib import Path
base = os.environ["KNOWLEDGE_BASE_URL"]
token = Path(os.environ["KNOWLEDGE_TOKEN_FILE"]).read_text().strip()
with httpx.Client(timeout=8, trust_env=False) as client:
    anonymous = client.get(base + "/knowledge/.fs/Wiki/E2E-Sentinel.md",
                           headers={"X-Sync-Mode": "true"})
    assert anonymous.status_code in (401, 403), anonymous.status_code
    authorized = client.get(base + "/knowledge/.fs/Wiki/E2E-Sentinel.md",
                            headers={"Authorization": "Bearer " + token,
                                     "X-Sync-Mode": "true"})
    assert authorized.status_code == 200, authorized.status_code
    assert "Disposable add-on acceptance" in authorized.text
"""
    docker("exec", "-i", container, "python", "-", input_text=code)


def _accept(container: str) -> dict:
    source = ACCEPTANCE.read_text(encoding="utf-8")
    main_guard = '\nif __name__ == "__main__":'
    if main_guard not in source:
        raise AcceptanceError("Expected acceptance checker entrypoint not found")
    code = source.split(main_guard)[0] + """
import asyncio
from pathlib import Path
import os
_state = {"step": "connect"}
def _checkpoint(step):
    _state["step"] = step
    print("E2E_ACCEPT_STEP:" + step, flush=True)
try:
    result = asyncio.run(accept(
        "http://127.0.0.1:8773/mcp",
        read_page="Wiki/E2E-Sentinel",
        write_test=True,
        bearer_token=Path(os.environ["SILVERBULLET_MCP_TOKEN_FILE"]).read_text().strip(),
        on_step=_checkpoint,
    ))
except Exception as exc:
    print(f"E2E_ACCEPT_FAIL:{_state['step']}:{type(exc).__name__}", flush=True)
    raise SystemExit(2)
print("E2E_RESULT:" + json.dumps(result, sort_keys=True))
"""
    out = docker("exec", "-i", container, "python", "-", input_text=code)
    for line in reversed(out.splitlines()):
        if line.startswith("E2E_RESULT:"):
            data = json.loads(line.removeprefix("E2E_RESULT:"))
            if not (data.get("catalog_checked") and data.get("read_checked") and
                    data.get("write_checked") and data.get("etag_checked") and
                    data.get("disposable_pages_created") == 2):
                raise AcceptanceError("Incomplete 17-tool HTTP acceptance")
            return data
    raise AcceptanceError("17-tool MCP acceptance returned no result")



def owned(name, state):
    return shared.owned_project(shared.inspect_containers(), name, state)


def deploy(state, name, network, standalone=False, fail=False):
    env = os.environ | shared.deployment_environment(name, state, network, str(os.getuid()), str(os.getgid()))
    entry = ROOT / ("install_standalone.sh" if standalone else "install_addon.sh")
    result = subprocess.run([str(entry)], cwd=ROOT, env=env, text=True,
                            capture_output=True, timeout=1200)
    if bool(result.returncode) != fail:
        for row in owned(name, state):
            if row["Config"]["Labels"]["com.docker.compose.service"] == "silverbulletbootstrap":
                print(_bootstrap_failure(row["Id"]), flush=True)
        raise AcceptanceError(f"Native installer exit {result.returncode}, expected failure={fail}")


def inspect_project(name, state, network, standalone=False):
    rows = {r["Config"]["Labels"]["com.docker.compose.service"]: r for r in owned(name, state)}
    assert set(rows) == {"silverbulletapp", "silverbulletbootstrap", name}
    private = name + "_private"
    for service, row in rows.items():
        host = row["HostConfig"]
        assert row["Config"]["User"] == f"{os.getuid()}:{os.getgid()}"
        assert host["ReadonlyRootfs"] and not host["Privileged"] and not host.get("CapAdd")
        assert "ALL" in host["CapDrop"]
        assert any(x.startswith("no-new-privileges") for x in host["SecurityOpt"])
        assert set(row["NetworkSettings"]["Networks"]) == ({private, network} if service == name else {private})
        if service == "silverbulletbootstrap":
            assert row["State"]["Status"] == "exited" and row["State"]["ExitCode"] == 0
        else:
            assert row["State"]["Running"]
        for mount in row["Mounts"]:
            if mount["Type"] == "tmpfs":
                continue
            assert mount["Type"] == "bind" and state in Path(mount["Source"]).parents
            assert Path(mount["Source"]).name != "secrets"
            if service == name or state / "secrets" in Path(mount["Source"]).parents:
                assert not mount["RW"]
        if standalone and service == name:
            assert row["NetworkSettings"]["Ports"]["8773/tcp"] == [{"HostIp":"127.0.0.1","HostPort":"8773"}]
        else:
            assert not host.get("PortBindings")
    return rows[name]["Id"]


def cleanup(name, state, network):
    rows = owned(name, state)
    if rows:
        docker("rm", "-f", "-v", *(r["Id"] for r in rows))
    for candidate in (name + "_private", network):
        if candidate in docker("network", "ls", "--format", "{{.Name}}").splitlines():
            docker("network", "rm", candidate)


def stop(name, state):
    running = [r["Id"] for r in owned(name, state) if r["State"]["Running"]]
    if running:
        docker("stop", *running)


def run():
    assert os.getuid() > 0 and os.getgid() > 0
    assert not docker("ps", "-aq") and not docker("volume", "ls", "-q")
    name = "knowledgeci" + secrets.token_hex(4)
    local = name + "s"
    network, local_network = name + "net", local + "net"
    with tempfile.TemporaryDirectory(prefix="knowledge-native-") as directory:
        state, standalone = Path(directory) / "state", Path(directory) / "standalone"
        for path in (state, standalone):
            path.mkdir(mode=0o700)
            config = path / "settings.json"
            config.write_text('{"semantic_model":"off"}')
            config.chmod(0o600)
        docker("network", "create", network)
        try:
            deploy(state,name,network)
            mcp = inspect_project(name,state,network)
            _probe(mcp)
            _mcp_auth_probe(mcp)
            docker("exec", "-i", mcp, "python", "-", input_text="""
import asyncio, os
from pathlib import Path
from fastmcp import Client
async def main():
    token = Path(os.environ["SILVERBULLET_MCP_TOKEN_FILE"]).read_text().strip()
    async with Client("http://127.0.0.1:8773/mcp", timeout=15, auth=token) as client:
        result = await client.call_tool("notes_create_wiki_page", {
            "page": "Wiki/E2E-Sentinel", "content": "# Disposable add-on acceptance\\n",
            "idempotent": True})
        assert not result.is_error
asyncio.run(main())
""")
            _api_probe(mcp)
            _v3_search_probe(mcp)
            result = _accept(mcp)
            print("PASS real SilverBullet bootstrap, 17-tool catalog, authenticated read/write/ETag/feedback and both search spaces",flush=True)
            assert not (state / "secrets/agentpass").exists()
            token = state / "credentials/token"
            identity = {p: p.read_bytes() for p in [token, *(state/"secrets"/n for n in ("password","mcptoken"))]}
            spaces = json.loads((state/"server/spaces.json").read_text())
            pages = {p.relative_to(state): p.read_bytes() for folder in ("space","reports") for p in (state/folder).rglob("*.md")}
            stop(name,state)
            deploy(state,name,network)
            mcp = inspect_project(name,state,network)
            _probe(mcp)
            _api_probe(mcp)
            assert all(p.read_bytes()==v for p,v in identity.items())
            assert json.loads((state/"server/spaces.json").read_text())==spaces
            assert all((state/p).read_bytes()==v for p,v in pages.items())
            print("PASS native redeploy retains spaces, documents, administrator credentials and server-issued agent token",flush=True)
            stop(name,state)
            for path in (token,state/"secrets/mcptoken",state/"server/users.json"):
                saved=path.with_suffix(".saved")
                path.rename(saved)
                deploy(state,name,network,fail=True)
                assert not path.exists()
                saved.rename(path)
            wrong_token = "sbt_" + secrets.token_hex(32) + "\n"
            token.write_text(wrong_token)
            deploy(state,name,network,fail=True)
            failed = owned(name,state)
            init, = [r for r in failed if r["Config"]["Labels"]["com.docker.compose.service"] == "silverbulletbootstrap"]
            assert init["State"]["ExitCode"] != 0
            assert "token-verification" in _bootstrap_failure(init["Id"])
            assert not any(r["State"]["Running"] for r in failed
                           if r["Config"]["Labels"]["com.docker.compose.service"] == name)
            assert token.read_text() == wrong_token
            token.write_bytes(identity[token])
            deploy(state,name,network)
            _probe(inspect_project(name,state,network))
            assert all(p.read_bytes()==v for p,v in identity.items())
            assert all((state/p).read_bytes()==v for p,v in pages.items())
            print("PASS missing or mismatched retained identity rejected; corrected retry",flush=True)
            deploy(standalone,local,local_network,standalone=True)
            second=inspect_project(local,standalone,local_network,standalone=True)
            _probe(second)
            _mcp_auth_probe(second)
            assert (standalone/"credentials/token").read_bytes()!=token.read_bytes()
            assert (standalone/"secrets/mcptoken").read_bytes()!=(state/"secrets/mcptoken").read_bytes()
            assert not (standalone/"space/Wiki/E2E-Sentinel.md").exists()
            _probe(inspect_project(name,state,network))
            print("PASS independent standalone instance, distinct bearer, isolated documents and loopback",flush=True)
            return result
        finally:
            cleanup(local,standalone,local_network)
            cleanup(name,state,network)
            assert not docker("ps","-aq") and not docker("volume","ls","-q")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--confirm-disposable-test", action="store_true",
        help="Confirm this test may build temporary containers and files (no production data)",
    )
    args = parser.parse_args(argv)
    if not args.confirm_disposable_test:
        parser.error("Real Compose acceptance requires --confirm-disposable-test")
    try:
        result = run()
    except AcceptanceError as exc:
        parser.exit(2, f"Full add-on acceptance failed: {exc}\n")
    except Exception as exc:
        parser.exit(2, f"Full add-on acceptance failed ({type(exc).__name__})\n")
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
