-- Token-per-minute reservation (sliding window), executed atomically.
-- KEYS[1]: ZSET reservation ID -> admission time (ms); KEYS[2]: HASH reservation ID -> reserved tokens.
--          Both derive from the SHA-256 of the gateway key ID (never the API secret).
-- ARGV: token limit, window milliseconds, unique reservation ID, tokens to reserve.
-- Returns 0 when reserved, -1 when the request alone exceeds the limit, otherwise retry-after milliseconds.
-- Redis TIME prevents different gateway clocks from changing the window.
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local limit = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local tokens = tonumber(ARGV[4])
local expired = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', now - window)
for _, id in ipairs(expired) do
    redis.call('HDEL', KEYS[2], id)
end
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - window)
if tokens > limit then
    return -1
end
local members = redis.call('ZRANGE', KEYS[1], 0, -1, 'WITHSCORES')
local amounts = {}
local used = 0
for i = 1, #members, 2 do
    local amount = tonumber(redis.call('HGET', KEYS[2], members[i]) or '0')
    amounts[#amounts + 1] = {tonumber(members[i + 1]), amount}
    used = used + amount
end
if used + tokens > limit then
    -- Earliest time at which enough old reservations leave the window.
    local need = used + tokens - limit
    local freed = 0
    for _, item in ipairs(amounts) do
        freed = freed + item[2]
        if freed >= need then
            return math.max(1, item[1] + window - now)
        end
    end
    return window
end
redis.call('ZADD', KEYS[1], now, ARGV[3])
redis.call('HSET', KEYS[2], ARGV[3], tokens)
redis.call('PEXPIRE', KEYS[1], window)
redis.call('PEXPIRE', KEYS[2], window)
return 0
