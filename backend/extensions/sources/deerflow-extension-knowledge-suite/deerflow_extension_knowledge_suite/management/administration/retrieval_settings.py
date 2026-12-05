"""Tenant retrieval defaults."""

from ._validation import _identity, _numeric

_KV_PATH = "/api/v1/tenants/kv/retrieval-config"
_SETTING_BOUNDS = {
    "embedding_top_k": (int, 0, 200),
    "vector_threshold": (float, 0, 1),
    "keyword_threshold": (float, 0, 1),
    "rerank_top_k": (int, 0, 200),
    "rerank_threshold": (float, -10, 10),
    "rrf_k": (int, 0, 1000),
    "rrf_vector_weight": (float, 0, 10),
    "rrf_keyword_weight": (float, 0, 10),
}


def validate_retrieval_config(config):
    """Only v0.8.3's typed singleton fields can be copied back to WeKnora."""
    if not isinstance(config, dict) or not config.keys() <= (set(_SETTING_BOUNDS) | {"rerank_model_id"}):
        raise ValueError("Unsupported retrieval settings")
    for field, value in config.items():
        if field == "rerank_model_id":
            if value != "":
                _identity(value)
        elif not _numeric(value, *_SETTING_BOUNDS[field]):
            raise ValueError("Invalid retrieval setting")
    return dict(config)


class RetrievalSettings:
    @staticmethod
    def _settings_response(envelope):
        try:
            return validate_retrieval_config(envelope.get("data"))
        except ValueError:
            # Do not silently delete unsupported upstream fields on merge.
            raise RuntimeError("Invalid provider retrieval configuration") from None

    async def retrieval_settings(self):
        return self._settings_response(await self._wire("GET", _KV_PATH, mode="manage"))

    async def replace_retrieval_settings(self, values):
        values = validate_retrieval_config(values)
        return self._settings_response(await self._wire("PUT", _KV_PATH, mode="manage", payload=values))
