"""Shared V4/V5 tabular learner. No simulator imports."""

import numpy as np


class TabularQ:
    def __init__(self, seed, actions):
        self.rng = np.random.default_rng(seed)
        self.actions = actions
        self.table = {}

    def choose(self, state, fallback, training=False):
        values = self.table.get(state)
        if training and self.rng.random() < 0.25:
            return int(self.rng.integers(self.actions))
        if values is None or values[fallback] == max(values):
            return fallback
        return int(np.argmax(values))

    def update(self, state, action, reward, after, done):
        values = self.table.setdefault(state, np.zeros(self.actions))
        future = (
            0 if done else max(self.table.setdefault(after, np.zeros(self.actions)))
        )
        values[action] += 0.3 * (reward + 0.95 * future - values[action])
