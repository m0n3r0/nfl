"""Tests for the corpus builder's fail-closed behavior (issue #21)."""

from __future__ import annotations

import pandas as pd
import pytest

from src import ingest


def _fake_load(monkeypatch, fail: set[str]):
    def load(name, refresh=False, stats_season=ingest.STATS_SEASON):
        if name in fail:
            raise OSError(f"404 for {name}")
        return pd.DataFrame({"name": [name]})

    monkeypatch.setattr(ingest, "load", load)
    monkeypatch.setattr(ingest, "load_injuries", lambda refresh=False: pd.DataFrame())


def test_collect_corpus_fails_closed_on_missing_dataset(monkeypatch):
    _fake_load(monkeypatch, {"games"})
    with pytest.raises(ingest.CorpusError, match="corpus incomplete.*games"):
        ingest.collect_corpus()


def test_collect_corpus_fails_closed_on_missing_history_season(monkeypatch):
    _fake_load(monkeypatch, {"player_week_stats_2023"})
    with pytest.raises(ingest.CorpusError, match="player_week_stats_2023"):
        ingest.collect_corpus()


def test_allow_partial_keeps_best_effort_behavior(monkeypatch):
    _fake_load(monkeypatch, {"games"})
    corpus = ingest.collect_corpus(allow_partial=True)
    assert "games" not in corpus
    assert "players" in corpus