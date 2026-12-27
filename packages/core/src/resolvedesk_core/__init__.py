"""ResolveDesk agent core package."""

from resolvedesk_core.ports import (
    PassageReranker,
    PolicyPassage,
    PolicyRetriever,
    TextEmbedder,
)

__version__ = "0.1.0"

__all__ = [
    "PassageReranker",
    "PolicyPassage",
    "PolicyRetriever",
    "TextEmbedder",
    "__version__",
]
