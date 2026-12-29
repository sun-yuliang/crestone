"""Draw the player by strength and experience, then the opponent by Elo gap."""

from collections import Counter
from math import sqrt, tanh
from random import choices

from .ratings import BASE, SCALE

PLACEMENT_PAIRS = 20


def estimate(rating, prior, games):
    """Blend a rolling prediction with the independent, order-invariant public fit."""
    if prior is None:
        return rating
    return rating + (prior - rating) * (0.1 + 0.9 / (1 + games / 2))


def forecasts(left, right, score):
    """Predict the next pairing strengths from pre-pair snapshots and left's score out of two."""
    a, b = estimate(*left), estimate(*right)

    # Reduce the evidence from opponents who are themselves being placed.
    def advance(mu, other, games, other_games, points):
        reliability = 1 / sqrt(1 + 8 / (4 + other_games))
        expected = 0.5 + 0.5 * tanh(reliability * (mu - other) / (2 * SCALE))
        gain = 48 + 520 / (1 + games / 4)
        return mu + max(-320, min(320, gain * reliability * (points / 2 - expected)))

    return advance(a, b, left[2], right[2], score), advance(b, a, right[2], left[2], 2 - score)


def base_weight(strength):
    """A small, bounded preference for higher ratings."""
    return 100 + max(-10, min(10, (strength - BASE) / 50))


def player_weights(strength, assigned):
    """Share a single placement bonus among eligible versions with few assignments."""
    base = {v: base_weight(mu) for v, mu in strength.items()}
    remaining = {v: max(0, PLACEMENT_PAIRS - assigned.get(v, 0)) for v in strength}
    # At most double the total weight. Below one full placement's worth of
    # remaining pairs, shrink the bonus instead of transferring it to a lone player.
    unit = sum(base.values()) / max(PLACEMENT_PAIRS, sum(remaining.values()))
    return {v: base[v] + unit * remaining[v] for v in strength}


def opponent_weight(gap):
    """Each 100-point step drops one unit through 300, then halves the weight."""
    step = int(abs(gap) // 100)
    return 4 - step if step < 4 else 0.5 ** (step - 3)


def choose_pair(ratings, priors, played, pending, full, *, draw=choices, weigh=player_weights):
    """Only settled pairs inform strength. Pending pairs count toward experience."""
    blocked = Counter(v for pair in full for v in pair)
    players = [v for v in ratings if blocked[v] < len(ratings) - 1]
    if not players:
        return None

    assigned = Counter()
    for (a, b), n in played.items():
        assigned[a] += n
        assigned[b] += n
    strength = {v: estimate(ratings[v], priors.get(v), 2 * assigned[v]) for v in players}
    for (a, b), n in pending.items():
        assigned[a] += n
        assigned[b] += n

    tickets = weigh(strength, assigned)
    anchor = draw(players, weights=[tickets[v] for v in players])[0]
    rivals = [v for v in players if v != anchor and (min(v, anchor), max(v, anchor)) not in full]
    weights = [opponent_weight(strength[anchor] - strength[v]) for v in rivals]
    rival = draw(rivals, weights=weights)[0]
    return min(anchor, rival), max(anchor, rival)
