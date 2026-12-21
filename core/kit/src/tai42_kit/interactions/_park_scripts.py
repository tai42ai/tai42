"""The Lua scripts of the park index's guarded writes: each checks what it depends on and writes in one atomic step.

A script's literal ``expected`` is the barrier field that stands while the barrier does, its literal ``deadlines`` the
field holding each entry id's deadline, its literal ``waiters`` the field listing who waits for the step's end, its
literal ``under`` the chain key the step's run was dispatched under, empty for none. A waiter's pointer names the step
that lists it as that step's thread and id (JSON); its key is the prefix the script is given and the waiter's chain key,
since which waiters a step has is read inside the script.
"""

from __future__ import annotations

from typing import Final

# Compare-and-expire the lease: renews only while the stored token is still this holder's.
RENEW_SCRIPT: Final[str] = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('expire', KEYS[1], ARGV[2])
end
return 0
"""

# Compare-and-delete the lease: a stale holder can never drop a reclaimer's lease.
RELEASE_SCRIPT: Final[str] = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""

# What a script that ends a step returns where it wrote nothing.
STEP_END_LEASE_LOST: Final[int] = 0
STEP_END_FIELDS_UNREAD: Final[int] = 2

# Whether a step may end, guarded by the caller's lease token and by the barrier fields the caller read; one part
# of a script, which goes on only where it may. Its keys and arguments are those of `_END_STEP`.
_STEP_MAY_END: Final[str] = f"""
if redis.call('get', KEYS[1]) ~= ARGV[1] then
    return {STEP_END_LEASE_LOST}
