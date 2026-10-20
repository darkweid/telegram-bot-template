import pytest
import redis.exceptions as redis_exc

from tests.fakes import redis as fake_redis_module
from tests.fakes.redis import InMemoryRedis


async def test_a_failed_setex_costs_one_failure() -> None:
    """Tests count failures per client command: a setex that used up two
    would let the next real command through one failure early."""
    redis = InMemoryRedis()
    redis.fail_next_commands(2)
    for _ in range(2):
        with pytest.raises(redis_exc.ConnectionError):
            await redis.setex("key", 60, "value")
    assert await redis.setex("key", 60, "value") is True
    assert await redis.get("key") == "value"


async def test_sets_are_keys_like_any_other() -> None:
    """Code that deletes, counts or scans keys must see a set too, as it does
    against Redis."""
    redis = InMemoryRedis()
    await redis.sadd("members", 1, 2)
    assert await redis.exists("members") == 1
    assert (await redis.scan(match="mem*"))[1] == ["members"]
    assert await redis.delete("members") == 1
    assert await redis.smembers("members") == set()
    assert await redis.exists("members") == 0


@pytest.mark.parametrize(
    ("prepare", "misuse"),
    [
        ("set", "sadd"),
        ("set", "srem"),
        ("set", "smembers"),
        ("sadd", "get"),
    ],
)
async def test_a_command_on_a_key_of_another_type_is_refused(
    prepare: str, misuse: str
) -> None:
    """A fake that answered such a call would hide a key shared by two
    callers, which Redis refuses with WRONGTYPE."""
    redis = InMemoryRedis()
    if prepare == "set":
        await redis.set("key", "value")
    else:
        await redis.sadd("key", "value")
    args = () if misuse in {"get", "smembers"} else ("value",)
    with pytest.raises(redis_exc.ResponseError, match="^WRONGTYPE"):
        await getattr(redis, misuse)("key", *args)


async def test_set_replaces_a_set() -> None:
    """SET overwrites a key of any type in Redis."""
    redis = InMemoryRedis()
    await redis.sadd("key", "member")
    await redis.set("key", "value")
    assert await redis.get("key") == "value"


async def test_nx_and_xx_see_a_set_key() -> None:
    """Redis counts a key of any type as existing; a fake that saw only
    strings would let SET NX wipe a set and report a claim it never got."""
    redis = InMemoryRedis()
    await redis.sadd("key", "member")
    assert await redis.set("key", "value", nx=True) is None
    assert await redis.smembers("key") == {"member"}
    assert await redis.set("missing", "value", xx=True) is None
    assert await redis.exists("missing") == 0
    assert await redis.set("key", "value", xx=True) is True
    assert await redis.get("key") == "value"


async def test_a_set_keeps_its_ttl_and_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    """Code that gives a set a TTL reads it back and relies on the set going
    away; a fake that reported the set missing would hide both."""
    now = [100.0]
    monkeypatch.setattr(fake_redis_module, "_now", lambda: now[0])
    redis = InMemoryRedis()
    await redis.sadd("members", "a")
    assert await redis.pttl("members") == -1
    assert await redis.expire("members", 60) is True
    assert await redis.pttl("members") == 60_000
    assert await redis.ttl("members") == 60
    now[0] += 60
    assert await redis.pttl("members") == -2
    assert await redis.smembers("members") == set()
    assert await redis.exists("members") == 0


async def test_an_expired_set_is_gone_for_get_and_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key read after its deadline must be absent whatever command reads it
    first; a stale set made GET refuse the type and SCAN list it."""
    now = [100.0]
    monkeypatch.setattr(fake_redis_module, "_now", lambda: now[0])
    redis = InMemoryRedis()
    await redis.sadd("members", "a")
    await redis.expire("members", 60)
    now[0] += 60
    assert await redis.scan(match="members") == (0, [])
    await redis.sadd("other", "a")
    await redis.expire("other", 60)
    now[0] += 60
    assert await redis.get("other") is None


async def test_a_set_emptied_and_refilled_has_no_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Redis drops the timeout with the key once its last member goes, so a set
    filled again must not vanish at the old deadline."""
    now = [100.0]
    monkeypatch.setattr(fake_redis_module, "_now", lambda: now[0])
    redis = InMemoryRedis()
    await redis.sadd("members", "a")
    await redis.expire("members", 60)
    await redis.srem("members", "a")
    await redis.sadd("members", "b")
    now[0] += 60
    assert await redis.pttl("members") == -1
    assert await redis.smembers("members") == {"b"}
