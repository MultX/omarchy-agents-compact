#!/usr/bin/python3
"""Compact AI subscription usage collector for the mtx.agents Omarchy bar plugin.

- Antigravity: asks the installed CLI for each profile's usage and reset times.
- Claude: reads real reset times for the configured or personal OAuth profile.
  When claude2's setup-token is in the keyring (it lacks the user:profile scope
  that /api/oauth/usage needs), reads the unified rate-limit headers of a
  one-token Haiku reply instead, at most once per CLAUDE_PROBE_TTL_MS.
  Claude Desktop history is labeled separately and never supplies deadlines.
- Codex, OpenCode: reads ~/.local/state/omarchy/agents/usage/*.json
  (including reset timestamps and Codex resetCredits + earliest expiry).
- --consume-codex-reset: redeems the earliest-expiring available Codex reset
  credit via `codex app-server` JSON-RPC (`account/rateLimitResetCredit/consume`).
Account emails are opt-in for the popup only. Never emit tokens or secrets.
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
import sqlite3
from contextlib import closing
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

MAX_HTTP_BYTES = 262_144
HTTP_TIMEOUT = 8
USAGE_DIR = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state")) / "omarchy" / "agents" / "usage"
AGY_DIR = Path(os.environ.get("AGY_DIR") or (Path.home() / ".gemini" / "antigravity-cli"))
CONFIG_PATH = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "omarchy" / "agents-compact.json"
CLAUDE_DESKTOP_HISTORY = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "Claude" / "plan-usage-history.json"
CLAUDE_PROFILE = Path.home() / ".claude.json"
CLAUDE_PERSONAL = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "claude-personal"
CLAUDE_PROBE_CACHE = USAGE_DIR / "claude-setup-token.json"
CLAUDE_PROBE_TTL_MS = 600_000
CLAUDE_PROBE_MODEL = "claude-haiku-5-5"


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
    return parsed.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")
  except (ValueError, OverflowError):
    return ""


def iso_to_ms(iso: str) -> int:
  if not iso:
    return 0
  try:
    parsed = dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
      parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return max(0, int(parsed.timestamp() * 1000))
  except (ValueError, OverflowError, OSError):
    return 0


def read_json_file(path: Path, max_bytes: int = 262_144) -> dict[str, Any]:
  try:
    with path.open("rb") as handle:
      raw = handle.read(max_bytes + 1)
    if len(raw) > max_bytes:
      return {}
    data = json.loads(raw.decode("utf-8", errors="replace"))
    return data if isinstance(data, dict) else {}
  except Exception:
    return {}


def load_extra_agy_profiles() -> list[tuple[str, str, Path]]:
  """Load extra Antigravity profile directories from ~/.config/omarchy/agents-compact.json
  and auto-discover ~/.agy-profile-* directories."""
  cfg = read_json_file(CONFIG_PATH)
  raw_list = cfg.get("agyProfiles") if isinstance(cfg.get("agyProfiles"), list) else []
  seen: set[Path] = {AGY_DIR.resolve(), (Path.home() / ".gemini" / "antigravity-cli").resolve()}
  profiles: list[tuple[str, str, Path]] = []

  def add_entry(path_str: str, custom_name: str = "") -> None:
    p = Path(os.path.abspath(os.path.expanduser(path_str)))
    _, cli_dir = agy_profile_paths(p)
    identity = cli_dir.resolve()
    if identity in seen:
      return
    seen.add(identity)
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


def extract_tier(data: dict[str, Any]) -> str:
  for key in ("paidTier", "currentTier", "tierLabel", "user_tier", "tier", "subscriptionType"):
    tier = data.get(key)
    if isinstance(tier, dict):
      name = clean_text(tier.get("name"), 32)
      tid = clean_text(tier.get("id"), 32)
    elif isinstance(tier, str):
      name, tid = clean_text(tier, 32), ""
    else:
      continue
    for word in ("ultra", "pro", "free"):
      if word in tid.lower() or word in name.lower():
        return word.capitalize()
    if name or tid:
      return name or tid
  return ""


def agy_profile_paths(path: Path) -> tuple[Path, Path]:
  """Return the profile home and CLI directory for a root or standard CLI dir."""
  path = Path(os.path.abspath(path.expanduser()))
  if path.name == "antigravity-cli" and path.parent.name == ".gemini":
    return path.parent.parent, path
  if path.name == "antigravity-cli" or (path / "antigravity-oauth-token").is_file() or (path / "settings.json").is_file():
    return path, path
  return path, path / ".gemini" / "antigravity-cli"


def agy_window(bucket: dict[str, Any]) -> str:
  fields = " ".join(str(bucket.get(key) or "") for key in
                    ("window", "bucketId", "bucket_id", "id", "displayName", "name")).lower()
  if re.search(r"week|seven|7[\s_-]*day", fields):
    return "Weekly"
  if re.search(r"5[\s_-]*(?:h|hour)|five|session", fields):
    return "5h"
  return ""


def extract_agy_limits(data: Any) -> list[dict[str, Any]] | None:
  """Parse native command.data without inventing missing windows or deadlines."""
  if not isinstance(data, dict) or "error" in data:
    return None
  for key in ("groups", "buckets"):
    if data.get(key) is not None and not isinstance(data[key], list):
      return None
  groups = [g for g in data.get("groups") or [] if isinstance(g, dict)]
  if not groups and data.get("buckets"):
    groups = [{"displayName": "Gemini", "buckets": data["buckets"]}]
  limits: list[dict[str, Any]] = []
  for group in groups:
    name = clean_text(group.get("displayName") or group.get("name"), 32)
    lower = name.lower()
    short = "Gemini" if "gemini" in lower else ("Claude/GPT" if "claude" in lower or "gpt" in lower else name or "3P")
    buckets = group.get("buckets")
    if not isinstance(buckets, list):
      continue
    rows: list[dict[str, Any]] = []
    for bucket in buckets:
      if not isinstance(bucket, dict) or bucket.get("disabled") is True:
        continue
      window = agy_window(bucket)
      if not window:
        continue
      reset = parse_iso(bucket.get("resetTime") or bucket.get("reset_time"))
      remaining = bucket.get("remainingFraction", bucket.get("remaining_fraction"))
      amount = bucket.get("remainingAmount", bucket.get("remaining_amount"))
      if remaining is None and amount is not None:
        used = 1.0 if not isinstance(amount, bool) and amount in (0, "0") else None
      elif remaining is None and reset:
        used = 1.0
      else:
        used = used_fraction(remaining)
      if used is not None:
        rows.append({"label": f"{short} {window}", "percent": used, "resetsAt": reset})
    rows.sort(key=lambda row: 0 if row["label"].endswith(" 5h") else 1)
    limits.extend(rows)
  return limits


def agy_auth_required(output: str) -> bool:
  text = output.lower()
  return any(phrase in text for phrase in (
    "authentication required", "login required", "sign-in required",
    "sign in required", "please sign in", "please log in", "not signed in",
    "not logged in", "unauthenticated", "sign in to continue",
  ))


def agy_usage(agy_bin: str, env: dict[str, str]) -> tuple[dict[str, Any] | None, str]:
  """Run the CLI non-interactively; never expose its output to the caller."""
  try:
    with tempfile.TemporaryDirectory(prefix="omarchy-agy-") as no_browser:
      (Path(no_browser) / "xdg-open").symlink_to("/usr/bin/true")
      probe_env = {**env, "PATH": no_browser + os.pathsep + env.get("PATH", os.defpath), "BROWSER": "/usr/bin/true"}
      proc = subprocess.run(
        [agy_bin, "-p", "/usage", "--output-format", "json", "--log-file", "/dev/null"],
        cwd=no_browser, env=probe_env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
      )
  except subprocess.TimeoutExpired as err:
    output = b" ".join(part if isinstance(part, bytes) else str(part or "").encode()
                       for part in (err.stdout, err.stderr)).decode(errors="replace")
    return None, "Waiting for auth" if agy_auth_required(output) else "Offline"
  except (OSError, ValueError, subprocess.SubprocessError):
    return None, "Unavailable"
  if len(proc.stdout) > MAX_HTTP_BYTES or len(proc.stderr) > MAX_HTTP_BYTES:
    return None, "Unavailable"
  output = proc.stdout + "\n" + proc.stderr
  if agy_auth_required(output):
    return None, "Waiting for auth"
  try:
    payload = json.loads(proc.stdout)
  except (ValueError, TypeError):
    return None, "Unavailable"
  if not isinstance(payload, dict):
    return None, "Unavailable"
  status = str(payload.get("status") or "").upper()
  if proc.returncode != 0 or (status and status != "SUCCESS"):
    error = str(payload.get("error") or "") + " " + str(payload.get("response") or "") + " " + proc.stderr
    if agy_auth_required(error):
      return None, "Waiting for auth"
    if any(word in error.lower() for word in ("timeout", "timed out", "connection", "network", "unreachable", "dns")):
      return None, "Offline"
    return None, "Unavailable"
  command = payload.get("command")
  data = command.get("data") if isinstance(command, dict) else None
  return (data, "") if isinstance(data, dict) else (None, "Unavailable")


def collect_agy(
  profile_id: str = "agy",
  display_name: str = "Antigravity",
  agy_dir: Path = AGY_DIR,
  use_keyring: bool = True,
  accounts: bool = False,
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
  agy_bin = "/usr/bin/agy" if os.access("/usr/bin/agy", os.X_OK) else shutil.which("agy")
  if not agy_bin:
    item["status"] = "Unavailable"
    return item

  env = os.environ.copy()
  if use_keyring:
    cli_dir = agy_dir.expanduser().resolve()
    env["AGY_DIR"] = str(cli_dir)
    home = None
  else:
    home, cli_dir = agy_profile_paths(agy_dir)
    # An extra entry must not point back at the primary profile.
    if cli_dir.resolve() == AGY_DIR.expanduser().resolve():
      item["status"] = "Unavailable"
      return item
    env["HOME"] = str(home)
    env["AGY_DIR"] = str(cli_dir)
    env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/dev/null"

  data: dict[str, Any] | None
  status: str
  # Arbitrarily located CLI directories need a temporary HOME layout; the
  # symlink points at the existing profile rather than copying its credentials.
  if home is not None and cli_dir == home:
    try:
      with tempfile.TemporaryDirectory(prefix="omarchy-agy-home-") as temp_home:
        gemini = Path(temp_home) / ".gemini"
        gemini.mkdir()
        (gemini / "antigravity-cli").symlink_to(cli_dir, target_is_directory=True)
        env["HOME"] = temp_home
        data, status = agy_usage(agy_bin, env)
    except OSError:
      data, status = None, "Unavailable"
  else:
    data, status = agy_usage(agy_bin, env)

  metadata = read_json_file(cli_dir / "antigravity-oauth-token")
  if accounts:
    item["account"] = account_email(metadata.get("id_token_email"))
  item["tier"] = extract_tier(data or {}) or extract_tier(metadata)
  if data is None:
    item["status"] = status
    return item
  limits = extract_agy_limits(data)
  item["limits"] = limits or []
  if not limits:
    item["status"] = "Unavailable"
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


def claude_tier_from_profile(profile: Path = CLAUDE_PROFILE) -> str:
  acct = read_json_file(profile).get("oauthAccount")
  if not isinstance(acct, dict):
    return ""
  tier = str(acct.get("userRateLimitTier") or acct.get("organizationRateLimitTier") or "")
  res = _claude_tier_from_str(tier)
  if res:
    return res
  return _claude_tier_from_str(str(acct.get("organizationType") or ""))


def dedicated_claude_home() -> Path | None:
  configured = read_json_file(CONFIG_PATH).get("claudeProfileDir")
  if isinstance(configured, str) and configured.strip():
    return Path(configured.strip()).expanduser()
  personal = CONFIG_PATH.parent.parent / "claude-personal"
  return personal if (personal / ".credentials.json").is_file() else None


def collect_claude_oauth_profile(profile: Path) -> dict[str, Any]:
  """Read the limits of this login, not those of another Claude profile."""
  item: dict[str, Any] = {
    "id": "claude", "name": "Claude", "tier": "", "status": "Waiting for auth",
    "resetCredits": 0, "resetCreditExpiresAtMs": 0, "limits": [],
  }
  oauth = read_json_file(profile / ".credentials.json").get("claudeAiOauth")
  token = oauth.get("accessToken") if isinstance(oauth, dict) else None
  if not isinstance(token, str) or not token.strip():
    return item
  item["tier"] = _claude_tier_from_str(str(oauth.get("rateLimitTier") or oauth.get("subscriptionType") or ""))
  now_ms = time.time_ns() // 1_000_000

  def expired(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value <= now_ms

  if expired(oauth.get("expiresAt")):
    # The native CLI, not this widget, renews an accepted sign-in.
    item["status"] = "Sign-in expired" if expired(oauth.get("refreshTokenExpiresAt")) else "Limits paused"
    return item
  item["status"] = "Unavailable"

  try:
    req = urllib.request.Request(
      "https://api.anthropic.com/api/oauth/usage",
      headers={
        "Authorization": f"Bearer {token.strip()}",
        "anthropic-beta": "oauth-2025-04-20",
        "Accept": "application/json",
        "User-Agent": "claude-code/2.1",
      },
      method="GET",
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
      raw = resp.read(MAX_HTTP_BYTES + 1)
      if len(raw) > MAX_HTTP_BYTES:
        return item
      data = json.loads(raw.decode("utf-8", errors="replace"))
    if not isinstance(data, dict):
      return item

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
    if limits:
      item["limits"] = limits
      item["status"] = ""
  except (OSError, ValueError):
    pass
  return item


def claude_setup_token() -> str:
  """claude2's long-lived token (see ~/.local/bin/claude2); never logged or cached."""
  try:
    raw = subprocess.run(
      ["secret-tool", "lookup", "service", "claude2", "account", "setup-token"],
      stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3,
    ).stdout.strip()
  except (OSError, subprocess.SubprocessError):
    return ""
  return raw if raw.startswith("sk-ant-oat") else ""


