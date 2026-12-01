from crypto_super_radar.integrated_engine import _BoundedStateDict


def test_bounded_state_dict_evicts_oldest_entries():
    cache = _BoundedStateDict(3)
    for index in range(5):
        cache[f"asset-{index}"] = {"index": index}

    assert len(cache) == 3
    assert list(cache) == ["asset-2", "asset-3", "asset-4"]
    assert "asset-0" not in cache
    assert cache["asset-4"] == {"index": 4}


def test_bounded_state_dict_refreshes_existing_key_before_eviction():
    cache = _BoundedStateDict(3)
    cache["a"] = 1
    cache["b"] = 2
    cache["c"] = 3
    cache["a"] = 10
    cache["d"] = 4

    assert list(cache) == ["c", "a", "d"]
    assert cache["a"] == 10


def test_bounded_state_dict_caps_initial_values():
    cache = _BoundedStateDict(2, {"a": 1, "b": 2, "c": 3})

    assert len(cache) == 2
    assert list(cache) == ["b", "c"]
