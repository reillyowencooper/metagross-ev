# Metagross-EV — notes for Claude

## What this is

A static page. It ranks Pokémon TCG decks by expected win rate against a meta
that the user describes. Matchup data comes from Trainer Hill.

There is no build step, no framework and no package manager. Do not add one.

## Files

| File | Role |
|---|---|
| `index.html` | Page structure |
| `style.css` | Design tokens and layout |
| `app.js` | All logic: load, math, render, URL state |
| `data.json` | Snapshot of Trainer Hill data |
| `expected_win_rates.py` | Command-line version of the same math |
| `.github/workflows/pages.yml` | Deploys the site to GitHub Pages |

`MATRIX_MAX` in `app.js` caps the matchup grid at 24 decks. Past that the grid
stops being readable well before it stops being possible: 130 decks is 16,900
cells and over a megabyte of markup. Above the cap the page shows a note and
points at the per-deck breakdown.

## Where the data comes from

`data.json` is a snapshot of the Trainer Hill meta page. A separate private
repository builds it and commits it here on a weekly schedule. **Do not add a
fetcher to this repository.** If the data needs a new field or a different
filter, change it in the private repository.

`data.json` holds:

- `filter` — the tournament window, division, platform and minimum event size
- `decks` — slug, display name, sprite URLs, usage share and game count
- `matchups` — `[deck_i, deck_j, wins_i, losses_i, ties]`, one triangle only
- `total_matches`, `generated_at`, `source`
- `events` — recent Limitless Labs majors, newest first. Each holds its city,
  date, player count and `counts`, the number of players per archetype slug.
  Labs and Trainer Hill share slugs, and an archetype with no matchup data is
  counted in `other`. The Labs API sends no CORS headers, so the page cannot
  fetch it.
- `events[].results` — optional, for "Who you'll face". One entry per player:
  `[slug, "WLWTW…"]`, one character per round played, in order. A bye counts
  as `W` and a double loss as `L`. Top cut is left out. The string stops where
  the player dropped or missed day 2. A player with no list has a `null` slug,
  and the page counts them in `other`. The private builder adds this field to
  the newest event only. Without it, the page offers the model only.

## Usage sources

"Observed usage" comes from one of two sources, chosen in step 1. Trainer Hill
gives each deck's share of players in the date window. The last N majors give
each deck's share of players, pooled across the events, as the Limitless
Metagame page does. `usageOf()` is the single place that knows the source. The
presets, the prefill, "Reset to observed" and the picker all go through it.
A new source rewrites the shares but keeps the deck selection. The hash stores
it as `usage=N`. Matchups always come from Trainer Hill.

## Facts that the code depends on

- A tie is a choice. `TIE_MODES` in `app.js` and `expected_win_rates.py` hold the
  three readings, each as the two sides of a Beta posterior. The snapshot stores
  wins, losses and ties separately, so no refetch is needed to switch.
- A mirror is exactly 50% with zero variance, by symmetry, and never counts as
  thin. Trainer Hill's own mirror rows are already even, so this matters only for
  a hand-entered deck, where a Beta(10, 10) mirror would otherwise widen the
  interval for no reason.
- `state.custom` is one hand-entered deck, keyed by the reserved slug `__custom`.
  It holds a win rate per opponent plus an evidence count, which `pseudoCounts`
  turns into W/L so an estimate and a record run through identical maths. Its
  opposite side is the complement, so it can join the field. `counts()` is the
  single place that knows the difference; everything above it works on slugs.
  The CLI has no equivalent, so parity checks must use real decks only.
- `state.overrides` holds the win rates the user typed over. It stores one
  entry per **pair**, not per direction, keyed `a~b` in slug order. The grid is
  symmetric, so a matchup you win 55% of the time is one they win 45% of the
  time, and `overrideOf` flips it on the way out. The hand-entered deck keeps
  its numbers in `state.custom.rates`, so `beginEdit` sends a click on one of
  its cells to that card. One matchup must never live in two stores.
- A deck has two independent roles, `noRank` and `noField`. One flag cannot
  express both cases: Other belongs in the field but is not ranked, and a rogue
  deck is ranked but held out of the field.
- The grid is symmetric, so `data.json` stores one triangle. `app.js` mirrors it
  on load.
- The grid is sparse. About one third of deck pairs have games. The median pair
  has two decisive games.
- `other` is a bucket, not a deck. The presets put it in the field so the shares
  describe a whole meta, give it whatever share the listed decks leave over, and
  hold it out of the ranking.
- Other stands for every deck the user did not list. `restCounts()` in
  `app.js` and `pool_other()` in the CLI give it the pooled record of each deck
  against all unlisted decks plus the `other` bucket. The bucket alone holds a
  few rogue lists at about 40%, and with a short list it lifted every listed
  deck. With every deck listed, the pool is the bucket alone.
- A few sprite URLs return 404. This is known and accepted.

## The math

Both `app.js` and `expected_win_rates.py` regress each matchup toward the
ratings' prediction:

```
(success + k*mean) / (success + failure + k)
```

The tie rule sets `success`, `failure` and `mean`. `m` is the chance to win a
decisive game, from the ratings, and `tie` is the pairing's tie rate:

