-- One key per provider endpoint/model. Epoch fencing ignores stale completions.
local key = KEYS[1]
local op, signature = ARGV[1], ARGV[2]
local threshold, cooldown, lease = tonumber(ARGV[3]), tonumber(ARGV[4]), tonumber(ARGV[5])
local now_parts = redis.call('TIME')
local now = tonumber(now_parts[1]) * 1000 + math.floor(tonumber(now_parts[2]) / 1000)
local stored = redis.call('HGET', key, 'signature')
if stored and stored ~= signature then return {-1, 0} end
if not stored then
    -- Only admission may create state. A late completion must not resurrect it.
    if op ~= 'acquire' then return {1, 0} end
    redis.call('HSET', key, 'signature', signature, 'epoch', 0, 'failures', 0,
               'until', 0, 'generation', ARGV[6])
end
local generation = redis.call('HGET', key, 'generation')
local epoch = tonumber(redis.call('HGET', key, 'epoch'))
local until_ms = tonumber(redis.call('HGET', key, 'until'))
if op == 'acquire' then
    if until_ms > now then return {0, until_ms - now} end
    if until_ms > 0 then
        -- A single distributed recovery probe; a crashed probe expires by lease.
        epoch = epoch + 1
        redis.call('HSET', key, 'epoch', epoch, 'until', now + lease, 'probe', ARGV[6])
        return {2, epoch, generation}
    end
    return {1, epoch, generation}
end
-- A fresh key may reuse an epoch number, but never a generation token.
if ARGV[9] ~= generation then return {1, 0} end
if tonumber(ARGV[7]) ~= epoch then return {1, 0} end
local probe = redis.call('HGET', key, 'probe')
if probe and probe ~= ARGV[6] then return {1, 0} end
local outcome = ARGV[8]
if probe then
    redis.call('HDEL', key, 'probe')
    redis.call('HINCRBY', key, 'epoch', 1)
    if outcome == 'success' then
        redis.call('HSET', key, 'until', 0, 'failures', 0)
    elseif outcome == 'not_dispatched' then
        -- Remain recovery-eligible, not healthy. The next caller gets one probe.
        redis.call('HSET', key, 'until', 1)
    else
        redis.call('HSET', key, 'until', now + cooldown)
    end
elseif outcome == 'failure' then
    local failures = redis.call('HINCRBY', key, 'failures', 1)
    if failures >= threshold then
        redis.call('HSET', key, 'until', now + cooldown)
        redis.call('HINCRBY', key, 'epoch', 1)
    end
elseif outcome == 'success' then
    redis.call('HSET', key, 'failures', 0)
end
return {1, 0}
