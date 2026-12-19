"""Integration tests for cli.py (issue #22: previously untested)."""

from __future__ import annotations

import argparse

import pandas as pd
import pytest

import cli
from src import ingest


def _rank_args(**kw):
    defaults = dict(season=None, refresh=False, preset="ppr",
                    positions=None, top=5)
    defaults.update(kw)
    return argparse.Namespace(**defaults)


def test_cmd_ranks_a_loaded_season(monkeypatch, capsys):
    df = pd.DataFrame([
        {"player_id": "1", "player_display_name": "A. Player", "position": "QB",
         "recent_team": "TB", "fantasy_points": 20},
        {"player_id": "2", "player_display_name": "B. Player", "position": "RB",
         "recent_team": "TB", "fantasy_points": 15},
    ])
    monkeypatch.setattr(cli, "_df", lambda *a, **k: df)
    monkeypatch.setattr(cli.scoring, "rank_players",
                        lambda df, **kw: df.sort_values("fantasy_points", ascending=False))

    assert cli.cmd_rank(_rank_args()) == 0
    out = capsys.readouterr().out
    assert "season rankings" in out
    assert "A. Player" in out and "B. Player" in out


def test_cmd_week_passes_the_requested_week(monkeypatch, capsys):
    seen = {}

    def fake_weekly(df, week, preset, positions=None, top_n=25):
        seen.update(week=week, preset=preset)
        return pd.DataFrame(columns=["player_display_name"])

    monkeypatch.setattr(cli, "_df", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr(cli.scoring, "weekly_rankings", fake_weekly)

    args = argparse.Namespace(season=None, refresh=False, preset="half-ppr",
                             week=12, positions=None, top=5)
    assert cli.cmd_week(args) == 0
    assert seen == {"week": 12, "preset": "half-ppr"}


def test_cmd_corpus_fails_closed_and_exits_nonzero(monkeypatch, capsys):
    def boom(**kwargs):
        raise ingest.CorpusError("corpus incomplete: 1 required dataset(s) failed (games: 404)")

    monkeypatch.setattr(cli.ingest, "collect_corpus", boom)
    assert cli.cmd_corpus(argparse.Namespace(refresh=False)) == 1
    assert "corpus build failed" in capsys.readouterr().err


def test_cmd_corpus_prints_table_shapes(monkeypatch, capsys):
    monkeypatch.setattr(cli.ingest, "collect_corpus",
                        lambda **kwargs: {"players": pd.DataFrame({"a": [1, 2]})})
    assert cli.cmd_corpus(argparse.Namespace(refresh=True)) == 0
    out = capsys.readouterr().out
    assert "Corpus ready" in out
    assert "2 rows x 1 cols" in out


def test_argparse_rejects_unknown_preset():
    with pytest.raises(SystemExit) as exc:
        cli.build_parser().parse_args(["rank", "--preset", "not-a-preset"])
    assert exc.value.code == 2


def test_argparse_parses_the_documented_commands():
    args = cli.build_parser().parse_args(["week", "12", "--preset", "ppr", "--top", "10"])
    assert args.command == "week" or args.week == 12
    assert args.preset == "ppr"
    assert args.top == 10
