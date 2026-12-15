from math import isfinite
from typing import Literal

import httpx


class LocalModels:
    def __init__(
        self,
        http: httpx.Client,
        name: Literal["qwen3-embedding", "bge-m3"],
        port: int = 18081,
        rerank_port: int = 18083,
    ):
        self.http = http
        self.name = name
        self.port = port
        self.rerank_port = rerank_port

    def embed(self, text: str, *, query: bool = False) -> list[float]:
        if query and self.name == "qwen3-embedding":
            text = (
                "Instruct: Retrieve technical documentation or past incidents "
                "relevant to troubleshooting this alert.\nQuery: " + text
            )
        response = self.http.post(
            f"http://127.0.0.1:{self.port}/v1/embeddings",
            json={"model": self.name, "input": text},
        )
        response.raise_for_status()
        result = response.json()
        if result["model"] != self.name:
            raise ValueError("Unexpected embedding model")
        vector = result["data"][0]["embedding"]
        if not any(vector) or not all(isfinite(x) for x in vector):
            raise ValueError("Invalid embedding")
        return vector

    def rerank(self, query: str, documents: list[str]) -> list[int]:
        response = self.http.post(
            f"http://127.0.0.1:{self.rerank_port}/v1/rerank",
            json={"query": query, "documents": documents},
        )
        response.raise_for_status()
        rows = response.json()["results"]
        if sorted(row["index"] for row in rows) != list(range(len(documents))):
            raise ValueError("Invalid reranker response")
        rows.sort(key=lambda row: row["relevance_score"], reverse=True)
        return [row["index"] for row in rows]
