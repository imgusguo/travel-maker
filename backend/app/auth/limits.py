"""Atomic fixed windows; in-flight username reservations prevent failure races."""
import secrets

from app.auth.security import digest

COUNTER = """
local count = tonumber(redis.call('GET',KEYS[1]) or '0')
if count >= tonumber(ARGV[1]) then return {0,redis.call('PTTL',KEYS[1])} end
local n=redis.call('INCR',KEYS[1])
if n==1 then redis.call('PEXPIRE',KEYS[1],ARGV[2]) end
return {1,redis.call('PTTL',KEYS[1])}
"""
RESERVE = """
if redis.call('EXISTS',KEYS[1])==0 then
 redis.call('HSET',KEYS[1],'failures',0,'pending',0,'window',ARGV[3])
 redis.call('PEXPIRE',KEYS[1],ARGV[2])
end
local used=tonumber(redis.call('HGET',KEYS[1],'failures'))+tonumber(redis.call('HGET',KEYS[1],'pending'))
if used>=tonumber(ARGV[1]) then return {0,redis.call('PTTL',KEYS[1]),''} end
redis.call('HINCRBY',KEYS[1],'pending',1)
return {1,redis.call('PTTL',KEYS[1]),redis.call('HGET',KEYS[1],'window')}
"""
FINISH = """
if redis.call('HGET',KEYS[1],'window')~=ARGV[1] then return 1 end
local pending=tonumber(redis.call('HGET',KEYS[1],'pending') or '0')
if pending>0 then redis.call('HINCRBY',KEYS[1],'pending',-1) end
if ARGV[2]=='1' then redis.call('HINCRBY',KEYS[1],'failures',1) end
return 1
"""


class Limits:
    def __init__(self, redis, prefix, reject):
        self.redis, self.prefix, self.reject = redis, prefix, reject

    def key(self, dimension, identity):
        return self.prefix + 'ratelimit:' + dimension + ':' + digest(str(identity))

    def count(self, dimension, identity, limit, seconds):
        result = self.redis.eval(COUNTER, 1, self.key(dimension, identity), limit, seconds*1000)
        if not result[0]:
            self.reject(max(1, (int(result[1])+999)//1000))

    def login_start(self, ip, normalized):
        self.count('login-ip', ip, 10, 900)
        key = self.key('login-user', normalized)
        result = self.redis.eval(RESERVE, 1, key, 5, 900000, secrets.token_hex(16))
        if not result[0]:
            self.reject(max(1, (int(result[1])+999)//1000))
        return key, result[2]

    def login_finish(self, reservation, failed):
        return self.redis.eval(FINISH, 1, reservation[0], reservation[1], int(failed))
