#!/usr/bin/python3
"""Compact AI subscription usage collector for the mtx.agents Omarchy bar plugin.

- Antigravity: queries Google Cloud Code v1internal:loadCodeAssist,
  v1internal:fetchAvailableModels (live Gemini quota + reset time), and
  v1internal:retrieveUserQuotaSummary (Claude/GPT 3P quota + reset time).
- Claude: reads ~/.local/state/omarchy/agents/usage/claude.json when OAuth
  limits are present, otherwise falls back to Claude Desktop's local
  ~/.config/Claude/plan-usage-history.json (fh = 5h, sd = Weekly) and tier
  from ~/.claude.json.
- Codex, OpenCode: reads ~/.local/state/omarchy/agents/usage/*.json
  (including reset timestamps and Codex resetCredits + earliest expiry).
- --consume-codex-reset: redeems the earliest-expiring available Codex reset
  credit via `codex app-server` JSON-RPC (`account/rateLimitResetCredit/consume`).
Never logs or emits tokens, emails, or secrets.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import re
import select
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

CLOUD_CODE_BASE = "https://daily-cloudcode-pa.googleapis.com"
MAX_HTTP_BYTES = 262_144
HTTP_TIMEOUT = 8
USAGE_DIR = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state")) / "omarchy" / "agents" / "usage"
AGY_DIR = Path(os.environ.get("AGY_DIR") or (Path.home() / ".gemini" / "antigravity-cli"))
CONFIG_PATH = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "omarchy" / "agents-compact.json"
CLAUDE_DESKTOP_HISTORY = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "Claude" / "plan-usage-history.json"
CLAUDE_PROFILE = Path.home() / ".claude.json"


def clean_text(value: Any, limit: int = 64) -> str:
  text = str(value or "")
  text = re.sub(r"[\x00-\x1f\x7f\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", text).strip()
  return text[:limit]


def parse_iso(value: Any) -> str:
  if not isinstance(value, str) or not value.strip():
    return ""
  raw = value.strip()
  try:
    parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
      parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
  except ValueError:
    return ""


def iso_to_ms(iso: str) -> int:
  if not iso:
    return 0
  try:
    parsed = dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
      parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return int(parsed.timestamp() * 1000)
  except ValueError:
    return 0


def read_json_file(path: Path, max_bytes: int = 262_144) -> dict[str, Any]:
  try:
    raw = path.read_bytes()[:max_bytes]
    data = json.loads(raw.decode("utf-8", errors="replace"))
    return data if isinstance(data, dict) else {}
  except Exception:
    return {}


def http_post_json(endpoint: str, token: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
  req = urllib.request.Request(
    f"{CLOUD_CODE_BASE}/v1internal:{endpoint}",
    data=json.dumps(body or {}).encode("utf-8"),
    headers={
      "Authorization": f"Bearer {token}",
      "Content-Type": "application/json",
      "User-Agent": "antigravity",
    },
    method="POST",
  )
  with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
    raw = resp.read(MAX_HTTP_BYTES + 1)
    if len(raw) > MAX_HTTP_BYTES:
      raise ValueError("oversized response")
    data = json.loads(raw.decode("utf-8", errors="replace"))
    return data if isinstance(data, dict) else {}


def agy_token(agy_dir: Path, use_keyring: bool = True) -> str:
  data: dict[str, Any] = {}
  if use_keyring:
    try:
      raw = subprocess.check_output(
        ["secret-tool", "lookup", "service", "gemini", "username", "antigravity"],
        text=True, stderr=subprocess.DEVNULL, timeout=3,
      )
      parsed = json.loads(raw) if raw.strip() else {}
      if isinstance(parsed, dict):
        data = parsed
    except Exception:
      data = {}
  if not data:
    for candidate in (
      agy_dir / "antigravity-oauth-token",
      agy_dir / ".gemini" / "antigravity-cli" / "antigravity-oauth-token",
    ):
      if candidate.is_file():
        data = read_json_file(candidate)
        if data:
          break
  token = data.get("token") if isinstance(data.get("token"), dict) else {}
  return str(token.get("access_token") or data.get("access_token") or "")


def load_extra_agy_profiles() -> list[tuple[str, str, Path]]:
  """Load extra Antigravity profile directories from ~/.config/omarchy/agents-compact.json
  and auto-discover ~/.agy-profile-* directories."""
  cfg = read_json_file(CONFIG_PATH)
  raw_list = cfg.get("agyProfiles") if isinstance(cfg.get("agyProfiles"), list) else []
  seen: set[Path] = {AGY_DIR.resolve(), Path.home().resolve()}
  profiles: list[tuple[str, str, Path]] = []

  def add_entry(path_str: str, custom_name: str = "") -> None:
    p = Path(os.path.expanduser(path_str)).resolve()
    if p in seen:
      return
    seen.add(p)
    idx = len(profiles) + 2
    slug = re.sub(r"[^a-z0-9_-]+", "-", p.name.lower()).strip("-") or f"profile-{idx}"
    name = clean_text(custom_name, 28) if custom_name else f"Antigravity #{idx}"
    profiles.append((f"agy-{slug}", name, p))

  for entry in raw_list:
    if isinstance(entry, str) and entry.strip():
      add_entry(entry.strip())
    elif isinstance(entry, dict) and isinstance(entry.get("dir"), str) and entry["dir"].strip():
      add_entry(entry["dir"].strip(), str(entry.get("name") or ""))

  for cand in sorted(Path.home().glob(".agy-profile-*")):
    if cand.is_dir():
      add_entry(str(cand))

  return profiles


def used_fraction(remaining: Any) -> float | None:
  if remaining is None or isinstance(remaining, bool):
    return None
  try:
    val = float(remaining)
  except (TypeError, ValueError):
    return None
  if not math.isfinite(val):
    return None
  return round(max(0.0, min(1.0, 1.0 - val)), 4)


def extract_tier(assist: dict[str, Any]) -> str:
  for key in ("paidTier", "currentTier"):
    tier = assist.get(key)
    if isinstance(tier, dict):
      name = clean_text(tier.get("name"), 32)
      tid = clean_text(tier.get("id"), 32).lower()
      for word in ("ultra", "pro", "free"):
        if word in tid or word in name.lower():
          return word.capitalize()
      if name:
        return name
  return ""


def collect_agy(
  profile_id: str = "agy",
  display_name: str = "Antigravity",
  agy_dir: Path = AGY_DIR,
  use_keyring: bool = True,
) -> dict[str, Any]:
  item: dict[str, Any] = {
    "id": profile_id,
    "name": display_name,
    "tier": "",
    "status": "",
    "resetCredits": 0,
    "resetCreditExpiresAtMs": 0,
    "limits": [],
  }
  token = agy_token(agy_dir, use_keyring=use_keyring)
  if not token:
    item["status"] = "Waiting for auth"
    return item

  try:
    assist = http_post_json("loadCodeAssist", token)
    item["tier"] = extract_tier(assist)
    proj = assist.get("cloudaicompanionProject")
    proj_id = proj.get("id") if isinstance(proj, dict) else proj
    body = {"project": proj_id.strip()} if isinstance(proj_id, str) and proj_id.strip() else {}

    limits: list[dict[str, Any]] = []
    avail_3p_reset = ""

    # 1. Live Gemini 5h quota from fetchAvailableModels
    try:
      avail = http_post_json("fetchAvailableModels", token, body)
      models = avail.get("models") if isinstance(avail.get("models"), dict) else {}
      gemini_used: float | None = None
      gemini_reset = ""
      for mid, info in models.items():
        if not isinstance(info, dict):
          continue
        q = info.get("quotaInfo")
        if not isinstance(q, dict):
          continue
        lid = str(mid).lower()
        if lid.startswith("gemini"):
          u = used_fraction(q.get("remainingFraction"))
          if u is not None and (gemini_used is None or u > gemini_used):
            gemini_used = u
            gemini_reset = parse_iso(q.get("resetTime"))
        elif (lid.startswith("claude") or lid.startswith("gpt")) and not avail_3p_reset:
          avail_3p_reset = parse_iso(q.get("resetTime"))
      if gemini_used is not None:
        limits.append({
          "label": "Gemini 5h",
          "percent": gemini_used,
          "resetsAt": gemini_reset,
        })
    except Exception:
      pass

    # 2. Group quotas (Claude/GPT 5h + Weekly, or Gemini weekly if present) from retrieveUserQuotaSummary
    try:
      summary = http_post_json("retrieveUserQuotaSummary", token, body)
      groups = summary.get("groups") if isinstance(summary.get("groups"), list) else []
      for group in groups:
        if not isinstance(group, dict):
          continue
        gname = clean_text(group.get("displayName"), 32)
        short = "Claude/GPT" if "claude" in gname.lower() else ("Gemini" if "gemini" in gname.lower() else (gname or "3P"))
        buckets = group.get("buckets") if isinstance(group.get("buckets"), list) else []
        group_weekly_reset = ""
        for b in buckets:
          if isinstance(b, dict) and "week" in str(b.get("window") or b.get("bucketId") or "").lower():
            group_weekly_reset = parse_iso(b.get("resetTime") or b.get("reset_time"))
            break
        # Show 5h before Weekly for readability
        ordered = sorted(
          [b for b in buckets if isinstance(b, dict)],
          key=lambda b: 0 if "5h" in str(b.get("window") or b.get("bucketId") or "").lower() else 1,
        )
        for b in ordered:
          disabled = b.get("disabled") is True
          u = used_fraction(b.get("remainingFraction", b.get("remaining_fraction")))
          if u is None:
            continue
          win = str(b.get("window") or b.get("bucketId") or "").lower()
          wlabel = "Weekly" if "week" in win else ("5h" if "5h" in win else "")
          label = f"{short} {wlabel}".strip()
          reset = parse_iso(b.get("resetTime") or b.get("reset_time"))
          if disabled:
            # When weekly limit is hit, Google marks 5h bucket disabled with remainingFraction=1;
            # show 100% used until weekly reset so both 5h and Weekly remain visible.
            u = 1.0
            if not reset:
              reset = group_weekly_reset or avail_3p_reset
          elif not reset and short == "Claude/GPT" and wlabel == "5h" and u > 0 and avail_3p_reset:
            reset = avail_3p_reset
          limits.append({
            "label": label,
            "percent": u,
            "resetsAt": reset,
          })
    except Exception:
      pass

    item["limits"] = limits[:6]
    if not limits:
      item["status"] = "Unavailable"
  except urllib.error.HTTPError as err:
    item["status"] = "Sign-in expired" if err.code in (401, 403) else f"HTTP {err.code}"
  except Exception:
    item["status"] = "Offline"
  return item


def _claude_tier_from_str(raw: str) -> str:
  match = re.search(r"max_(\d+x)", raw, re.IGNORECASE)
  if match:
    return f"Max {match.group(1)}"
  low = raw.lower()
  if "max" in low:
    return "Max"
  if "pro" in low:
    return "Pro"
  if "team" in low:
    return "Team"
  return ""


def claude_tier_from_profile() -> str:
  acct = read_json_file(CLAUDE_PROFILE).get("oauthAccount")
  if not isinstance(acct, dict):
    return ""
  tier = str(acct.get("userRateLimitTier") or acct.get("organizationRateLimitTier") or "")
  res = _claude_tier_from_str(tier)
  if res:
    return res
  return _claude_tier_from_str(str(acct.get("organizationType") or ""))


def collect_claude_oauth_profile() -> dict[str, Any] | None:
  """Fetch live Claude 5h/Weekly limits + resetsAt from a direct Claude Code OAuth profile
  (e.g. ~/.config/claude-personal/.credentials.json when default ~/.claude uses a proxy)."""
  cfg = read_json_file(CONFIG_PATH)
  candidates: list[Path] = []
  cfg_dir = cfg.get("claudeProfileDir")
  if isinstance(cfg_dir, str) and cfg_dir.strip():
    candidates.append(Path(os.path.expanduser(cfg_dir.strip())))
  candidates.extend([
    Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "claude-personal",
    Path.home() / ".claude",
  ])

  token = ""
  tier = ""
  seen: set[Path] = set()
  for base in candidates:
    try:
      resolved = base.resolve()
    except Exception:
      continue
    if resolved in seen:
      continue
    seen.add(resolved)
    creds = read_json_file(resolved / ".credentials.json")
    oauth = creds.get("claudeAiOauth")
    if isinstance(oauth, dict) and isinstance(oauth.get("accessToken"), str) and oauth["accessToken"].strip():
      token = oauth["accessToken"].strip()
      tier = _claude_tier_from_str(str(oauth.get("rateLimitTier") or oauth.get("subscriptionType") or ""))
      break

  if not token:
    return None

  try:
    req = urllib.request.Request(
      "https://api.anthropic.com/api/oauth/usage",
      headers={
        "Authorization": f"Bearer {token}",
        "anthropic-beta": "oauth-2025-04-20",
        "Accept": "application/json",
        "User-Agent": "claude-code/2.1",
      },
      method="GET",
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
      raw = resp.read(MAX_HTTP_BYTES + 1)
      if len(raw) > MAX_HTTP_BYTES:
        return None
      data = json.loads(raw.decode("utf-8", errors="replace"))
    if not isinstance(data, dict):
      return None

    limits: list[dict[str, Any]] = []
    for key, label in (("five_hour", "5h"), ("seven_day", "Weekly")):
      bucket = data.get(key)
      if not isinstance(bucket, dict):
        continue
      val = bucket.get("utilization_precise")
      if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
        val = bucket.get("utilization")
      if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
        continue
      limits.append({
        "label": label,
        "percent": round(max(0.0, min(1.0, float(val) / 100.0)), 4),
        "resetsAt": parse_iso(bucket.get("resets_at")),
      })
    if not limits:
      return None
    return {
      "id": "claude",
      "name": "Claude",
      "tier": tier or claude_tier_from_profile(),
      "status": "",
      "resetCredits": 0,
      "resetCreditExpiresAtMs": 0,
      "limits": limits,
    }
  except Exception:
    return None


def collect_claude_desktop_fallback() -> dict[str, Any] | None:
  data = read_json_file(CLAUDE_DESKTOP_HISTORY, max_bytes=524_288)
  samples = data.get("samples")
  if not isinstance(samples, list) or not samples:
    return None
  latest = None
  latest_t = -1
  for sample in samples:
    if not isinstance(sample, dict) or not isinstance(sample.get("u"), dict):
      continue
    t = sample.get("t")
    if isinstance(t, (int, float)) and not isinstance(t, bool) and t >= latest_t:
      latest_t = t
      latest = sample
  if latest is None:
    return None

  usage = latest["u"]
  limits: list[dict[str, Any]] = []
  for key, label in (("fh", "5h"), ("sd", "Weekly")):
    val = usage.get(key)
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and val >= 0:
      limits.append({
        "label": label,
        "percent": round(max(0.0, min(1.0, float(val) / 100.0)), 4),
        "resetsAt": "",
      })
  if not limits:
    return None
  return {
    "id": "claude",
    "name": "Claude",
    "tier": claude_tier_from_profile(),
    "status": "",
    "resetCredits": 0,
    "resetCreditExpiresAtMs": 0,
    "limits": limits,
  }


def collect_omarchy_provider(agent_id: str, fallback_name: str, always_show: bool = False) -> dict[str, Any] | None:
  data = read_json_file(USAGE_DIR / f"{agent_id}.json")
  if not data and not always_show:
    return None
  raw_limits = data.get("limits") if isinstance(data.get("limits"), list) else []
  limits: list[dict[str, Any]] = []
  for entry in raw_limits[:6]:
    if not isinstance(entry, dict):
      continue
    pct = entry.get("percent")
    if isinstance(pct, bool) or not isinstance(pct, (int, float)) or not math.isfinite(pct):
      continue
    label = clean_text(entry.get("title") or entry.get("label") or "Limit", 28)
    label = label.replace("Session (5-hour)", "5h").replace("Weekly (7-day)", "Weekly").replace("Rolling (5h)", "5h")
    limits.append({
      "label": label,
      "percent": round(max(0.0, min(1.0, float(pct))), 4),
      "resetsAt": parse_iso(entry.get("resetsAt")),
    })
  status = clean_text(data.get("usageStatusText"), 48)
  rc = data.get("resetCredits") if isinstance(data.get("resetCredits"), dict) else {}
  avail_resets = rc.get("available") if isinstance(rc.get("available"), int) and not isinstance(rc.get("available"), bool) else 0
  next_exp_iso = parse_iso(rc.get("nextExpiresAt"))
  if not limits and not status and not always_show:
    return None
  return {
    "id": agent_id,
    "name": clean_text(data.get("name") or fallback_name, 28),
    "tier": clean_text(data.get("tierLabel"), 20),
    "status": status,
    "resetCredits": max(0, avail_resets),
    "resetCreditExpiresAtMs": iso_to_ms(next_exp_iso),
    "limits": limits,
  }


def refresh_omarchy_collectors(agents: list[str], force: bool = False) -> None:
  updater = Path("/usr/share/omarchy/bin/omarchy-agent-usage-update")
  if not updater.is_file():
    return
  env = dict(os.environ)
  env.setdefault("OMARCHY_PATH", "/usr/share/omarchy")
  flag = "--force" if force else "--limits-only"
  try:
    subprocess.run(
      [str(updater), flag, *agents],
      stdin=subprocess.DEVNULL,
      stdout=subprocess.DEVNULL,
      stderr=subprocess.DEVNULL,
      timeout=20,
      env=env,
      check=False,
    )
  except Exception:
    pass


def find_codex_bin() -> str | None:
  found = shutil.which("codex")
  if found:
    return found
  for candidate in (
    Path.home() / ".local" / "share" / "mise" / "shims" / "codex",
    Path.home() / ".local" / "share" / "mise" / "installs" / "codex" / "latest" / "bin" / "codex",
    Path.home() / ".local" / "bin" / "codex",
  ):
    if candidate.is_file() and os.access(candidate, os.X_OK):
      return str(candidate)
  return None


def rpc_send(proc: subprocess.Popen[str], msg: dict[str, Any]) -> None:
  assert proc.stdin is not None
  proc.stdin.write(json.dumps(msg) + "\n")
  proc.stdin.flush()


def rpc_request(proc: subprocess.Popen[str], req_id: int, method: str, params: dict[str, Any] | None = None, timeout: float = 10.0) -> dict[str, Any]:
  msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
  if params is not None:
    msg["params"] = params
  rpc_send(proc, msg)
  assert proc.stdout is not None
  deadline = time.monotonic() + timeout
  while True:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
      raise TimeoutError(f"codex app-server timeout on {method}")
    ready, _, _ = select.select([proc.stdout], [], [], remaining)
    if not ready:
      raise TimeoutError(f"codex app-server timeout on {method}")
    line = proc.stdout.readline()
    if not line:
      raise RuntimeError(f"codex app-server closed on {method}")
    try:
      parsed = json.loads(line)
    except ValueError:
      continue
    if isinstance(parsed, dict) and parsed.get("id") == req_id:
      return parsed


def consume_codex_reset(dry_run: bool = False) -> dict[str, Any]:
  codex = find_codex_bin()
  if not codex:
    return {"ok": False, "outcome": "error", "detail": "codex binary not found"}
  stderr_file = tempfile.TemporaryFile("w+", errors="replace")
  proc = subprocess.Popen(
    [codex, "-s", "read-only", "-a", "on-request", "app-server"],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=stderr_file,
    text=True,
  )
  try:
    rpc_request(proc, 1, "initialize", {"clientInfo": {"name": "mtx-agents", "version": "1"}}, timeout=8)
    rpc_send(proc, {"jsonrpc": "2.0", "method": "initialized", "params": {}})
    limits_msg = rpc_request(proc, 2, "account/rateLimits/read", {}, timeout=10)
    if isinstance(limits_msg.get("error"), dict):
      return {"ok": False, "outcome": "error", "detail": "rateLimits/read failed"}
    result = limits_msg.get("result") if isinstance(limits_msg.get("result"), dict) else {}
    rc = result.get("rateLimitResetCredits") if isinstance(result.get("rateLimitResetCredits"), dict) else {}
    credits = rc.get("credits") if isinstance(rc.get("credits"), list) else []
    available = [c for c in credits if isinstance(c, dict) and c.get("status") == "available" and isinstance(c.get("id"), str) and c["id"]]
    if not available:
      return {"ok": True, "outcome": "noCredit"}

    # Pick the credit expiring soonest (positive expiresAt first, then earliest grantedAt)
    def sort_key(c: dict[str, Any]) -> tuple[int, int, int]:
      exp = c.get("expiresAt")
      has_exp = isinstance(exp, int) and not isinstance(exp, bool) and exp > 0
      granted = c.get("grantedAt") if isinstance(c.get("grantedAt"), int) else 0
      return (0 if has_exp else 1, exp if has_exp else 0, granted)

    chosen = min(available, key=sort_key)
    if dry_run:
      return {
        "ok": True,
        "outcome": "dryRun",
        "available": len(available),
        "earliestExpiresAt": chosen.get("expiresAt"),
      }

    consume_msg = rpc_request(
      proc,
      3,
      "account/rateLimitResetCredit/consume",
      {"creditId": chosen["id"], "idempotencyKey": str(uuid.uuid4())},
      timeout=12,
    )
    if isinstance(consume_msg.get("error"), dict):
      return {"ok": False, "outcome": "error", "detail": "consume RPC failed"}
    c_res = consume_msg.get("result") if isinstance(consume_msg.get("result"), dict) else {}
    outcome = clean_text(c_res.get("outcome") or "error", 32)
    return {"ok": outcome in ("reset", "alreadyRedeemed", "nothingToReset", "noCredit"), "outcome": outcome}
  except Exception:
    return {"ok": False, "outcome": "error"}
  finally:
    try:
      proc.terminate()
      proc.wait(timeout=2)
    except Exception:
      try:
        proc.kill()
      except Exception:
        pass
    stderr_file.close()


def main() -> int:
  parser = argparse.ArgumentParser()
  parser.add_argument("--refresh", action="store_true")
  parser.add_argument("--consume-codex-reset", action="store_true")
  parser.add_argument("--dry-run-codex-reset", action="store_true")
  args = parser.parse_args()

  if args.dry_run_codex_reset:
    print(json.dumps(consume_codex_reset(dry_run=True), ensure_ascii=False))
    return 0

  if args.consume_codex_reset:
    res = consume_codex_reset(dry_run=False)
    if res.get("outcome") in ("reset", "alreadyRedeemed"):
      refresh_omarchy_collectors(["codex"], force=True)
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else 1

  if args.refresh:
    refresh_omarchy_collectors(["codex", "opencode", "claude"], force=False)

  providers: list[dict[str, Any]] = [collect_agy()]
  for pid, pname, pdir in load_extra_agy_profiles():
    providers.append(collect_agy(profile_id=pid, display_name=pname, agy_dir=pdir, use_keyring=False))

  claude = collect_omarchy_provider("claude", "Claude", always_show=False)
  if claude and claude["limits"]:
    claude["name"] = "Claude"
    if not claude["tier"]:
      claude["tier"] = claude_tier_from_profile()
    providers.append(claude)
  else:
    oauth_claude = collect_claude_oauth_profile()
    if oauth_claude is not None:
      providers.append(oauth_claude)
    else:
      desktop = collect_claude_desktop_fallback()
      if desktop is not None:
        providers.append(desktop)
      elif claude is not None:
        providers.append(claude)

  for pid, name in (("codex", "Codex"), ("opencode", "OpenCode")):
    entry = collect_omarchy_provider(pid, name, always_show=False)
    if entry is not None:
      providers.append(entry)

  for prov in providers:
    for lim in prov.get("limits") or []:
      lim["resetsAtMs"] = iso_to_ms(str(lim.get("resetsAt") or ""))
  now_dt = dt.datetime.now(dt.timezone.utc)
  print(json.dumps({
    "updatedAt": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
    "updatedAtMs": int(now_dt.timestamp() * 1000),
    "providers": providers,
  }, ensure_ascii=False))
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
