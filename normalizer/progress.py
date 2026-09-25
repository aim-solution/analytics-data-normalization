"""Тонкий звіт фаз прогону. Rich лишається в CLI, рушій лише кличе callback."""


class Reporter:
    def __init__(self, fn=None, every=2_000):
        self.fn = fn
        self.every = max(int(every), 1)

    def phase(self, name, total=None):
        if self.fn:
            self.fn({"phase": name, "done": 0, "total": total})

    def step(self, name, done, total):
        if not self.fn:
            return
        if done in (1, total) or done % self.every == 0:
            self.fn({"phase": name, "done": done, "total": total})
