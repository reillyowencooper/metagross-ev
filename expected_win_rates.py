#!/usr/bin/env python3
"""Expected win rates per deck from Trainer Hill matchup data.

The command-line counterpart to the web page: same math, same defaults, so a
result you get here matches what the page shows for the same inputs.

  1. Read matchup data -- either a data.json snapshot from
     fetch_trainerhill.py, or a Trainer Hill CSV export
     (deck1, deck2, wins, losses, ...).
  2. For each deck: expected WR = sum over opponents of
     share[opponent] * WR(deck vs opponent), divided by the total share
     entered, so the answer reads as a win rate against that field.
  3. Regress each matchup by a prior worth k pseudo games, centered on what
     the two decks' ratings predict: (wins + k*m) / (wins + losses + k). The
     ratings come from a Bradley-Terry fit to every decisive game. Most
     pairings are thin, and this also gives a pairing with no recorded games
     the ratings' prediction.

Win rate ignores ties throughout: wins / (wins + losses).

Any matchup can be overridden by hand with --override DECK:OPPONENT=PCT. The
given rate is used as written, and the reverse pairing takes the complement.

Meta shares live in a small CSV:
    deck_name,meta_share
    dragapult-ex,0.16
    dragapult-blaziken,0.14
    ...
Shares may cover only part of the meta and don't need to sum to 1 -- whatever
you enter is normalized.

Usage:
    python expected_win_rates.py data.json meta_shares.csv
    python expected_win_rates.py data.json meta_shares.csv --ties losses
    python expected_win_rates.py matchups.csv meta_shares.csv --shrink 0
    python expected_win_rates.py data.json meta_shares.csv -o results.csv
    python expected_win_rates.py data.json meta_shares.csv \
        --override dragapult-ex:slowking-scr=55
"""

import argparse
import csv
import json
import math
import sys

THIN = 20   # counted games below which a matchup is worth flagging
Z = 1.96    # normal quantile for a 95% interval
OTHER = "other"  # the bucket for every deck the caller did not list
RATING_WEIGHT = 40  # pseudo games at 50% that hold a rating near average
TIE_WEIGHT = 50     # pseudo games at the overall tie rate, per pairing

# Each rule splits a record into a success side and a failure side. The prior
# mean comes from the ratings: m is the chance to win a decisive game, and tie
# is the pairing's tie rate.
TIE_MODES = {
    "ignore": {
        "formula": "W / (W + L)",
        "success": lambda w, l, t: w,
        "failure": lambda w, l, t: l,
        "prior": lambda m, tie: m,
        "counts_ties": False,
    },
    "losses": {
        "formula": "W / (W + L + T)",
        "success": lambda w, l, t: w,
        "failure": lambda w, l, t: l + t,
        "prior": lambda m, tie: (1 - tie) * m,
        "counts_ties": True,
    },
    "half": {
        "formula": "(W + T/2) / (W + L + T)",
        "success": lambda w, l, t: w + t / 2,
        "failure": lambda w, l, t: l + t / 2,
        "prior": lambda m, tie: (1 - tie) * m + tie / 2,
        "counts_ties": True,
    },
}


def pairs_of(matchups: dict) -> dict:
    """One entry per pair of different decks, as {(a, b): (wins_a, losses_a, ties)}."""
    out = {}
    for (a, b), (w, l, t) in matchups.items():
        if a == b:
            continue
        out[(a, b) if a < b else (b, a)] = (w, l, t) if a < b else (l, w, t)
    return out


def fit_ratings(matchups: dict) -> dict:
    """Deck strength from every decisive game, as a Bradley-Terry model.

    Deck a beats deck b with chance 1 / (1 + exp(r_b - r_a)). Each deck also
    plays RATING_WEIGHT pseudo games at 50% against an average deck, so a deck
    with a handful of games stays near average. Newton steps, one deck at a
    time, as in the page.
    """
    decks = sorted({d for pair in matchups for d in pair})
    pairs = [(a, b, w, l) for (a, b), (w, l, t) in pairs_of(matchups).items()
             if w + l > 0]
    r = dict.fromkeys(decks, 0.0)
    for _ in range(500):
        grad = dict.fromkeys(decks, 0.0)
        hess = dict.fromkeys(decks, 0.0)
        for a, b, w, l in pairs:
            p = 1 / (1 + math.exp(r[b] - r[a]))
            g = w - (w + l) * p
            h = (w + l) * p * (1 - p)
            grad[a] += g
            grad[b] -= g
            hess[a] += h
            hess[b] += h
        step = 0.0
        for d in decks:
            p = 1 / (1 + math.exp(-r[d]))
            s = ((grad[d] + RATING_WEIGHT * (0.5 - p))
                 / (hess[d] + RATING_WEIGHT * p * (1 - p)))
            r[d] += s
            step = max(step, abs(s))
        if step < 1e-10:
            break
    return r


