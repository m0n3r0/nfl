# NFL 2026 game and championship forecasts

## What the numbers mean

The season is named for its opening year. The [NFL lists Super Bowl LXI](https://www.nfl.com/news/nfl-unveils-official-lineup-of-super-bowl-lxi-events-across-los-angeles) for February 14, 2027, at SoFi Stadium. It concludes the 2026 season. These are pregame estimates, not in-game predictions or picks against the spread.

Snapshot built December 18, 2026 JST: 209 regular-season finals (including SF 31–21 LAC, the first of 16 Week 15 games), 63 unplayed. All 209 final game IDs matched both offensive play-by-play and player stats. The player feed contained 1,920 distinct players; 76 QBs had dropbacks. Only passer stats enter as individual features. Other positions contribute through team play and scoring outcomes, not independent roster valuations.

| Team | Record | First-round bye | Win conference | Win championship |
|---|---:|---:|---:|---:|
| San Francisco | 13–1 | 95.5% | 48.9% | 28.4% |
| Buffalo | 11–2 | 72.6% | 38.6% | 20.0% |
| Jacksonville | 9–4 | 4.1% | 22.9% | 12.1% |

The most frequent pairing, **Buffalo vs San Francisco**, occurred with probability 18.86%. *Conditional on that pairing*, San Francisco was favored by 1.5 points, 54.6% to 45.4%. Its title probability was only 28.4% because it still had to reach the final and could face a different team. The model's typical 80% margin band ran from a 17.8-point SF win to a 14.8-point Buffalo win. That is game uncertainty, not a confidence interval on the fitted mean.

## Review findings

- The old `REG` / `POST` filter missed all 52 scheduled postseason games in 2022–25. The schedule actually uses `WC`, `DIV`, `CON`, `SB`, while the play-by-play and player tables use `POST`. The game model now admits the four round codes and the generic alias.
- Weekly features were dated, but the nightly fit included the very 2026 outcomes it graded. The old timeline also hid future **scores** without hiding future **closing lines**. Now the fit ends in 2025 and no spread enters any bracket draw, even the preseason and historical snapshots. Weekly replays may use recorded lines, explicitly labeled. They are not timestamped archives of what this site published at kickoff.
- The previous Week 18 ratings cap omitted Week 18 from the final regular-season forecast. The simulator now uses the next rating window, incorporates completed playoff eliminations and resolves an observed champion instead of replaying the whole postseason.
- A spread-assisted estimate is not a market probability. Upset Watch now requires both moneylines and compares a normalized market probability with the independent forecast. Missing quotes and pick'ems are not invented underdogs.
- The public page previously repeated the snapshot control and could show a historical forecast next to future results or a latest-only JSON link. The HTML and JSON now use one snapshot selector. Historical views hide later games, current aggregate grades and upcoming lines. The current partial week is labeled explicitly.

## Research and implementation

1. Mark E. Glickman and Hal S. Stern (1998), [A State-Space Model for National Football League Scores](https://doi.org/10.1080/01621459.1998.10474084), *JASA* ([author PDF](https://www.glicko.net/research/nfl.pdf)). Their model relates margin to a difference in latent strengths plus home field, with separate week-to-week and between-season evolution. `src/strength.py` uses a **forward-only Kalman filter** with fixed priors rather than their full posterior simulation or a smoother that would see future scores. The observation is home margin, with design vector `e_home − e_away`. The home adjustment is two points, zero on neutral fields. Initial team SD is five points and observation SD is 13. Weekly retention/innovation SD are 0.99/1 point; offseason 0.65/4 points. These are implementation choices, not copied estimates for 2026.
2. Ronald Yurko, Samuel Ventura and Maksim Horowitz (2019), [nflWAR: a reproducible method for offensive player evaluation in football](https://doi.org/10.1515/jqas-2018-0010) ([open version](https://arxiv.org/abs/1802.00998)). We use contextual play values rather than fantasy points. We do **not** reproduce their multilevel WAR or in-game win model. The passer proxy is the QB with most attempts plus sacks in the team's last completed game. His attributed passing EPA per dropback and attempt-weighted completion percentage over expectation (CPOE) follow player ID across teams. Prior totals receive half weight each offseason; 150 zero-centered pseudo-observations shrink sparse rates. We never read the target game's retrospectively populated starter ID. A proxy can be wrong after an injury, benching or roster change.
3. Michael J. Lopez, Gregory J. Matthews and Benjamin S. Baumer (2018), [How often does the best team win?](https://doi.org/10.1214/18-AOAS1165), *Annals of Applied Statistics* ([open version](https://arxiv.org/abs/1701.05976)). They distinguish strength, randomness, home advantage and tournament structure. We separate neutral matchup odds from title probabilities. For a two-sided moneyline comparison their equation (1) gives `p_home = implied_home / (implied_home + implied_away)`. These prices do not enter the independent fit or bracket.

### From prior statistics to a pick

`src/features.py` uses weeks strictly before the target week. Week 1 uses the previous season's plays. If a team has not played yet in a partial opener, the bracket keeps its prior; the first available season's unrated opener is dropped. Team offensive EPA/play, defensive EPA allowed and net play success are downweighted by `offensive_plays / (offensive_plays + 240)` before differencing. The remaining predictors are strength, QB EPA and CPOE differences, home field and rest difference. Ties supply score and standings information, not win/loss labels.

`src/model.py` uses two regularized scoring-margin models. The independent starting margin is `strength_home − strength_away + 2 × home_field`. The other starts from the schedule spread (positive = home favored). Ridge regression fits corrections to each starting margin using RMS-scaled columns, no intercept, with penalties `n` and `4n` respectively. The line model includes the spread itself as an additional column; only it needs games with a published line. The independent model shrinks toward the score filter, not a coin flip. The pre-2026 development comparison included straight ridge, logistic and prior-centered ridge fits. Neither the priors nor the correction weights are claims made by the papers.

`P(home wins) = Φ(projected margin / training RMSE)`. The displayed margin band adds and subtracts the training 80th percentile absolute error. Neither quantity uses test residuals. They are approximations: NFL margins are discrete and contain clusters at common scoring differences. On neutral fields swapping teams negates every predictor; the two win probabilities sum to one. Game types, score labels, margins and observed starters are not inputs to the correction model.

### From a game to a championship

`src/bracket.py` and `src/playoffs.py` draw the **remaining regular season** 5,000 times (seed 42), freezing team strength at the selected cutoff. Future games are binary at equal rest; existing ties count half. Earlier scores, not the team ratings alone, determine qualification. Each conference sends four division winners and three wild cards. Ties use the [NFL ordering](https://www.nfl.com/standings/tie-breaking-procedures) through strength of schedule, including head-to-head, divisional or conference records, common opponents and strength of victory. Later point/TD-based tiebreaks are approximated by lots; rounded 0%/100% are not official elimination/clinching rulings. The reconstructed seeds matched the six real Wild Card pairings in each of 2022–25 without reading the playoff results.

For each draw, enumerate the eight Wild Card outcome combinations and four divisional combinations, reseed, then weight both possible conference champions. The top seed gets a bye and an extra week of rest in its first game. Average the AFC/NFC **joint** matchup probabilities across draws and apply neutral win probabilities to those matchups. This integrates the playoff outcomes rather than sampling a single champion per draw. The model does not simulate future injuries, weather, trades or new latent-strength paths. A conflict between completed eliminations and reconstructed seeds fails the forecast rather than silently reviving an eliminated team.

## Replays and limits

2026 only, same 208 decided games, data cut as above. The old model is commit `48e5eb1`, evaluated with a **prior-season fit** rather than the old in-sample dashboard grade. The new fit uses 1,121 decided 2022–25 games including the playoffs. The old one used 1,069 regular-season decisions.

| Model | Correct | Accuracy | Log loss | Brier |
|---|---:|---:|---:|---:|
| Old independent | 126 | 60.58% | 0.6706 | 0.2383 |
| New independent | 133 | 63.94% | 0.6147 | 0.2144 |
| Old with spread | 140 | 67.31% | 0.6113 | 0.2111 |
| New with spread | 141 | 67.79% | 0.6051 | 0.2088 |
| Spread favorite | 141 | 67.79% | — | — |

The spread-assisted pick agreed with every 2026 favorite in this sample. Independent margin MAE was 9.79 points, and 79.81% of outcomes fell inside its nominal 80% band. The dashboard also shows a separate fixed split: fit on 837 decisions in 2022–24, test on 492 decisions in 2025–26. On that split the independent model got 314 right and the spread-assisted model 328. Historical seasons informed model selection; none of these replays is a prospective trial.

**Expanding season tests, 2023–25:** fit each season on all earlier available seasons. For known playoff pairings, the independent model picked 28/39, the spread-assisted model 24/39. Despite fewer correct picks, the latter had lower (better) Brier loss, 0.2093 vs 0.2154. Treating the number of correct picks as the only score would miss this distinction.

| Season | Title favorite after W18 | Eventual champion's W18 chance | Independent pick once finalists known | Winner |
|---|---|---:|---|---|
| 2023 | BAL 32.4% | 2.4% | SF 61.1% | KC |
| 2024 | DET 35.8% | 6.9% | PHI 63.1% | PHI |
| 2025 | SEA 31.5% | 31.5% | SEA 60.9% | SEA |

Three Super Bowls are too few to infer a dependable hit rate. One of the three pre-playoff favorites won, versus two correct picks after both finalists were known. That is why the engine does not fit a separate Super Bowl classifier or report its matchup probability as the probability of a championship.

## Hybrid refresh

`/predictions` and `/dashboard` use the same change-gated forecast. The Rust
server immediately returns the last good publication and creates a single
empty `data/web/.forecast-request` marker. No URL parameter is ever a command,
file path or upstream address. Multiple visits share a 30-second cooldown.
`/api/prediction-status` is read-only. A visible tab checks that small response
and updates live scores in place. A new publication reloads the same URL,
including conference/week filters. Earlier `as_of` snapshots do not subscribe.

`com.fdnation.predlive` runs `tools/prediction_live.py --loop` via launchd,
not crontab. It checks once per minute during games and while confirming
provisional finals, otherwise at the next kickoff or within 15 minutes. The
existing ESPN agent can wake it sooner on kickoff, final, or a corrected final.
The worker reuses recent scoreboard metadata, falling back to ESPN's public
scoreboard if the local feed is old. Live win probabilities come from ESPN's
per-play summary, when present. They are **not** the model's pregame picks
and never enter the bracket. An in-progress score is never graded as final.

Only explicitly completed finals matching the schedule's ESPN event ID,
season, stage and home/away teams are accepted. The worker stores unresolved
scores in `data/processed/forecast_finals_2026.json`; it does not rewrite the
raw schedule with provisional results. A final immediately updates team
strength, records, pick grades and championship paths. The published nflverse
scores take precedence as they arrive. Play-by-play and player coverage can
lag and are shown separately. Outside of these live forecast panels, backtests
and fantasy projections remain dated batch analytics.

Conditional requests use release validators and content digests. A byte-identical
release, a clock tick or another visitor does not rerun the model. Workers and
the daily report serialize via `.forecast.lock` and publish by atomic rename.
If a feed fails, the status shows a delay, retains the previous success time
and schedules a retry. The last valid forecast remains readable. Inspect
`logs/prediction-live.log` and `/api/prediction-status` for health; `--once`
performs an immediate shared check. The full scheduled job still runs at
06:12 JST daily and 21:05 JST Wednesday.

## Reproduce

```sh
.venv/bin/python tools/predictions_report.py --refresh
.venv/bin/python tools/prediction_live.py --once
.venv/bin/python cli.py predict 15
.venv/bin/python cli.py big-game --sims 5000 --seed 42
.venv/bin/python -c 'from src import model; print(model.train_and_evaluate((2022,2023,2024,2025), (2026,)))'
.venv/bin/python -m pytest -q
cargo test --manifest-path rust/Cargo.toml --lib
```

Sources: [nflverse releases](https://github.com/nflverse/nflverse-data/releases) `schedules/games.csv`, `pbp/play_by_play_{year}.csv`, `stats_player/stats_player_week_{year}.csv`. Source corrections and subsequent games will move the figures. The producer refreshes these feeds and counts matching final IDs. The web daemon never trains on a request. See `/dashboard#postseason`, `/predictions`, `/api/modelcard`, `/api/predictions?week=15` and `/api/big-game?as_of=14`. Use `as_of=0` for preseason and omit `as_of` for the latest. The `epa_win_prob` JSON field is retained as an alias of the full independent probability; new clients should use `no_spread_prob`.
