-- Replace a still-active reservation with the provider-reported token usage (refund or extra charge).
-- KEYS[1]: reservation ZSET; KEYS[2]: amount HASH (same keys as token-window.lua).
-- ARGV: reservation ID, actual tokens. The admission time is kept, so the entry still expires
-- one window after admission. Returns 1 when adjusted, 0 when the reservation already expired.
if redis.call('ZSCORE', KEYS[1], ARGV[1]) then
    redis.call('HSET', KEYS[2], ARGV[1], tonumber(ARGV[2]))
    return 1
end
return 0