def overall_tie_rate(matchups: dict) -> float:
    """Share of games tied, across every pair of different decks."""
    games = ties = 0
    for w, l, t in pairs_of(matchups).values():
        games += w + l + t
        ties += t
    return ties / games if games else 0.0


class Model:
    """The ratings, the tie rates and Other's pool, as the page holds them."""

    def __init__(self, matchups: dict, listed: set = None):
        self.ratings = fit_ratings(matchups)
        self.tie_rate = overall_tie_rate(matchups)
        self.means = {}
        self.matchups = matchups
        self.pooled = listed is not None and OTHER in listed
        if self.pooled:
            self.matchups, self.means = pool_other(matchups, listed,
                                                   self.ratings)

    def prior_mean(self, deck: str, opponent: str) -> float:
        """The ratings' chance that deck wins a decisive game."""
        if deck == opponent:
            return 0.5
        if self.pooled and OTHER in (deck, opponent):
            # A deck with no games against the pool has no prior to pool.
            return self.means.get((deck, opponent), 0.5)
        ra = self.ratings.get(deck, 0.0)
        rb = self.ratings.get(opponent, 0.0)
        return 1 / (1 + math.exp(rb - ra))

    def pair_tie_rate(self, deck: str, opponent: str) -> float:
        """The pairing's tie rate, steadied by TIE_WEIGHT games at the overall rate."""
        w, l, t = self.matchups.get((deck, opponent), (0, 0, 0))
        return (t + TIE_WEIGHT * self.tie_rate) / (w + l + t + TIE_WEIGHT)


def load_matchups(path: str) -> dict:
    """Return {(deck1, deck2): (wins, losses)} from a snapshot or a CSV export."""
    if path.endswith(".json"):
        return load_snapshot(path)
    return load_csv(path)


def load_snapshot(path: str) -> dict:
    with open(path) as f:
        data = json.load(f)
    slugs = [d["slug"] for d in data["decks"]]
    out = {}
    for i, j, wins, losses, ties in data["matchups"]:
        out[(slugs[i], slugs[j])] = (wins, losses, ties)
        if i != j:
            out[(slugs[j], slugs[i])] = (losses, wins, ties)
    return out


def load_csv(path: str) -> dict:
    with open(path) as f:
        rows = list(csv.DictReader(f))
    if not rows:
        sys.exit(f"{path} has no rows.")
    required = {"deck1", "deck2", "wins", "losses"}
    missing = required - set(rows[0])
    if missing:
        sys.exit(f"{path} is missing columns: {sorted(missing)}. Export the "
                 f"Trainer Hill matchup CSV, or use a data.json snapshot.")
    out = {}
    for r in rows:
        ties = int(r.get("ties") or 0)
        out[(r["deck1"], r["deck2"])] = (int(r["wins"]), int(r["losses"]), ties)
    return out


def parse_overrides(specs: list) -> dict:
    """Hand-set win rates, as {(deck, opponent): percent}.

    A spec reads DECK:OPPONENT=PCT. The rate is used as written, with no
    regression on top: the caller states the true rate rather than reports a
    record. The reverse pairing takes the complement, because a matchup you
    win 55% of the time is one they win 45% of the time.
    """
    out = {}
    for spec in specs:
        try:
            pair, pct = spec.split("=", 1)
            deck, opponent = pair.split(":", 1)
            rate = float(pct)
        except ValueError:
            sys.exit(f"Bad --override {spec!r}. Use DECK:OPPONENT=PCT, for "
                     f"example dragapult-ex:slowking-scr=55")
        if not 0 <= rate <= 100:
            sys.exit(f"--override {spec!r}: a win rate runs from 0 to 100.")
        if deck == opponent:
            sys.exit(f"--override {spec!r}: a mirror is 50% by symmetry.")
        out[(deck, opponent)] = rate
        out[(opponent, deck)] = 100 - rate
    return out


