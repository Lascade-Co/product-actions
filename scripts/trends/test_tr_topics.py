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
        return {'topics': ['Fujairah tanker rescue', 'Fujairah tanker rescue']
                + [f'Rotterdam port terminal {i} closure' for i in range(20)]}
    extra = expand(desk, [{'title': 'open tanker fire'}], [{'title': 'recent closure', 'publishedAt': '2026-12-04T10:00:00Z'}, {'title': 'old accident', 'publishedAt': '2026-11-01T10:00:00Z'}], NOW, generate)
    assert len(extra) == 10 and len(set(extra)) == 10
    assert desk.saved[3] == '2026-12-08T12:00:00Z'
    assert active_topics(['seed'], desk)[0] == 'seed'
    assert len(calls) == 1
    assert calls[0][1] == 'expansion' and 'recent closure' in calls[0][0] and 'old accident' not in calls[0][0]


NOISE = ['football results', 'Port Vale fires coach', 'Titanic sinking anniversary',
         'history of ship collisions', 'shipping stocks hit record high',
         'tanker market forecast', 'viral ship fire video', 'maritime news today',
         'ship accident compilation', 'trending ship videos', 'ship collision videos',
         'tanker fire footage', 'ship sinking caught on camera']
UPDATES = ['Fujairah tanker fire', 'Panama Canal transit delays', 'Rotterdam port reopening']


def test_expansion_filters_before_capping_and_saving():
    from tr_topics import expand
    desk = Desk()
    raw = NOISE + UPDATES + ['  FUJAIRAH   tanker fire ']
    assert expand(desk, [], [], NOW, lambda prompt, task: {'topics': raw}) == UPDATES
    assert desk.saved[2] == UPDATES


def test_cached_expansions_are_rechecked_without_filtering_seeds():
    from tr_topics import active_topics
    desk = Desk()
    desk.put('topics', 'active', NOISE + UPDATES)
    seeds = ['Suez Canal transit', 'shadow fleet tanker']
    assert active_topics(seeds, desk) == seeds + UPDATES
