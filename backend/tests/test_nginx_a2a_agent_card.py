"""Nginx routing coverage for the public A2A Agent Card well-known endpoint."""

from __future__ import annotations

import pytest
from support.nginx_conf import NGINX_CONFIGS
from support.nginx_conf import extract_location_block as _extract_location_block
from support.nginx_conf import read_config as _read


@pytest.mark.parametrize("path", NGINX_CONFIGS)
def test_well_known_agent_card_is_proxied_to_gateway(path: str) -> None:
    content = _read(path)
    block = _extract_location_block(content, "= /.well-known/agent-card.json")

    assert "proxy_pass http://gateway" in block or "proxy_pass http://$gateway_upstream;" in block, f"{path}: the A2A Agent Card well-known path must proxy to the Gateway, not the frontend"
    assert "proxy_set_header Host $http_host;" in block
    assert "proxy_set_header X-Forwarded-Proto" in block
    assert "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;" in block
