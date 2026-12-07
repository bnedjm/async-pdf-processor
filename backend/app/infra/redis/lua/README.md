# Lua scripts

Each `*.lua` file here is loaded by `app.infra.redis.scripts.ScriptRegistry` at startup.
The file name (without `.lua`) is the script name. The catalogue and the atomic effect of
each script are specified in [docs/04-data-model.md §6](../../../../../docs/04-data-model.md#6-lua-scripts).

**Rules:**

- Every key a script touches is passed in `KEYS[]`. Scripts never build key names, which
  keeps them compatible with ACL key patterns and with future hash-tag sharding.
- Time comes from `redis.call('TIME')`, never from the caller's clock.
- Every branch is covered by `tests/integration/lua/` against a real Redis 7.