def load_shares(path: str) -> dict:
    with open(path) as f:
        rows = list(csv.DictReader(f))
    required = {"deck_name", "meta_share"}
    if not rows or required - set(rows[0]):
        sys.exit(f"{path} needs columns: deck_name, meta_share")
    shares = {}
    for r in rows:
        name = r["deck_name"].strip()
        if name in shares:
            sys.exit(f"Duplicate deck in {path}: {name}")
        shares[name] = float(r["meta_share"])
    return shares


def win_rate(model: Model, deck: str, opponent: str, k: float,
             mode: str = "ignore", overrides: dict = None) -> tuple:
    """Regressed win rate, its variance, and the games the tie rule counts.

    A hand-set rate replaces the win rate and nothing else. The variance still
    comes from the games behind the pair, because asserting a number says
    nothing about how much anyone knows.
    """
    wins, losses, ties = model.matchups.get((deck, opponent), (0, 0, 0))
    rule = TIE_MODES[mode]

    # A mirror is exactly 50% by symmetry, and carries no uncertainty about it.
    if deck == opponent:
        n = wins + losses + (ties if rule["counts_ties"] else 0)
        return 50.0, 0.0, n

    mean = rule["prior"](model.prior_mean(deck, opponent),
                         model.pair_tie_rate(deck, opponent))
    alpha = rule["success"](wins, losses, ties) + k * mean
    beta = rule["failure"](wins, losses, ties) + k * (1 - mean)
    total = alpha + beta

    n = wins + losses + (ties if rule["counts_ties"] else 0)

    # Beta(0, 0) is improper, which only happens at k = 0 with no games. Fall
    # back to the variance of a flat prior rather than report a false zero.
    variance = ((alpha * beta) / (total * total * (total + 1))
                if total > 0 else 1 / 12)

    wr = (alpha / total) * 100 if total > 0 else mean * 100
    if overrides:
        wr = overrides.get((deck, opponent), wr)
    return wr, variance, n


def pool_other(matchups: dict, listed: set, ratings: dict) -> tuple:
    """Give "other" the pooled record of every deck the caller did not list.

    Other stands for the rest of the field, so each deck's record against it
    sums its games against every unlisted deck plus Trainer Hill's own other
    bucket. The bucket alone holds a few rogue lists that lose most of their
    games, and that record would lift every listed deck above 50%. With every
    deck listed, the pool is the bucket alone.

    Other's prior is the ratings' mean over the same pool, weighted by
    decisive games, like its record. Returns the new matchups and the priors.
    """
    decks = {d for pair in matchups for d in pair}
    rest = {d for d in decks if d not in listed} | {OTHER}
    out = dict(matchups)
    means = {}
    for deck in decks - {OTHER}:
        w = l = t = 0
        weighted = games = 0.0
        for opponent in rest - {deck}:
            mw, ml, mt = matchups.get((deck, opponent), (0, 0, 0))
            w, l, t = w + mw, l + ml, t + mt
            if mw + ml:
                p = 1 / (1 + math.exp(ratings.get(opponent, 0.0)
                                      - ratings.get(deck, 0.0)))
                weighted += (mw + ml) * p
                games += mw + ml
        out[(deck, OTHER)] = (w, l, t)
        out[(OTHER, deck)] = (l, w, t)
        m = weighted / games if games else 0.5
        means[(deck, OTHER)] = m
        means[(OTHER, deck)] = 1 - m
    return out, means



