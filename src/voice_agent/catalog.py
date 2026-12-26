"""Typo-tolerant product search, exposed to the model as a tool."""

import json
from pathlib import Path
from typing import Any

from rapidfuzz import fuzz, process, utils

TOOL: dict[str, Any] = {
    "type": "function",
    "name": "search_catalog",
    "description": "Look up products and services with price in euros and stock.",
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "What the caller asked for, in their words"}
        },
        "required": ["query"],
        "additionalProperties": False,
    },
}


class Catalog:
    def __init__(self, data: dict[str, Any]) -> None:
        self.company: str = data["company"]
        self.about: str = data["about"]
        self._items: list[dict[str, Any]] = data["items"]
        self._keys = [
            (key, index)
            for index, item in enumerate(self._items)
            for key in (item["name"], *item.get("aliases", []))
        ]

    @classmethod
    def load(cls, path: Path) -> "Catalog":
        return cls(json.loads(path.read_text(encoding="utf-8")))

    def search(self, query: str, limit: int = 3, cutoff: float = 70) -> list[dict[str, Any]]:
        hits = process.extract(
            query,
            [key for key, _ in self._keys],
            scorer=fuzz.token_set_ratio,
            processor=utils.default_process,
            score_cutoff=cutoff,
            limit=None,
        )
        # An item can match through several aliases: keep its best position only.
        indexes = dict.fromkeys(self._keys[position][1] for _, _, position in hits)
        fields = ("name", "price_eur", "stock")
        return [{f: self._items[i][f] for f in fields} for i in list(indexes)[:limit]]

    def run_tool(self, name: str, arguments: str) -> str:
        """Never raises: the model gets the error and can recover in conversation."""
        try:
            if name != TOOL["name"]:
                return json.dumps({"error": f"unknown tool {name}"})
            query = json.loads(arguments)["query"]
            return json.dumps({"results": self.search(str(query))}, ensure_ascii=False)
        except (ValueError, KeyError, TypeError):
            return json.dumps({"error": "invalid arguments"})
