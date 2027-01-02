"""Load the model factory only when requested so protocol imports stay lightweight."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .factory import create_chat_model

__all__ = ["create_chat_model"]


def __getattr__(name: str):
    if name == "create_chat_model":
        from .factory import create_chat_model

        globals()[name] = create_chat_model
        return create_chat_model
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