def expected_win_rates(matchups: dict, shares: dict, k: float,
                       include_mirror: bool = True,
                       mode: str = "ignore",
                       overrides: dict = None) -> list:
    overrides = overrides or {}
    total = sum(shares.values())
    if total <= 0:
        sys.exit("Total meta share is zero -- nothing to weight against.")
    model = Model(matchups, set(shares))

    results = []
    for deck in shares:
        opponents = {o: s for o, s in shares.items()
                     if include_mirror or o != deck}
        weight = sum(opponents.values())
        if weight <= 0:
            continue
        expected = 0.0
        variance = 0.0
        games = 0
        thin = 0
        for opponent, share in opponents.items():
            wr, var, n = win_rate(model, deck, opponent, k, mode, overrides)
            w = share / weight
            expected += w * wr
            # Variance of a weighted mean of independent matchups. The shares
            # are the caller's assumption, so they carry no uncertainty here.
            variance += (w ** 2) * var
            games += n
            # A hand-set matchup is no longer thin. However few games sit
            # behind it, the number in use is not one of them.
            if (opponent != deck and n < THIN
                    and (deck, opponent) not in overrides):
                thin += 1
        margin = Z * math.sqrt(variance) * 100
        results.append({
            "deck_name": deck,
            "expected_win_rate": round(expected, 2),
            "ci_low": round(max(0.0, expected - margin), 2),
            "ci_high": round(min(100.0, expected + margin), 2),
            "share_of_field": round(100 * shares[deck] / total, 1),
            "games": games,
            "thin_matchups": thin,
        })
    results.sort(key=lambda r: -r["expected_win_rate"])
    assign_groups(results)
    return results


def assign_groups(results: list) -> None:
    """Group decks the data cannot tell apart.

    Walk down the ranking and keep adding decks while their interval still
    reaches the group leader's lower bound. Inside a group the order is noise.
    """
    group = 0
    floor = float("inf")
    for r in results:
        if r["ci_high"] < floor:
            group += 1
            floor = r["ci_low"]
        r["group"] = group


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("matchups", help="data.json snapshot or Trainer Hill CSV export")
    p.add_argument("shares_csv", help="CSV of deck_name,meta_share")
    p.add_argument("-o", "--output", help="write results to this CSV")
    p.add_argument("-k", "--shrink", type=float, default=20.0,
                   help="regression strength in pseudo decisive games "
                        "(default: 20; 0 for raw Trainer Hill rates)")
    p.add_argument("--ties", choices=sorted(TIE_MODES), default="ignore",
                   help="how a tie counts (default: ignore)")
    p.add_argument("--no-mirror", action="store_true",
                   help="exclude mirror matches from the field")
    p.add_argument("--override", action="append", default=[],
                   metavar="DECK:OPPONENT=PCT",
                   help="set one matchup's win rate by hand, for example "
                        "dragapult-ex:slowking-scr=55. The reverse pairing "
                        "takes the complement. Repeatable.")
    args = p.parse_args()

    matchups = load_matchups(args.matchups)
    shares = load_shares(args.shares_csv)
    overrides = parse_overrides(args.override)

    decks_with_data = {d for pair in matchups for d in pair}
    unknown = sorted(set(shares) - decks_with_data)
    if unknown:
        print(f"Warning: no matchup data for {unknown} -- every matchup for "
              f"these sits at 50%.", file=sys.stderr)

    results = expected_win_rates(matchups, shares, args.shrink,
                                 include_mirror=not args.no_mirror,
                                 mode=args.ties, overrides=overrides)

    total = sum(shares.values())
    print(f"Field: {len(shares)} decks, shares total {total:.2f} (normalized)\n"
          f"Win rate: {TIE_MODES[args.ties]['formula']} · regression k = "
          f"{args.shrink:g}", file=sys.stderr)
    for (deck, opponent), rate in sorted(overrides.items()):
        print(f"Hand-set: {deck} vs {opponent} = {rate:g}%", file=sys.stderr)
    print(file=sys.stderr)

    header = (f"{'deck_name':30s} {'exp_wr':>7s} {'95% interval':>16s} "
              f"{'share':>7s} {'games':>7s} {'thin':>5s}")
    print(header)
    print("-" * len(header))
    last_group = None
    for r in results:
        if last_group is not None and r["group"] != last_group:
            print("-" * len(header))   # the data can tell these apart
        last_group = r["group"]
        interval = f"{r['ci_low']:.1f} - {r['ci_high']:.1f}"
        print(f"{r['deck_name']:30s} {r['expected_win_rate']:6.2f}% "
              f"{interval:>16s} {r['share_of_field']:6.1f}% "
              f"{r['games']:7d} {r['thin_matchups']:5d}")

    groups = results[-1]["group"] if results else 0
    print(f"\nA rule separates groups the data can tell apart. "
          f"{groups} group(s). Inside a group the order is noise.",
          file=sys.stderr)

    if args.output:
        with open(args.output, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(results[0]))
            w.writeheader()
            w.writerows(results)
        print(f"\nWrote {args.output}", file=sys.stderr)


if __name__ == "__main__":
    main()
