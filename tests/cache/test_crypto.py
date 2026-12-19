from helpers import HOST, TOKEN

from dopbase._cache.crypto import derive_cache_keys


def test_gives_each_host_and_token_its_own_store_key() -> None:
    a = derive_cache_keys(HOST, TOKEN)
    b = derive_cache_keys("https://other.dev", TOKEN)
    assert len(a.id) == 32
    assert int(a.id, 16) >= 0
    assert a.id != b.id
    assert TOKEN not in repr(a)
