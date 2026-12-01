import unittest

from crypto_super_radar.integrated_engine import _BoundedStateDict


class BoundedStateDictTests(unittest.TestCase):
    def test_evicts_oldest_entries(self):
        cache = _BoundedStateDict(3)
        for index in range(5):
            cache[f"asset-{index}"] = {"index": index}

        self.assertEqual(len(cache), 3)
        self.assertEqual(list(cache), ["asset-2", "asset-3", "asset-4"])
        self.assertNotIn("asset-0", cache)
        self.assertEqual(cache["asset-4"], {"index": 4})

    def test_refreshes_existing_key_before_eviction(self):
        cache = _BoundedStateDict(3)
        cache["a"] = 1
        cache["b"] = 2
        cache["c"] = 3
        cache["a"] = 10
        cache["d"] = 4

        self.assertEqual(list(cache), ["c", "a", "d"])
        self.assertEqual(cache["a"], 10)

    def test_caps_initial_values(self):
        cache = _BoundedStateDict(2, {"a": 1, "b": 2, "c": 3})

        self.assertEqual(len(cache), 2)
        self.assertEqual(list(cache), ["b", "c"])

    def test_bulk_update_cannot_bypass_cap(self):
        cache = _BoundedStateDict(2)
        cache.update({"a": 1, "b": 2, "c": 3})

        self.assertEqual(len(cache), 2)
        self.assertEqual(list(cache), ["b", "c"])

    def test_setdefault_and_inplace_union_preserve_cap(self):
        cache = _BoundedStateDict(2)
        cache.setdefault("a", 1)
        cache.setdefault("b", 2)
        cache.setdefault("c", 3)
        cache |= {"d": 4}

        self.assertEqual(len(cache), 2)
        self.assertEqual(list(cache), ["c", "d"])


if __name__ == "__main__":
    unittest.main()
