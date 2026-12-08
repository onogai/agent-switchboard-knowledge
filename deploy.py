"""Native and standalone deployment of the SilverBullet three-service package."""
import json
import os
from pathlib import Path
import subprocess
import sys

from switchboard_shared import deployment as shared

DIRECTORIES = ("server", "space", "reports", "credentials", "secrets")
SECRETS = ("password", "agentpass", "mcptoken")
MODELS = {"granite-embedding-97m-multilingual-r2", "multilingual-e5-small", "off"}
DEFAULT_MODEL = "granite-embedding-97m-multilingual-r2"


def model_setting(state):
    settings = state / "settings.json"
    if not settings.exists() and not settings.is_symlink():
        return DEFAULT_MODEL
    value = json.loads(shared.private_file(settings).read_text())
    if not isinstance(value, dict) or set(value) != {"semantic_model"}:
        raise shared.DeploymentError("Expected settings.json with semantic_model")
    model = value["semantic_model"]
    if not isinstance(model, str) or model not in MODELS:
        raise shared.DeploymentError("Unsupported semantic model")
    return model


def deploy(standalone):
    root = Path(__file__).resolve().parent
    values = shared.read_environment(standalone_name="silverbullet" if standalone else None)
    state = Path(values["SWITCHBOARD_ADDON_STATE_DIR"])
    name, network = values["SWITCHBOARD_ADDON_INSTANCE_NAME"], values["SWITCHBOARD_NETWORK"]
    if name in {"silverbulletapp", "silverbulletbootstrap"}:
        raise shared.DeploymentError("Instance name collides with internal SilverBullet service")
    os.umask(0o077)
    owned = shared.check_namespace(shared.inspect_containers(), name, state, network)
    shared.ensure_network(network, standalone=standalone)
    state.mkdir(parents=True, mode=0o700, exist_ok=True)
    shared.private_directory(state)
    values["KNOWLEDGE_SEMANTIC_MODEL"] = model_setting(state)
    marker = state / ".initialized"
    server, token = state / "server", state / "credentials/token"
    fresh = not any(p.name != "settings.json" for p in state.iterdir())
    if fresh:
        if owned:
            raise shared.DeploymentError("Retained SilverBullet state is missing")
        for directory in DIRECTORIES:
            shared.private_directory(state / directory, create=True)
        for secret in SECRETS:
            shared.create_token(state / "secrets" / secret)
    for directory in DIRECTORIES:
        shared.private_directory(state / directory)
    for secret in SECRETS:
        shared.read_bearer(state / "secrets" / secret, min_length=48)
    if marker.exists() or marker.is_symlink():
        if shared.private_file(marker).read_text() != "1\n" or not token.is_file():
            raise shared.DeploymentError("Retained SilverBullet identity is missing")
    if token.exists() or token.is_symlink():
        shared.read_bearer(token, min_length=68)
        for filename in ("users.json", "spaces.json"):
            path = server / filename
            if not path.is_file() or path.is_symlink():
                raise shared.DeploymentError("Retained SilverBullet server identity is missing")
    # App and bootstrap names are scoped to the project's private network.
    # Only the adapter has the instance name on the shared network.
    rendered = shared.single_service_compose(
        (root / "compose.addon.yaml").read_text(), "silverbulletadapter", name,
        standalone_port=8773 if standalone else None)
    shared.compose_up(root, rendered, values, wait_timeout=240)
    shared.read_bearer(token, min_length=68)
    marker.write_text("1\n")


if __name__ == "__main__":
    try:
        if sys.argv[1:] not in ([], ["--standalone"]):
            raise shared.DeploymentError("Expected no arguments or --standalone")
        deploy(sys.argv[1:] == ["--standalone"])
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Knowledge deployment failed: {exc}", file=sys.stderr)
        sys.exit(1)
