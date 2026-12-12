from datetime import datetime, timezone

NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)


class Desk:
    def __init__(self): self.saved = None
    def get(self, ns, key, default=None): return self.saved[2] if self.saved else default
    def put(self, ns, key, value, expires_at=None): self.saved = (ns, key, value, expires_at)


def test_topics_expansion_keeps_seeds_bounds_phrases_and_expires_72h():
    from tr_topics import expand, active_topics
    desk = Desk()
    calls = []
    def generate(prompt, task):
        calls.append((prompt, task))
        return {'topics': ['tanker rescue', 'tanker rescue'] + [f'port {i}' for i in range(20)]}
    extra = expand(desk, [{'title': 'open tanker fire'}], [{'title': 'recent closure', 'publishedAt': '2026-12-04T10:00:00Z'}, {'title': 'old accident', 'publishedAt': '2026-11-01T10:00:00Z'}], NOW, generate)
    assert len(extra) == 10 and len(set(extra)) == 10
    assert desk.saved[3] == '2026-12-08T12:00:00Z'
    assert active_topics(['seed'], desk)[0] == 'seed'
    assert calls[0][1] == 'expansion' and 'recent closure' in calls[0][0] and 'old accident' not in calls[0][0]
