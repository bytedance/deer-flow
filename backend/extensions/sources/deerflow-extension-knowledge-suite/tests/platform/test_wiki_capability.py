"""Viewer B02 exposes only a verified Wiki capability, not index configuration."""

from test_workbench_routes import KB, D
from test_workbench_routes import harness as harness


def test_viewer_library_details_only_expose_verified_wiki_flag(harness):
    client, state = harness
    state["library"]["indexing_strategy"] = {"wiki_enabled": True, "graph_enabled": True, "vector_enabled": True}
    state["library"]["wiki_config"] = {"synthesis_model_id": "sensitive-config"}
    response = client.get(D + "/libraries/" + KB)
    assert response.status_code == 200
    assert response.json()["indexing_strategy"] == {"wiki_enabled": True}
    assert "wiki_config" not in response.json()
    assert all(key == "synthetic-read" for _, _, key in state["calls"])


def test_viewer_never_infers_a_wiki_flag_from_string_or_other_features(harness):
    client, state = harness
    state["library"]["indexing_strategy"] = {"wiki_enabled": "true", "graph_enabled": True}
    response = client.get(D + "/libraries/" + KB)
    assert response.status_code == 200 and "indexing_strategy" not in response.json()