| Rule | success | failure | mean |
|---|---|---|---|
| ignore | W | L | m |
| losses | W | L + T | (1 - tie) * m |
| half | W + T/2 | L + T/2 | (1 - tie) * m + tie/2 |

The default is `k = 20`. A pair with no games lands on its prior mean.

**Ratings.** A Bradley-Terry fit to every decisive game: deck a beats deck b
with chance `1 / (1 + exp(r_b - r_a))`. Each deck also plays `RATING_WEIGHT`
(40) pseudo games at 50% against an average deck. Both implementations fit with
the same Newton steps, so they agree to about 1e-14. The weight of 40 scored best
on held-out games from random half splits, and it beat a flat 50% prior at every
weight tried. A flat prior shrank each deck's real edge by about 44%, and it
hurt most the decks with many thin matchups.

- A hand-entered deck has no rating, so its prior is 50%.
- Other's prior is the mean of the ratings' predictions over the decks it
  pools, weighted by decisive games, as its record is. A deck with no games
  against the pool gets 50%.

**Tie rate per pairing.** `(T + TIE_WEIGHT * overall) / (W + L + T + TIE_WEIGHT)`,
with `TIE_WEIGHT` = 50. Deck tie rates run from about 5% to 14%, and mirrors tie
less often than other pairs. A hand-entered deck ties at the overall rate.

The expected win rate is the share-weighted mean of the matchups, divided by the
total share.

The prior doubles as the uncertainty. Beta(alpha, beta) has variance
`alpha*beta / ((alpha+beta)^2 * (alpha+beta+1))`, and the weighted mean's
variance is `sum(weight^2 * variance)`. That gives the 95% interval, so the
regression and the interval always tell the same story. Beta(0, 0) is improper,
which happens only at `k = 0` with no games; both implementations fall back to
`1/12`, the variance of a flat prior, rather than report a false zero.

A hand-set win rate replaces the mean and nothing else. The user states the
true rate rather than reports a record, so it skips the regression: type 55 and
the page shows 55. The variance still comes from the games behind the pair,
because a typed number says nothing about how much anyone knows. An overridden
matchup also stops counting as thin, since the number on screen no longer rests
on those games.

Interval groups: walk down the ranking, and keep adding decks while their
interval still reaches the group leader's lower bound. Inside a group the order
is noise, and the table draws a rule where a new group starts.

Shares carry **no** uncertainty in the interval. They are the user's assumption,
not a measurement. A sensitivity view is the right home for that question.

**The two implementations must agree.** If you change one, change the other.
To check parity, run the CLI and the page on the same decks and shares. They
matched to four decimal places at the last check.

## Who you'll face

Step 4 shows the deck mix at your table for a given record. Swiss pairs by
points: a win is 3, a tie is 1. The model starts the field at its shares and
runs one round at a time. Each point group plays its own mix. Each game ends in
a tie at the pairing's own tie rate. Otherwise the regressed win rate that
leaves ties out decides it, whatever tie rule the ranking uses. A rule that
counts ties would count them twice, and wins would stop balancing losses.
Mirrors always count in this model.

A toggle picks the source, stored in the hash as `facesrc`:

- `field` (the default) runs the model over the shares in step 2.
- `major` skips the model and counts the real `results` of the newest major
  that has them. The button stays visible but disabled until a snapshot
  carries `results`.

The model ignores drops, pair-downs, rematch rules and player skill. The total
share stays at 100% and wins balance losses in every round; check both after a
change.

This view is page-only for now. The CLI has no equivalent.

## Colors

The win-rate scale is diverging: red below 50%, neutral gray at 50%, blue above.
The two arms share their lightness. They were built by a hue rotation in OKLCH.

The scale passes the checks in the `dataviz` skill. Every cell label clears WCAG
AA against its own background. If you change a step, run the validator again:

```bash
node scripts/validate_palette.js "<hex,hex,...>" --ordinal --mode light --surface "#ffffff"
```

The page tokens follow the sibling project `porygon-r`: Inter, a red accent
(`#dc2626`) and light cards on a gray plane.

## How to test

There is no test suite. Use these two checks.

1. **Math.** Run `expected_win_rates.py` and the page on the same input. Compare
   the numbers. To check a hand-set matchup, pass
   `--override deck:opponent=55` to the CLI and `ov=deck~opponent:55` in the
   page hash.
2. **Layout.** Serve the folder and take a screenshot:

```bash
python -m http.server 8777
/Applications/Firefox.app/Contents/MacOS/firefox --headless \
  --profile /tmp/ffprof --no-remote --window-size=1300,3000 \
  --screenshot /tmp/shot.png "http://localhost:8777/index.html#decks=dragapult-ex:16,slowking-scr:6&k=20"
```

The URL hash holds the full state. Add `open=<slug>` to expand a breakdown. This
makes every view reachable without a click.

Headless Firefox does not load lazy images. Sprites in the deck picker use
`loading="lazy"`, so they stay blank in a screenshot. This is not a bug.

## Hosting

GitHub Pages serves this repository. The source is **GitHub Actions**, and
`pages.yml` does the deploy. Every path in the page is relative, because the
site is served from a subfolder of a custom domain.

## Style

Write prose in Simplified Technical English. Keep sentences short and active.
Keep code comments about intent, not mechanics.
