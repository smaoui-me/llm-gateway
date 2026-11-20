-- Both buckets are checked and updated atomically. All workers use Redis time.
local policy = ARGV[1]
local rpm = tonumber(ARGV[2])
local tpm = tonumber(ARGV[3])
local request_cap = tonumber(ARGV[4])
local token_cap = tonumber(ARGV[5])
local cost = tonumber(ARGV[6])
local time = redis.call('TIME')
local now = tonumber(time[1]) * 1000 + math.floor(tonumber(time[2]) / 1000)
local state = redis.call('HMGET', KEYS[1], 'policy', 'requests', 'tokens', 'updated')
if state[1] and state[1] ~= policy then
    return {-1, 0, 0, 0}
end
local requests = request_cap
local tokens = token_cap
if state[1] then
    local previous = tonumber(state[4])
    now = math.max(now, previous)
    local elapsed = now - previous
    requests = math.min(request_cap, tonumber(state[2]) + elapsed * rpm / 60000)
    tokens = math.min(token_cap, tonumber(state[3]) + elapsed * tpm / 60000)
end
local allowed = 0
local retry_ms = 0
if requests >= 1 and tokens >= cost then
    requests = requests - 1
    tokens = tokens - cost
    allowed = 1
else
    retry_ms = math.ceil(math.max((1 - requests) * 60000 / rpm,
                                 (cost - tokens) * 60000 / tpm, 0))
end
redis.call('HSET', KEYS[1], 'policy', policy, 'requests', requests,
           'tokens', tokens, 'updated', now)
-- Expire only after enough idle time to refill both buckets completely.
local ttl_ms = math.ceil(2 * math.max(request_cap * 60000 / rpm,
                                     token_cap * 60000 / tpm))
redis.call('PEXPIRE', KEYS[1], ttl_ms)
return {allowed, math.floor(requests), math.floor(tokens), retry_ms}
