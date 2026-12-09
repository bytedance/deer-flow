from __future__ import annotations

from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
DEV_COMPOSE = REPOSITORY_ROOT / "docker" / "docker-compose-dev.yaml"
PROD_COMPOSE = REPOSITORY_ROOT / "docker" / "docker-compose.yaml"
CONFIG_EXAMPLE = REPOSITORY_ROOT / "config.example.yaml"


def test_deerflow_consumers_use_the_direct_private_gateway() -> None:
    for compose_path in (DEV_COMPOSE, PROD_COMPOSE):
        compose = compose_path.read_text(encoding="utf-8")
        assert ":4011" not in compose
        assert (
            compose.count(
                "DEERFLOW_LOCAL_MODEL_BASE_URL=http://llm-gateway.internal:4010/v1"
            )
            == 2
        )
        assert '"llm-gateway.internal:192.168.200.1"' in compose


def test_gateway_consumers_have_stable_firewall_identities() -> None:
    dev = DEV_COMPOSE.read_text(encoding="utf-8")
    prod = PROD_COMPOSE.read_text(encoding="utf-8")

    assert "ipv4_address: 192.168.200.4" in dev
    assert "ipv4_address: 192.168.200.5" in dev
    assert "subnet: 192.168.200.0/24" in dev
    assert "gateway: 192.168.200.1" in dev

    assert "ipv4_address: 192.168.200.4" in prod
    assert "ipv4_address: 192.168.200.5" in prod
    assert "subnet: 192.168.200.0/24" in prod
    assert "gateway: 192.168.200.1" in prod


def test_qwen4_lane_is_registered_as_one_uniform_model() -> None:
    example = CONFIG_EXAMPLE.read_text(encoding="utf-8")
    assert "- name: qwen4-35b-q5" in example
    assert "model: local/qwen4-35b-q5" in example

    launcher = (REPOSITORY_ROOT / "scripts" / "serve-qwen4.sh").read_text(
        encoding="utf-8"
    )
    assert 'QWEN4_PORT:=8089' in launcher
    assert 'QWEN4_CTX_SIZE:=98304' in launcher
    assert '--alias "local/qwen4-35b-q5"' in launcher