end
if ARGV[10] ~= '' then
    local read = {{expected = true, deadlines = true, waiters = true, under = true, hands_on = true}}
    for _, name in ipairs(cjson.decode(ARGV[10])) do
        read[name] = true
    end
    for _, name in ipairs(redis.call('hkeys', KEYS[2])) do
        local answer = string.sub(name, 1, 7) == 'output:'
        if string.sub(name, 1, #ARGV[9]) == ARGV[9] and not answer and not read[name] then
            return {STEP_END_FIELDS_UNREAD}
        end
    end
end
"""

# End a step; one part of a script, after `_STEP_MAY_END`. KEYS: lease, barrier, resolution record, run-resolution
# index, live set, then every member entry. ARGV: token, TTL, tombstone, resolution, value, the prefix of the waiters'
# pointers, step id, member ids (JSON), the prefix of the fields the end depends on, the names read under it (JSON, ''
# where the end depends on none), the step as a pointer names it, the driver's notes ('' for none). A member's key
# keeps the longer of its remaining life and the TTL. Leaves in `waiters` those of the step and in `under` its run's
# chain key; its record lists the waiters where the step ended, and none where the run waits on in another step. A
# pointer that names the step goes with it.
_END_STEP: Final[str] = """
local waiters = redis.call('hget', KEYS[2], 'waiters') or '[]'
local under = redis.call('hget', KEYS[2], 'under') or ''
for _, each in ipairs(cjson.decode(waiters)) do
    local pointer = ARGV[6] .. cjson.decode(each).routing.chain_key
    if redis.call('get', pointer) == ARGV[11] then
        redis.call('del', pointer)
    end
end
local members = #cjson.decode(ARGV[8])
local ttl = tonumber(ARGV[2])
for i = 6, 5 + members do
    redis.call('set', KEYS[i], ARGV[3], 'EX', math.max(ttl, redis.call('ttl', KEYS[i])))
end
redis.call('del', KEYS[3])
redis.call('hset', KEYS[3], 'resolution', ARGV[4], 'value', ARGV[5], 'under', under,
    'waiters', ARGV[4] == 'suspended' and '[]' or waiters)
if ARGV[12] ~= '' then
    redis.call('hset', KEYS[3], 'notes', ARGV[12])
end
redis.call('expire', KEYS[3], ttl)
redis.call('hset', KEYS[4], ARGV[7], ARGV[8])
redis.call('expire', KEYS[4], ttl)
redis.call('srem', KEYS[5], ARGV[7])
redis.call('del', KEYS[2])
redis.call('del', KEYS[1])
"""

# Whether every other step a park depends on stands; one part of a script, before its first write. The script's
# last KEYS are the other steps' barriers, its last ARGV the list of them (JSON), each with its field, value pairs,
# and, where an entry of the park waits for it, that entry's id and position and the latest deadline it may take ('' for
# none). Returns the negated position of the first one that is gone and must stand, and leaves in `depended_ttl` the
# longest remaining life among those depended on, in seconds rounded up, in `waited` the deadlines of each step an
# entry waits for, and in `entry_ttls` its life, by the entry's position.
_OTHER_STEPS_STAND: Final[str] = """
local others = cjson.decode(ARGV[#ARGV])
local other_keys = #KEYS - #others
local depended_ttl = 0
local waited, entry_ttls = {}, {}
for i, other in ipairs(others) do
    local barrier = KEYS[other_keys + i]
    local stands = redis.call('hexists', barrier, 'expected') == 1
    if other.must_stand and not stands then
        return -i
    end
    if stands and (other.must_stand or other.deadline_for ~= '') then
        local life = math.ceil(redis.call('pttl', barrier) / 1000)
        depended_ttl = math.max(depended_ttl, life)
        if other.deadline_for ~= '' then
            waited[i] = cjson.decode(redis.call('hget', barrier, 'deadlines'))
            entry_ttls[other.entry] = life
        end
    end
end
"""

# Write the fields of every other step that stands; the last part of a script that holds `_OTHER_STEPS_STAND`.
_WRITE_OTHER_STEPS: Final[str] = """
for i, other in ipairs(others) do
    local barrier = KEYS[other_keys + i]
    if redis.call('hexists', barrier, 'expected') == 1 then
        for at = 1, #other.fields, 2 do
            redis.call('hset', barrier, other.fields[at], other.fields[at + 1])
        end
    end
end
return 1
"""

# The list of waiters with one more, unless one of its chain key is on it already. A waiter is kept as the text it was
# encoded to: cjson writes an empty list back as an empty object.
_WITH_WAITER: Final[str] = """
local function with_waiter(listed, chain_key, waiter)
    if chain_key == '' then
        return listed
    end
    local held = cjson.decode(listed)
    for _, each in ipairs(held) do
        if cjson.decode(each).routing.chain_key == chain_key then
            return listed
        end
    end
    held[#held + 1] = waiter
    return cjson.encode(held)
end
"""

# Point each listed waiter at the step that lists it, for `life` seconds.
_POINT_WAITERS: Final[str] = """
local function point_waiters(listed, prefix, step, life)
    for _, each in ipairs(cjson.decode(listed)) do
        redis.call('set', prefix .. cjson.decode(each).routing.chain_key, step, 'EX', life)
    end
end
"""

# Grow the pointers of the waiters the barrier `KEYS[at]` lists to `life` seconds, never shrinking one.
_KEEP_POINTERS: Final[str] = """
local function keep_pointers(at, prefix, life)
    for _, each in ipairs(cjson.decode(redis.call('hget', KEYS[at], 'waiters') or '[]')) do
        redis.call('expire', prefix .. cjson.decode(each).routing.chain_key, life, 'GT')
    end
end
"""

# Write a step: its barrier, its live-set membership and its entries; one part of a script, after `_OTHER_STEPS_STAND`,
# `_WITH_WAITER` and `_POINT_WAITERS`, whose keys and arguments start after the script's first `keys_before` and
# `args_before`, and which holds in `waiters` those the step takes on and in `under` its run's chain key. KEYS: barrier,
# live set, then every entry. ARGV: step id, barrier TTL, the chain key of one more waiter ('' for none), that waiter,
# the deadlines (JSON), `under` for a step that takes on none, the prefix of the waiters' pointers, the step as a
# pointer names it, each entry's value and TTL, then the barrier's other field, value pairs. The barrier and the live
# set last at least `depended_ttl`. An entry that waits for another step takes that step's latest deadline, read here,
# and lasts as long.
_WRITE_STEP: Final[str] = """
local barrier, live = KEYS[keys_before + 1], KEYS[keys_before + 2]
local barrier_ttl = math.max(tonumber(ARGV[args_before + 2]), depended_ttl)
local deadlines = cjson.decode(ARGV[args_before + 5])
for i, theirs in pairs(waited) do
    local latest = nil
    for _, deadline in pairs(theirs) do
        if deadline ~= cjson.null and (latest == nil or tonumber(deadline) > tonumber(latest)) then
            latest = deadline
        end
    end
    local at_most = others[i].at_most
    if at_most ~= '' and (latest == nil or tonumber(latest) > tonumber(at_most)) then
        latest = at_most
    end
    deadlines[others[i].deadline_for] = latest or cjson.null
end
local at = args_before + 9
for i = keys_before + 3, other_keys do
    local ttl = math.max(tonumber(ARGV[at + 1]), entry_ttls[i - keys_before - 2] or 0)
    redis.call('set', KEYS[i], ARGV[at], 'EX', ttl)
    at = at + 2
end
local listed = with_waiter(waiters, ARGV[args_before + 3], ARGV[args_before + 4])
redis.call('hset', barrier, 'deadlines', cjson.encode(deadlines), 'waiters', listed, 'under', under)
point_waiters(listed, ARGV[args_before + 7], ARGV[args_before + 8], barrier_ttl)
for i = at, #ARGV - 1, 2 do
    redis.call('hset', barrier, ARGV[i], ARGV[i + 1])
end
redis.call('expire', barrier, barrier_ttl)
redis.call('sadd', live, ARGV[args_before + 1])
-- NX sets a TTL on a new set; GT only ever extends one (GT alone never sets a TTL).
redis.call('expire', live, barrier_ttl, 'NX')
redis.call('expire', live, barrier_ttl, 'GT')
"""

# End a step atomically. Returns the step's waiters and its run's chain key on the write.
FINALIZE_SCRIPT: Final[str] = f"{_STEP_MAY_END}{_END_STEP}return {{waiters, under}}\n"

# Park a step atomically, and write onto the other steps. KEYS and ARGV: the step's, then the other steps'.
# Returns 1 on the write, or what `_OTHER_STEPS_STAND` returns.
PERSIST_SCRIPT: Final[str] = (
    f"{_OTHER_STEPS_STAND}{_WITH_WAITER}{_POINT_WAITERS}local keys_before, args_before = 0, 0\n"
    f"local waiters = redis.call('hget', KEYS[1], 'waiters') or '[]'\n"
    f"local under = redis.call('hget', KEYS[1], 'under') or ARGV[6]{_WRITE_STEP}{_WRITE_OTHER_STEPS}"
)

# End a step and park another atomically, the ended one first, so the two may be one step id; whoever waited for the
# one waits for the other, whose run is the same. KEYS and ARGV: the end's, then the park's. Returns 1 on the write.
REPLACE_SCRIPT: Final[str] = (
    f"{_STEP_MAY_END}{_OTHER_STEPS_STAND}{_WITH_WAITER}{_POINT_WAITERS}{_END_STEP}"
    f"local keys_before, args_before = 5 + members, 12{_WRITE_STEP}{_WRITE_OTHER_STEPS}"
)

# Grow the TTLs of a step's barrier, of its waiters' pointers and of its thread's live set, never shrinking one, while
# the barrier exists. KEYS: barrier, live set. ARGV: the TTL, the prefix of the pointers. Returns 0 when the barrier is
# gone.
EXTEND_STEP_SCRIPT: Final[str] = (
    _KEEP_POINTERS
    + """
if redis.call('hexists', KEYS[1], 'expected') == 0 then
    return 0
end
redis.call('expire', KEYS[1], ARGV[1], 'GT')
redis.call('expire', KEYS[2], ARGV[1], 'GT')
keep_pointers(1, ARGV[2], ARGV[1])
return 1
"""
)

# Write fields onto a barrier only while it still exists (never resurrects an expired or
# finalized one). ARGV: field, value pairs.
SET_BARRIER_FIELDS_SCRIPT: Final[str] = """
if redis.call('hexists', KEYS[1], 'expected') == 0 then
    return 0
end
redis.call('hset', KEYS[1], unpack(ARGV))
return 1
"""

# Add a waiter to the live step of `KEYS[1]` with its pointer, which lasts as long as the barrier, unless a member it
# is nested in is open: the step would wait for the waiter and the waiter for it. `nested_in` holds the zero-based
# positions (JSON) of the members it is nested in, whose answer fields start at `ARGV[fields_at]`. Returns the
# position that refuses it, with nothing written, else nil.
_ADD_WAITER: Final[str] = (
    _WITH_WAITER
    + _POINT_WAITERS
    + """
local function add_waiter(chain_key, waiter, prefix, step, nested_in, fields_at)
    if chain_key == '' then
        return nil
    end
    for _, position in ipairs(cjson.decode(nested_in)) do
        if redis.call('hexists', KEYS[1], ARGV[fields_at + position]) == 0 then
            return position
        end
    end
    local listed = with_waiter(redis.call('hget', KEYS[1], 'waiters') or '[]', chain_key, waiter)
    redis.call('hset', KEYS[1], 'waiters', listed)
    point_waiters(listed, prefix, step, math.max(1, redis.call('ttl', KEYS[1])))
    return nil
end
"""
)

# What a script that buffers an answer returns where the member holds a different one.
MEMBER_ANSWERED: Final[int] = 0

# Buffer one member's answer, unless it holds a different one, add whoever gives it and waits to the step's
# waiters, and read which members are still open, all in one step: of concurrent answers only the last one written
# sees the step complete. Writes only while the barrier still exists, and nothing where the waiter is refused.
# ARGV: the member's answer field, its value, the waiter's chain key ('' for none), the waiter, the prefix of the
# waiters' pointers, the step as a pointer names it, the zero-based positions of the other members it is nested in
# (JSON), then every member's answer field. Returns the zero-based positions of the members still open, nil when the
# barrier is gone, `MEMBER_ANSWERED`, or -1 less the position of the member that refuses the waiter; the last two
# write nothing.
BUFFER_SCRIPT: Final[str] = (
    _ADD_WAITER
    + f"""
if redis.call('hexists', KEYS[1], 'expected') == 0 then
    return nil
end
local held = redis.call('hget', KEYS[1], ARGV[1])
if held and held ~= ARGV[2] then
    return {MEMBER_ANSWERED}
end
local refused_by = add_waiter(ARGV[3], ARGV[4], ARGV[5], ARGV[6], ARGV[7], 8)
if refused_by then
    return -1 - refused_by
end
redis.call('hset', KEYS[1], ARGV[1], ARGV[2])
local open = {{}}
for i = 8, #ARGV do
    if redis.call('hexists', KEYS[1], ARGV[i]) == 0 then
        open[#open + 1] = i - 8
    end
end
return open
"""
)

# Add a waiter to a live step with no answer. ARGV: the waiter's chain key, the waiter, the prefix of the waiters'
# pointers, the step as a pointer names it, the zero-based positions of the members it is nested in (JSON), then every
# member's answer field. Returns 0 on the write, nil when the barrier is gone, or -1 less the position of the member
# that refuses the waiter.
ADD_WAITER_SCRIPT: Final[str] = (
    _ADD_WAITER
    + """
if redis.call('hexists', KEYS[1], 'expected') == 0 then
    return nil
end
local refused_by = add_waiter(ARGV[1], ARGV[2], ARGV[3], ARGV[4], ARGV[5], 6)
return refused_by and -1 - refused_by or 0
"""
)

# Take a waiter off a live step, with its pointer. KEYS: barrier. ARGV: the waiter's chain key, the prefix of the
# waiters' pointers. Returns how many waiters the step has left, or nil, with nothing written, where the barrier is gone
# or lists no such waiter.
REMOVE_WAITER_SCRIPT: Final[str] = """
if redis.call('hexists', KEYS[1], 'expected') == 0 then
    return nil
end
local left, found = {}, false
for _, each in ipairs(cjson.decode(redis.call('hget', KEYS[1], 'waiters') or '[]')) do
    if cjson.decode(each).routing.chain_key == ARGV[1] then
        found = true
    else
        left[#left + 1] = each
    end
end
if not found then
    return nil
end
redis.call('hset', KEYS[1], 'waiters', #left == 0 and '[]' or cjson.encode(left))
redis.call('del', ARGV[2] .. ARGV[1])
return #left
"""

# Note on a step's record that a waiter is served and, with the last, what the platform delivers for the step. ARGV: the
# waiter's chain key, that value ('' for none). Returns 0 when the record is gone.
MARK_SERVED_SCRIPT: Final[str] = """
if redis.call('hexists', KEYS[1], 'resolution') == 0 then
    return 0
end
redis.call('hset', KEYS[1], 'served:' .. ARGV[1], '1')
if ARGV[2] ~= '' then
    redis.call('hset', KEYS[1], 'returned', ARGV[2])
end
return 1
"""

# Note what the platform delivers for a resolved step. KEYS: the step's resolution record. ARGV: the noted value.
# Returns 0 where the record is gone.
NOTE_RETURNED_SCRIPT: Final[str] = """
if redis.call('hexists', KEYS[1], 'resolution') == 0 then
    return 0
end
redis.call('hset', KEYS[1], 'returned', ARGV[1])
return 1
"""

# Grow an entry's, its barrier's, its waiters' pointers' and its thread's live set's TTLs, never shrinking one, and move
# the entry's deadline out, never earlier, while the entry still holds exactly the value the caller read. KEYS: entry,
# barrier, live set. ARGV: the entry value read, entry TTL, barrier TTL, entry id, the deadline ('' for none, which
# moves nothing), the prefix of the pointers. A key with no TTL is already unbounded and is left alone; a missing key
# has nothing to grow. Returns -1 when the entry changed since the read.
EXTEND_HORIZON_SCRIPT: Final[str] = (
    _KEEP_POINTERS
    + """
if redis.call('get', KEYS[1]) ~= ARGV[1] then
    return -1
end
local wanted = {tonumber(ARGV[2]), tonumber(ARGV[3]), tonumber(ARGV[3])}
for i = 1, 3 do
    local current = redis.call('ttl', KEYS[i])
    if current >= 0 and current < wanted[i] then
        redis.call('expire', KEYS[i], wanted[i])
    end
end
keep_pointers(2, ARGV[6], ARGV[3])
local stored = redis.call('hget', KEYS[2], 'deadlines')
if ARGV[5] ~= '' and stored then
    local deadlines = cjson.decode(stored)
    local held = deadlines[ARGV[4]]
    if held == nil or held == cjson.null or tonumber(held) < tonumber(ARGV[5]) then
        deadlines[ARGV[4]] = ARGV[5]
        redis.call('hset', KEYS[2], 'deadlines', cjson.encode(deadlines))
    end
end
return 1
"""
)

# Grow a detached tombstone's OWN TTL, never shrinking it, while it still holds exactly the value
# the caller read. A detached tombstone has no barrier and no live set, so only its own key moves.
# KEYS: entry. ARGV: the entry value read, entry TTL. Returns -1 when the entry changed since the
# read.
EXTEND_TOMBSTONE_SCRIPT: Final[str] = """
if redis.call('get', KEYS[1]) ~= ARGV[1] then
    return -1
end
local wanted = tonumber(ARGV[2])
local current = redis.call('ttl', KEYS[1])
if current >= 0 and current < wanted then
    redis.call('expire', KEYS[1], wanted)
end
return 1
"""
