import base64

from helpers import HOST, TOKEN, snapshot_of

from dopbase._cache.crypto import derive_cache_keys
from dopbase._cache.record import StoredState, decode_state, encode_state
from dopbase._http.snapshot import SecretEntry

STATE = StoredState(snapshot_of({"A": "secret"}), '"t"', 1_700_000_000.0)

# Written by node-sdk/src/crypto.ts `seal` and snapshot.ts `encodeState` for
# HOST and TOKEN, fetchedAt 1700000000123.
NODE_ID = "b116d0cf96de97d492a9c7e22f179518"
NODE_BLOB = base64.b64decode(
    "HR5PAPy2+PnbnuXQqcb/WMkABGcv7qhqHbcVtcX+08dI7yfGhwgvP4PoDZiLxlGn6tR3BdL+2zlH6GuSG4+IyEpf"
    "bIg6b44306BJ7adflnemglGagH8CtrmA9VwI6nBCUGMbw3W+1hnzZwvcyFlCR7SrjS9IFObIRufZlHnUWEpxJuSv"
    "ztZipAYYc2anncd9fCNQLKmlUwHECslUvYP7Y47+tPt2kzeT4SwcBYy9Wz4JlAT7JYei4JJqKMfysOczRXm3yw8L"
    "Uu8kVBnHR9DoW59jGaFs8e4VWUlzk6hPDaasu0OZivE03VMPLu/jvZFJM29rAIpezeqZVW6aoHZgcbGTiLXqs980"
    "K/Fm1O/Ymt0vjqMrUzNT5SQ5RA1b5GtGzKqmOzMT6Bnve/P+KL0B"
)


def test_round_trips() -> None:
    key = derive_cache_keys(HOST, TOKEN).key
    assert decode_state(key, encode_state(key, STATE)) == STATE


def test_reads_a_copy_the_node_sdk_wrote() -> None:
    keys = derive_cache_keys(HOST, TOKEN)
    state = decode_state(keys.key, NODE_BLOB)
    assert keys.id == NODE_ID
    assert state is not None
    assert state.fetched_at == 1_700_000_000.123
    assert state.etag == '"etag-1"'
    assert state.snapshot.entries == (
        SecretEntry("DATABASE_URL", "postgres://db"),
        SecretEntry("EMPTY", ""),
    )


def test_cant_be_read_with_another_token_or_host_or_after_tampering() -> None:
    key = derive_cache_keys(HOST, TOKEN).key
    blob = encode_state(key, STATE)
    assert decode_state(derive_cache_keys(HOST, "dbs_" + "b" * 43).key, blob) is None
    assert decode_state(derive_cache_keys("https://other.dev", TOKEN).key, blob) is None
    tampered = blob[:-1] + bytes([blob[-1] ^ 1])
    assert decode_state(key, tampered) is None
