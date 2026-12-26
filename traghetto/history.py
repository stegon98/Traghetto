"""Cronologia indietro/avanti di un pannello."""

LIMIT = 100


class History:
    def __init__(self):
        self.paths = []
        self.index = -1
        self.pending = None  # posizione richiesta e non ancora mostrata

    def move(self, step):
        """Ritorna il percorso a `step` passi (-1 indietro, 1 avanti), oppure None."""
        position = (self.index if self.pending is None else self.pending) + step
        if not 0 <= position < len(self.paths):
            return None
        self.pending = position
        return self.paths[position]

    def shown(self, path):
        """Da chiamare quando una cartella è stata davvero visualizzata."""
        if self.pending is not None and self.paths[self.pending] == path:
            self.index = self.pending
        elif self.index < 0 or self.paths[self.index] != path:
            del self.paths[self.index + 1:]
            self.paths.append(path)
            del self.paths[:-LIMIT]
            self.index = len(self.paths) - 1
        self.pending = None

    def failed(self):
        """La cartella richiesta non si apre più: la togliamo per non restare bloccati."""
        if self.pending is not None and self.pending != self.index:
            del self.paths[self.pending]
            if self.pending < self.index:
                self.index -= 1
        self.pending = None

    @property
    def can_back(self):
        return self.index > 0

    @property
    def can_forward(self):
        return self.index < len(self.paths) - 1
