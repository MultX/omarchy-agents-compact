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
  (including reset timestamps and Codex resetCredits), and optionally runs
  omarchy-agent-usage-update --limits-only when --refresh is passed.
Never logs or emits tokens, emails, or secrets.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

CLOUD_CODE_BASE = "https://daily-cloudcode-pa.googleapis.com"
MAX_HTTP_BYTES = 262_144
HTTP_TIMEOUT = 8
USAGE_DIR = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state")) / "omarchy" / "agents" / "usage"
AGY_DIR = Path(os.environ.get("AGY_DIR") or (Path.home() / ".gemini" / "antigravity-cli"))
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


def agy_token() -> str:
  try:
    raw = subprocess.check_output(
      ["secret-tool", "lookup", "service", "gemini", "username", "antigravity"],
      text=True, stderr=subprocess.DEVNULL, timeout=3,
    )
    data = json.loads(raw) if raw.strip() else {}
  except Exception:
    data = {}
  if not isinstance(data, dict) or not data:
    data = read_json_file(AGY_DIR / "antigravity-oauth-token")
  token = data.get("token") if isinstance(data.get("token"), dict) else {}
  return str(token.get("access_token") or data.get("access_token") or "")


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


def collect_agy() -> dict[str, Any]:
  item: dict[str, Any] = {
    "id": "agy",
    "name": "Antigravity",
    "tier": "",
    "status": "",
    "resetCredits": 0,
    "limits": [],
  }
  token = agy_token()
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

    # 1. Live Gemini quota from fetchAvailableModels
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
          "label": "Gemini",
          "percent": gemini_used,
          "resetsAt": gemini_reset,
        })
    except Exception:
      pass

    # 2. Group quotas (Claude/GPT 3P, or Gemini weekly if present) from retrieveUserQuotaSummary
    try:
      summary = http_post_json("retrieveUserQuotaSummary", token, body)
      groups = summary.get("groups") if isinstance(summary.get("groups"), list) else []
      for group in groups:
        if not isinstance(group, dict):
          continue
        gname = clean_text(group.get("displayName"), 32)
        short = "Claude/GPT" if "claude" in gname.lower() else ("Gemini" if "gemini" in gname.lower() else (gname or "3P"))
        buckets = group.get("buckets") if isinstance(group.get("buckets"), list) else []
        for b in buckets:
          if not isinstance(b, dict) or b.get("disabled") is True:
            continue
          u = used_fraction(b.get("remainingFraction", b.get("remaining_fraction")))
          if u is None:
            continue
          win = str(b.get("window") or b.get("bucketId") or "").lower()
          wlabel = "Weekly" if "week" in win else ("5h" if "5h" in win else "")
          label = f"{short} {wlabel}".strip()
          reset = parse_iso(b.get("resetTime") or b.get("reset_time"))
          if not reset and short == "Claude/GPT" and wlabel == "5h" and u > 0 and avail_3p_reset:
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


def claude_tier_from_profile() -> str:
  acct = read_json_file(CLAUDE_PROFILE).get("oauthAccount")
  if not isinstance(acct, dict):
    return ""
  tier = str(acct.get("userRateLimitTier") or acct.get("organizationRateLimitTier") or "")
  match = re.search(r"max_(\d+x)", tier, re.IGNORECASE)
  if match:
    return f"Max {match.group(1)}"
  org_type = str(acct.get("organizationType") or "").lower()
  if "max" in org_type:
    return "Max"
  if "pro" in org_type:
    return "Pro"
  if "team" in org_type:
    return "Team"
  return ""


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
  if not limits and not status and not always_show:
    return None
  return {
    "id": agent_id,
    "name": clean_text(data.get("name") or fallback_name, 28),
    "tier": clean_text(data.get("tierLabel"), 20),
    "status": status,
    "resetCredits": max(0, avail_resets),
    "limits": limits,
  }


def refresh_omarchy_collectors() -> None:
  updater = Path("/usr/share/omarchy/bin/omarchy-agent-usage-update")
  if not updater.is_file():
    return
  env = dict(os.environ)
  env.setdefault("OMARCHY_PATH", "/usr/share/omarchy")
  try:
    subprocess.run(
      [str(updater), "--limits-only", "codex", "opencode", "claude"],
      stdin=subprocess.DEVNULL,
      stdout=subprocess.DEVNULL,
      stderr=subprocess.DEVNULL,
      timeout=15,
      env=env,
      check=False,
    )
  except Exception:
    pass


def main() -> int:
  parser = argparse.ArgumentParser()
  parser.add_argument("--refresh", action="store_true")
  args = parser.parse_args()

  if args.refresh:
    refresh_omarchy_collectors()

  providers: list[dict[str, Any]] = [collect_agy()]

  # Claude: prefer live OAuth limits if available, else Claude Desktop plan-usage-history.json
  claude = collect_omarchy_provider("claude", "Claude", always_show=False)
  if claude and claude["limits"]:
    claude["name"] = "Claude"
    if not claude["tier"]:
      claude["tier"] = claude_tier_from_profile()
    providers.append(claude)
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
