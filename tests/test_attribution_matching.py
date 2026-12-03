import unittest

from service.domain import attribution


class MaximumMatchingOrder(unittest.TestCase):
    def match(self, window_count, edges, dwell_count):
        return attribution.lexicographic_maximum(window_count, edges, dwell_count)

    def occupied(self, match):
        return tuple(0 if partner is None else 1 for partner in match)

    def test_every_dwell_used_at_most_once_and_window_claims_one(self):
        edges = {0: {0, 1}, 1: {0, 1}}
        match = self.match(2, edges, 2)
        self.assertEqual(sorted(partner for partner in match if partner is not None), [0, 1])
        self.assertEqual(len(match), 2)

    def test_tie_prefers_the_later_exposure_window(self):
        # Window 0 is the later exposure. One shared dwell must go to window 0.
        edges = {0: {0}, 1: {0}}
        self.assertEqual(self.occupied(self.match(2, edges, 1)), (1, 0))

    def test_cardinality_beats_window_priority(self):
        # Giving the shared dwell to window 0 would leave window 1 unmatched; the
        # fuller matching (both windows occupied) must win regardless of priority.
        edges = {0: {0}, 1: {0, 1}}
        self.assertEqual(self.occupied(self.match(2, edges, 2)), (1, 1))

    def test_later_window_occupied_when_cardinality_ties(self):
        # Both maximum matchings fill two windows; the one occupying w3 (later
        # exposure) rather than w4 must be chosen.
        edges = {0: {0, 2}, 1: {3}, 2: {1, 2}, 3: {0, 1, 3}, 4: {0, 2}, 5: {1}}
        self.assertEqual(self.occupied(self.match(6, edges, 4)), (1, 1, 1, 1, 0, 0))

    def test_disjoint_windows_match_independently(self):
        edges = {0: {0}, 1: {1}, 2: set()}
        self.assertEqual(self.occupied(self.match(3, edges, 2)), (1, 1, 0))

    def test_no_edges_yields_no_pairs(self):
        self.assertEqual(self.match(2, {0: set(), 1: set()}, 2), [None, None])

    def test_empty_graph(self):
        self.assertEqual(self.match(0, {}, 0), [])


if __name__ == "__main__":
    unittest.main()
