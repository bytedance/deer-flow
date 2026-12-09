from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILES = (
    REPO_ROOT / "docker" / "docker-compose-dev.yaml",
    REPO_ROOT / "docker" / "docker-compose.yaml",
)


def _compose(path: Path) -> dict:
    with path.open(encoding="utf-8") as stream:
        return yaml.safe_load(stream)


def test_deerflow_application_containers_have_no_host_control_or_provider_homes() -> None:
    forbidden_mounts = ("/var/run/docker.sock", "/.claude", "/.codex", "/.gemini")

    for path in COMPOSE_FILES:
        services = _compose(path)["services"]
        for name in ("gateway", "langgraph"):
            service = services[name]
            mounts = "\n".join(str(item) for item in service.get("volumes", ()))
            assert all(token not in mounts for token in forbidden_mounts), (path, name)
            assert service.get("user") not in (None, "", "0", "root", "0:0"), (path, name)
            assert service.get("read_only") is True, (path, name)
            assert service.get("cap_drop") == ["ALL"], (path, name)
            assert "no-new-privileges:true" in service.get("security_opt", ()), (path, name)
            assert "env_file" not in service, (path, name)


def test_deerflow_ingress_is_loopback_only() -> None:
    for path in COMPOSE_FILES:
        nginx_ports = _compose(path)["services"]["nginx"]["ports"]
        assert all(str(port).startswith("127.0.0.1:") for port in nginx_ports), path


def test_runtime_image_does_not_install_docker_cli() -> None:
    dockerfile = (REPO_ROOT / "backend" / "Dockerfile").read_text(encoding="utf-8")
    runtime = dockerfile.split(" AS runtime", maxsplit=1)[1]
    assert "docker:cli" not in runtime


def test_privileged_provisioner_is_never_in_the_default_service_set() -> None:
    for path in COMPOSE_FILES:
        provisioner = _compose(path)["services"]["provisioner"]
        assert provisioner.get("profiles") == ["sandbox-provisioner"], path
        mounts = "\n".join(str(item) for item in provisioner.get("volumes", ()))
        assert "~/.kube" not in mounts, path
        assert "/root/.kube" not in mounts, path
        assert "env_file" not in provisioner, path
        assert provisioner.get("restart") == "no", path
        assert provisioner.get("read_only") is True, path
        assert provisioner.get("cap_drop") == ["ALL"], path
        assert "no-new-privileges:true" in provisioner.get("security_opt", ()), path


def test_live_application_services_publish_health_status() -> None:
    for path in COMPOSE_FILES:
        services = _compose(path)["services"]
        for name in ("gateway", "langgraph", "nginx"):
            healthcheck = services[name].get("healthcheck")
            assert isinstance(healthcheck, dict), (path, name)
            assert healthcheck.get("test"), (path, name)
        assert "--no-access-log" in str(services["gateway"].get("command", "")), path
