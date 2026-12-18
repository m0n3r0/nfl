"""NFL seeding from actual + simulated results, then exact bracket probabilities.

Use the NFL tiebreak order through strength of schedule, then draw lots. We
simulate winners, not team point totals or net touchdowns. See
https://www.nfl.com/standings/tie-breaking-procedures
"""

from __future__ import annotations

from itertools import product

import numpy as np
import pandas as pd


def _rate(wins, games):
    return np.divide(wins, games, out=np.zeros_like(wins, dtype=float), where=games > 0)


class Standings:
    """Cache schedule structure and record percentages across season draws."""

    def __init__(self, teams, info, regular, home, neutral, n, rng):
        self.index = {t: i for i, t in enumerate(teams)}
        size = len(teams)
        self.conference = [info[t][0] for t in teams]
        self.division = [info[t][:2] for t in teams]
        counts = np.zeros((size, size), dtype=int)
        # One cell per (simulation, team, opponent), wins in half-game units
        # only for actual ties. Future decisions are conditionally binary.
        wins = np.zeros((n, size, size), dtype=np.float32)
        ties = np.zeros_like(counts)
        for g in regular.to_dict("records"):
            i, j = self.index[g["home_team"]], self.index[g["away_team"]]
            counts[i, j] += 1
            counts[j, i] += 1
            if pd.notna(g["home_score"]) and pd.notna(g["away_score"]):
                if g["home_score"] == g["away_score"]:
                    result = 0.5
                    ties[i, j] += 1
                    ties[j, i] += 1
                else:
                    result = float(g["home_score"] > g["away_score"])
            else:
                # Never use future closing lines, listed starters or rescheduled
                # rest days in a historical snapshot.
                p = neutral if g.get("location") == "Neutral" else home
                result = rng.random(n) < p[i, j]
            wins[:, i, j] += result
            wins[:, j, i] += 1.0 - result

        self.counts, self.credits = counts, wins
        self.wins = wins.sum(axis=2)
        gp = counts.sum(axis=1)
        self.pct = _rate(self.wins, gp)
        self.opponents = [set(row.nonzero()[0]) for row in counts]

        def record(group):
            mask = np.array([[a == b for b in group] for a in group])
            return _rate((wins * mask).sum(axis=2), (counts * mask).sum(axis=1))

        self.div_pct = record(self.division)
        self.conf_pct = record(self.conference)
        victories = wins - 0.5 * ties
        self.sov = _rate(np.einsum("sij,sj->si", victories, self.wins), victories @ gp)
        self.sos = _rate(self.wins @ counts.T, counts @ gp)
        self.lots = rng.random((n, size))

    def _record_against(self, s, tied, opponents, minimum=1):
        rates = {}
        for i in tied:
            played = sum(self.counts[i, j] for j in opponents)
            if played < minimum:
                return {}
            rates[i] = sum(float(self.credits[s, i, j]) for j in opponents) / played
        return rates

    def _break_tie(self, s, tied, division):
        # Only one team advances. When the field shrinks, restart with the
        # smaller group rather than applying a static sort to all contenders.
        if len(tied) == 1:
            return tied[0]
        if division or len(tied) == 2:
            h2h = self._record_against(s, tied, tied)
            if h2h and len(set(h2h.values())) > 1:
                best = max(h2h.values())
                return self._break_tie(s, [i for i in tied if h2h[i] == best], division)
        else:
            # Across divisions, a multi-club head-to-head is a sweep only.
            for i in tied:
                others = [j for j in tied if j != i]
                if all(self.credits[s, i, j] >= 1 for j in others):
                    return i
                if all(self.credits[s, j, i] >= 1 for j in others):
                    return self._break_tie(s, others, division)

        def criteria():
            yield self.div_pct[s] if division else self.conf_pct[s]
            common = set.intersection(*(self.opponents[i] for i in tied))
            yield self._record_against(s, tied, common, 1 if division else 4)
            if division:
                yield self.conf_pct[s]
            yield self.sov[s]
            yield self.sos[s]
            yield self.lots[s]

        for values in criteria():
            if len(values) == 0:
                continue
            best = max(values[i] for i in tied)
            survivors = [i for i in tied if values[i] == best]
            if len(survivors) < len(tied):
                return self._break_tie(s, survivors, division)
        return tied[0]

    def _best(self, s, pool, division):
        rates = self.pct[s]
        best = max(rates[i] for i in pool)
        tied = [i for i in pool if rates[i] == best]
        if not division and len(tied) > 1:
            # Wild cards: only the highest-ranked team per division can
            # enter each cross-division comparison.
            groups = {}
            for i in tied:
                groups.setdefault(self.division[i], []).append(i)
            tied = [self._break_tie(s, group, True) for group in groups.values()]
        return self._break_tie(s, tied, division)

    def seeds(self, conf):
        members = [i for i, c in enumerate(self.conference) if c == conf]
        groups = {}
        for i in members:
            groups.setdefault(self.division[i], []).append(i)
        seeds = np.empty((len(self.wins), 7), dtype=int)
        for s in range(len(seeds)):
            leaders = [self._best(s, group, True) for group in groups.values()]
            others = [i for i in members if i not in leaders]
            for rank in range(7):
                pool = leaders if rank < 4 else others
                chosen = self._best(s, pool, False)
                seeds[s, rank] = chosen
                pool.remove(chosen)
        return seeds


def conference_odds(seeds, home, bye):
    """Integrate all 8 wild-card × 4 divisional paths per draw, with reseeding.

    Each row is a distribution, not a sampled champion. This removes an extra
    source of Monte Carlo noise when comparing nearby title probabilities.
    """
    rows = np.arange(len(seeds))
    odds = np.zeros((len(rows), len(home)))
    wc = ((1, 6), (2, 5), (3, 4))
    for picks in product((0, 1), repeat=3):
        path = np.ones(len(rows))
        for (hi, lo), pick in zip(wc, picks):
            p = home[seeds[:, hi], seeds[:, lo]]
            path *= p if pick == 0 else 1 - p
        high, mid, low = sorted(pair[pick] for pair, pick in zip(wc, picks))
        p1 = bye[seeds[:, 0], seeds[:, low]]  # top seed hosts lowest survivor
        p2 = home[seeds[:, high], seeds[:, mid]]
        for (a, pa), (b, pb) in product(((0, p1), (low, 1 - p1)), ((high, p2), (mid, 1 - p2))):
            hi, lo = seeds[:, min(a, b)], seeds[:, max(a, b)]
            p = home[hi, lo]
            odds[rows, hi] += path * pa * pb * p
            odds[rows, lo] += path * pa * pb * (1 - p)
    return odds
