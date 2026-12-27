"""Embedder choice: sizes and validation. The minilm model itself is not loaded in tests."""

import pytest

from app.cache import DIM, MINILM_DIM, configure_embedder, embed, embedder_dim


def test_hash_embedder_is_default_and_normalised():
    assert configure_embedder("hash") == DIM
    vector = embed("refund for damaged item")
    assert len(vector) == DIM
    assert abs(sum(x * x for x in vector) - 1.0) < 1e-6


def test_minilm_reports_its_size_without_loading_the_model():
    assert configure_embedder("minilm") == MINILM_DIM
    assert embedder_dim() == MINILM_DIM
    configure_embedder("hash")


def test_unknown_embedder_is_rejected():
    with pytest.raises(ValueError):
        configure_embedder("gpt-embeddings")
