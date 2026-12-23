import asyncio
from functools import lru_cache

from fastembed import TextEmbedding

from app.config import get_settings


@lru_cache(maxsize=1)
def _get_embedding_model(model_name: str) -> TextEmbedding:
    """Load and cache the local fastembed ONNX model once per process."""
    return TextEmbedding(model_name=model_name)


def _embed_sync(texts: list[str], model_name: str, expected_dims: int, batch_size: int) -> list[list[float]]:
    model = _get_embedding_model(model_name)
    vectors = [vec.tolist() for vec in model.embed(texts, batch_size=batch_size)]
    if vectors and len(vectors[0]) != expected_dims:
        raise ValueError(
            f"Embedding model '{model_name}' produced {len(vectors[0])} dims, "
            f"expected {expected_dims}."
        )
    return vectors


async def embed_texts(texts: list[str], *, batch_size: int = 32) -> list[list[float]]:
    """Generate local vector embeddings off the FastAPI event loop."""
    if not texts:
        return []
    settings = get_settings()
    return await asyncio.to_thread(
        _embed_sync,
        texts,
        settings.embedding_model_name,
        settings.embedding_dimensions,
        batch_size,
    )