def claude_header_limits(headers: Any) -> list[dict[str, Any]]:
  limits: list[dict[str, Any]] = []
  for key, label in (("5h", "5h"), ("7d", "Weekly")):
    try:
      used = float(headers.get(f"anthropic-ratelimit-unified-{key}-utilization") or "")
    except ValueError:
      continue
    if not math.isfinite(used):
      continue
    reset = ""
    try:
      reset_s = int(headers.get(f"anthropic-ratelimit-unified-{key}-reset") or "")
      reset = dt.datetime.fromtimestamp(reset_s, dt.timezone.utc).isoformat().replace("+00:00", "Z")
    except (ValueError, OverflowError, OSError):
      pass
    limits.append({"label": label, "percent": round(max(0.0, min(1.0, used)), 4), "resetsAt": reset})
  return limits


def collect_claude_setup_token(profile: Path, token: str) -> dict[str, Any]:
  """Read the 5h/Weekly windows from the rate-limit headers of a one-token reply.

  The cache holds only percentages and deadlines; it is reused until it ages
  past CLAUDE_PROBE_TTL_MS or one of its windows resets."""
  item: dict[str, Any] = {
    "id": "claude", "name": "Claude", "tier": claude_tier_from_profile(profile / ".claude.json"),
    "status": "", "resetCredits": 0, "resetCreditExpiresAtMs": 0, "limits": [],
  }
  now_ms = time.time_ns() // 1_000_000
  cached = read_json_file(CLAUDE_PROBE_CACHE)
  cached_limits = cached.get("limits") if isinstance(cached.get("limits"), list) else []
  fetched = cached.get("fetchedAtMs")
  fresh = (
    cached_limits and isinstance(fetched, int) and 0 <= now_ms - fetched < CLAUDE_PROBE_TTL_MS
    and all(not lim.get("resetsAt") or iso_to_ms(str(lim["resetsAt"])) > now_ms
            for lim in cached_limits if isinstance(lim, dict))
  )
  if fresh:
    item["limits"] = cached_limits
    return item

  body = {
    "model": CLAUDE_PROBE_MODEL, "max_tokens": 1,
    "system": [{"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."}],
    "messages": [{"role": "user", "content": "hi"}],
  }
  req = urllib.request.Request(
    "https://api.anthropic.com/v1/messages",
    data=json.dumps(body).encode("utf-8"),
    headers={
      "Authorization": f"Bearer {token}",
      "anthropic-beta": "oauth-2025-04-20",
      "anthropic-version": "2023-06-01",
      "Content-Type": "application/json",
      "User-Agent": "claude-cli/2.1 (external, cli)",
    },
    method="POST",
  )
  headers: Any = None
  try:
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
      headers = resp.headers
      resp.read(MAX_HTTP_BYTES)
  except urllib.error.HTTPError as err:
    # A 429 at the limit still carries the windows; 401/403 mean the token is gone.
    headers = err.headers
    if err.code in (401, 403):
      item["status"] = "Sign-in expired"
  except (OSError, ValueError):
    item["status"] = "Offline"

  limits = claude_header_limits(headers) if headers is not None else []
  if limits:
    item.update(limits=limits, status="")
    try:
      USAGE_DIR.mkdir(parents=True, exist_ok=True)
      tmp = CLAUDE_PROBE_CACHE.with_suffix(".tmp")
      tmp.write_text(json.dumps({"fetchedAtMs": now_ms, "limits": limits}), encoding="utf-8")
      os.replace(tmp, CLAUDE_PROBE_CACHE)
    except OSError:
      pass
    return item
  if not item["status"]:
    item["status"] = "Unavailable"
  # Show the last known windows, marked by the status line as not current.
  item["limits"] = [lim for lim in cached_limits if isinstance(lim, dict)]
  return item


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


