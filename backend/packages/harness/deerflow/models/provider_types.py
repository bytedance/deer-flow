"""Provider-class checks that never import a vendor SDK.

``langchain_openai`` and ``langchain_anthropic`` pull in the ``openai`` and
``anthropic`` SDKs (hundreds of modules). An object can only be an instance of
a provider class, and a class can only subclass it, once the module defining
that class has been imported. So when the package is absent from ``sys.modules`` every
check below is ``False`` without paying the import cost, and when it is present
the answer is identical to a regular ``isinstance``/``issubclass`` call.
"""

from __future__ import annotations

import sys
from typing import Any


def _loaded_class(module_name: str, class_name: str) -> type | None:
    module = sys.modules.get(module_name)
    provider_class = getattr(module, class_name, None) if module is not None else None
    return provider_class if isinstance(provider_class, type) else None


def _loaded_class_from(module_names: tuple[str, ...], class_name: str) -> type | None:
    for module_name in module_names:
        provider_class = _loaded_class(module_name, class_name)
        if provider_class is not None:
            return provider_class
    return None


def is_loaded_instance(obj: Any, *targets: str) -> bool:
    """``isinstance(obj, ...)`` over ``"module.path:ClassName"`` targets that are already imported."""
    for target in targets:
        module_name, _, class_name = target.partition(":")
        provider_class = _loaded_class(module_name, class_name)
        if provider_class is not None and isinstance(obj, provider_class):
            return True
    return False


def is_chat_anthropic(obj: Any) -> bool:
    """``isinstance(obj, langchain_anthropic.ChatAnthropic)``."""
    provider_class = _loaded_class_from(("langchain_anthropic.chat_models", "langchain_anthropic"), "ChatAnthropic")
    return provider_class is not None and isinstance(obj, provider_class)


def is_base_chat_openai(obj: Any) -> bool:
    """``isinstance(obj, BaseChatOpenAI)``."""
    provider_class = _loaded_class("langchain_openai.chat_models.base", "BaseChatOpenAI")
    return provider_class is not None and isinstance(obj, provider_class)


def is_base_chat_openai_class(model_class: type) -> bool:
    """``issubclass(model_class, BaseChatOpenAI)``."""
    provider_class = _loaded_class("langchain_openai.chat_models.base", "BaseChatOpenAI")
    return provider_class is not None and issubclass(model_class, provider_class)


def is_chat_openai_class(model_class: type) -> bool:
    """``model_class is langchain_openai.ChatOpenAI``."""
    provider_class = _loaded_class_from(("langchain_openai.chat_models.base", "langchain_openai"), "ChatOpenAI")
    return provider_class is not None and model_class is provider_class
