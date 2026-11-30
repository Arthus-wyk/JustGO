"""Offline memory boundary for replay, including cassettes recorded before memory."""

from copy import deepcopy


class OfflineMemoryStore:
    def __init__(self, *, snapshots=None, summaries=None, embed=None, model=None):
        self._snapshots = deepcopy(snapshots or {})
        self._summaries = deepcopy(summaries or {})
        self._embed = embed
        self._model = model

    def read_version(self, actor, scenario_key, *, timeout):
        return self._snapshots.get((actor, scenario_key), (0, []))[0]

    def read_candidates(self, actor, scenario_key, categories, *, timeout):
        version, rows = self._snapshots.get((actor, scenario_key), (0, []))
        return version, [{key: deepcopy(value) for key, value in row.items()
                          if not key.startswith("embedding_")}
                         for row in rows if row["category"] in categories]

    def read_vectors(self, actor, scenario_key, memory_ids, *, timeout):
        _, rows = self._snapshots.get((actor, scenario_key), (0, []))
        return deepcopy([row for row in rows if row["memory_id"] in memory_ids and "embedding_json" in row])

    def get_summary(self, key):
        return deepcopy(self._summaries.get(key))

    def embedding(self, client, texts, *, timeout):
        if self._embed is None:
            raise RuntimeError("No offline memory embeddings recorded")
        return self._embed(client, texts, timeout=timeout)

    def model(self, kind, payload, schema):
        if self._model is None:
            raise RuntimeError("No offline memory model response recorded")
        return self._model(kind, payload, schema)
