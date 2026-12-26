#!/usr/bin/env bash
# Contract smoke test against any base URL. The target must run with EVAL_HOOKS=1 for the hook checks.
#
#   tests/smoke.sh https://gateway.example.com
#
# It creates two throwaway teams through the eval hook (one normal, one with rpm=1 to prove 429s).
set -euo pipefail

BASE="${1:-http://127.0.0.1:8000}"
BASE="${BASE%/}"
PASSED=0
fail() { echo "FAIL: $*" >&2; exit 1; }
pass() { PASSED=$((PASSED + 1)); echo "ok   $*"; }
status_of() { curl -s -o /dev/null -w '%{http_code}' "$@"; }
json_field() { python3 -c "import json,sys; print(json.load(sys.stdin)$1)"; }

# --- liveness -----------------------------------------------------------------
[ "$(status_of "$BASE/health")" = "200" ] || fail "/health"
pass "health answers 200"
[ "$(status_of "$BASE/ready")" = "200" ] || fail "/ready (Postgres or Redis is down)"
pass "ready reports both stores"

# --- auth and bodies ------------------------------------------------------------
CHAT="$BASE/v1/chat/completions"
JSON='content-type: application/json'
[ "$(status_of -X POST "$CHAT" -H "$JSON" -d '{"messages":[{"role":"user","content":"hi"}]}')" = "401" ] \
  || fail "missing key should be 401"
pass "missing key is 401"
[ "$(status_of -X POST "$CHAT" -H "$JSON" -H 'authorization: Bearer tk_wrong' -d '{}')" = "401" ] \
  || fail "wrong key should be 401"
pass "wrong key is 401"

ADMIN_KEY_CREATE=$(curl -s -X POST "$BASE/api/eval/team" -H "$JSON" -d '{"rpm":600}')
KEY=$(echo "$ADMIN_KEY_CREATE" | json_field '["api_key"]') || fail "/api/eval/team did not return a key (is EVAL_HOOKS=1?)"
AUTH="authorization: Bearer $KEY"
[ "$(status_of -X POST "$CHAT" -H "$JSON" -H "$AUTH" -d '{"messages":[]}')" = "400" ] || fail "empty messages should be 400"
pass "malformed body is an OpenAI-style 400"

# --- routing, streaming and the hooks ------------------------------------------------
BODY=$(curl -s -X POST "$CHAT" -H "$JSON" -H "$AUTH" \
  -d '{"model":"auto","messages":[{"role":"user","content":"Say ok."}]}')
echo "$BODY" | json_field '["choices"][0]["message"]' >/dev/null || fail "auto model returned no choices"
pass "model auto routes by team policy"

STREAM=$(curl -s -N -X POST "$CHAT" -H "$JSON" -H "$AUTH" \
  -d '{"model":"auto","stream":true,"messages":[{"role":"user","content":"Say ok."}]}')
echo "$STREAM" | grep -q '^data: \[DONE\]' || fail "stream did not end with [DONE]"
pass "stream is SSE and ends with [DONE]"

PROVIDERS=$(curl -s "$BASE/api/eval/providers" | json_field '["providers"]') || fail "/api/eval/providers"
[ -n "$PROVIDERS" ] || fail "/api/eval/providers returned no names"
pass "eval providers lists the chaos names: $PROVIDERS"

# Find the provider a normal request uses, then fail exactly that one: the request must still succeed.
# no-cache: a cache hit reports provider "cache", and this probe must reach a real provider.
SERVED=$(curl -s -D /tmp/tomato-smoke-base.h -o /dev/null -X POST "$CHAT" -H "$JSON" -H "$AUTH" -H "cache-control: no-cache" \
  -d '{"model":"auto","messages":[{"role":"user","content":"Say ok."}]}'; \
  grep -i '^x-tomato-provider:' /tmp/tomato-smoke-base.h | tr -d '\r' | awk '{print $2}')
[ -n "$SERVED" ] || fail "could not read the provider a normal request uses"
CHAOS_RESPONSE=$(curl -s -D /tmp/tomato-smoke-chaos.h -o /dev/null -w '%{http_code}' -X POST "$CHAT" \
  -H "$JSON" -H "$AUTH" -H "x-tomato-chaos: fail-provider=$SERVED" \
  -d '{"model":"auto","messages":[{"role":"user","content":"Say ok."}]}')
[ "$CHAOS_RESPONSE" = "200" ] || fail "chaos header must still succeed through fallback (got $CHAOS_RESPONSE)"
grep -qi "^x-tomato-fallbacks: .*$SERVED:chaos" /tmp/tomato-smoke-chaos.h || fail "chaos fallback not recorded for $SERVED"
pass "chaos header fails $SERVED for one request and the request still succeeds"

# --- rate limits return 429 with Retry-After ----------------------------------------
LIMITED=$(curl -s -X POST "$BASE/api/eval/team" -H "$JSON" -d '{"rpm":1}' | json_field '["api_key"]')
LIMITED_AUTH="authorization: Bearer $LIMITED"
curl -s -o /dev/null -X POST "$CHAT" -H "$JSON" -H "$LIMITED_AUTH" -d '{"messages":[{"role":"user","content":"a"}]}'
THROTTLED=$(curl -s -D /tmp/tomato-smoke-429.h -o /dev/null -w '%{http_code}' -X POST "$CHAT" \
  -H "$JSON" -H "$LIMITED_AUTH" -d '{"messages":[{"role":"user","content":"b"}]}')
[ "$THROTTLED" = "429" ] || fail "second request over rpm=1 should be 429 (got $THROTTLED)"
grep -qi '^retry-after: [0-9]' /tmp/tomato-smoke-429.h || fail "429 must carry Retry-After"
pass "rate limit answers 429 with Retry-After"

# --- the response headers the dashboard relies on ----------------------------------
grep -qi '^x-tomato-trace-id' /tmp/tomato-smoke-chaos.h || fail "missing x-tomato-trace-id"
grep -qi '^x-tomato-prompt-version' /tmp/tomato-smoke-chaos.h || fail "missing x-tomato-prompt-version"
pass "trace id and prompt version headers are present"

rm -f /tmp/tomato-smoke-*.h
echo "smoke ok: $PASSED checks passed against $BASE"