def collect_omarchy_provider(agent_id: str, fallback_name: str, always_show: bool = False, accounts: bool = False) -> dict[str, Any] | None:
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
    "account": account_email(data.get("accountName")) if accounts else "",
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


def account_email(value: Any) -> str:
  if isinstance(value, str) and len(value) <= 254 and re.fullmatch(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+", value):
    return clean_text(value, 254)
  return ""


def opencode_email() -> str:
  home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
  db = home / "opencode/opencode.db"
  try:
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as conn:
      row = conn.execute("""
        SELECT json_extract(value, '$.metadata.email') FROM credential
        WHERE active = 1 AND integration_id IN ('opencode-go', 'opencode')
        ORDER BY integration_id = 'opencode-go' DESC, time_updated DESC LIMIT 1
      """).fetchone()
  except (sqlite3.Error, ValueError):
    return ""
  return account_email(row[0]) if row else ""


def main() -> int:
  parser = argparse.ArgumentParser()
  parser.add_argument("--refresh", action="store_true")
  parser.add_argument("--panel", action="store_true")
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

  claude_home = dedicated_claude_home()
  if args.refresh:
    refresh_omarchy_collectors(["codex", "opencode"] + (["claude"] if claude_home is None else []), force=False)

  cfg = read_json_file(CONFIG_PATH)
  accounts = args.panel and cfg.get("showAccounts") is True
  providers: list[dict[str, Any]] = [collect_agy(display_name="agy" if accounts else "Antigravity", accounts=accounts)]
  for pid, pname, pdir in load_extra_agy_profiles():
    providers.append(collect_agy(profile_id=pid, display_name=pname, agy_dir=pdir, use_keyring=False, accounts=accounts))

  if claude_home is not None:
    # A separate login must not inherit the default account's usage windows.
    # The legacy keyring service name stays tied to the personal profile.
    token = claude_setup_token() if claude_home.absolute() == CLAUDE_PERSONAL.absolute() else ""
    personal = collect_claude_setup_token(claude_home, token) if token else collect_claude_oauth_profile(claude_home)
    del token
    desktop = collect_claude_desktop_fallback() if not personal["limits"] else None
    if desktop:
      desktop.update(id="claude-desktop", name="Claude Desktop", tier="", status=personal["status"])
    if accounts and not desktop:
      personal["name"] = "claude"
      profile = read_json_file(claude_home / ".claude.json", 4_194_304).get("oauthAccount")
      if isinstance(profile, dict):
        personal["account"] = account_email(profile.get("emailAddress"))
    providers.append(desktop or personal)
  else:
    claude = collect_omarchy_provider("claude", "Claude", always_show=False)
    if claude and claude["limits"]:
      claude["name"] = "Claude"
      if not claude["tier"]:
        claude["tier"] = claude_tier_from_profile()
      providers.append(claude)
    else:
      native = collect_claude_oauth_profile(Path.home() / ".claude")
      providers.append(native if native["limits"] else collect_claude_desktop_fallback() or claude or native)

  if args.panel and cfg.get("magpieCommand") == "claude2":
    settings = read_json_file(Path.home() / ".claude/settings.json")
    env = settings.get("env")
    if isinstance(env, dict) and env.get("ANTHROPIC_BASE_URL") and env.get("ANTHROPIC_AUTH_TOKEN"):
      providers.append({"id": "magpie", "name": "claude2", "account": "Magpie",
                        "tier": clean_text(settings.get("model"), 36), "limits": []})

  for pid, name in (("codex", "Codex"), ("opencode", "OpenCode")):
    entry = collect_omarchy_provider(pid, name, always_show=False, accounts=accounts)
    if entry is not None:
      if accounts and pid == "opencode" and not entry["account"]:
        entry["account"] = opencode_email()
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
