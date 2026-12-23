#!/usr/bin/env python3
"""Register /jolnar and /card slash commands with the Discord API v10.

Pure Python stdlib (no third-party packages). Supports guild-scoped instant updates
for beta testing and global registration for public rollout.

Usage:
    python3 tools/jolnar/register_discord_commands.py --dry-run
    python3 tools/jolnar/register_discord_commands.py --guild-id 123456789012345678
    python3 tools/jolnar/register_discord_commands.py --global
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request

DISCORD_API_BASE = "https://discord.com/api/v10"
DISCORD_USER_AGENT = "DiscordBot (https://tirules2.com, 1.0)"

# Discord Application Command option types: 3=STRING, 5=BOOLEAN
COMMANDS = [
    {
        "name": "jolnar",
        "description": "Ask Jol-Nar Rules Bot a Twilight Imperium 4th Edition rules question",
        "options": [
            {
                "type": 3,
                "name": "question",
                "description": "Your TI4 rules question",
                "required": True,
                "max_length": 1200,
            },
            {
                "type": 5,
                "name": "homebrew",
                "description": "Include unofficial Discordant Stars homebrew (default: false)",
                "required": False,
            },
            {
                "type": 5,
                "name": "private",
                "description": "Reply only to you (default: false, posts publicly)",
                "required": False,
            },
        ],
    },
    {
        "name": "card",
        "description": "Look up exact verbatim TI4 card, ability, unit, or component text",
        "options": [
            {
                "type": 3,
                "name": "name",
                "description": "Card or component name (start typing for autofill)",
                "required": True,
                "autocomplete": True,
                "max_length": 120,
            },
            {
                "type": 5,
                "name": "homebrew",
                "description": "Include unofficial Discordant Stars homebrew (default: false)",
                "required": False,
            },
            {
                "type": 5,
                "name": "private",
                "description": "Reply only to you (default: false, posts publicly)",
                "required": False,
            },
        ],
    },
]


def _resolve_credential(cli_val: str, env_var: str, ssm_getter_name: str) -> str:
    if cli_val and cli_val.strip():
        return cli_val.strip()
    env_val = os.environ.get(env_var, "").strip()
    if env_val:
        return env_val
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import state

        return getattr(state, ssm_getter_name)()
    except Exception:
        return ""


def register_commands(app_id: str, bot_token: str, *, guild_id: str = "") -> list[dict]:
    if guild_id:
        url = f"{DISCORD_API_BASE}/applications/{app_id}/guilds/{guild_id}/commands"
    else:
        url = f"{DISCORD_API_BASE}/applications/{app_id}/commands"
    body = json.dumps(COMMANDS, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bot {bot_token}",
            "Content-Type": "application/json",
            "User-Agent": DISCORD_USER_AGENT,
        },
        method="PUT",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:1000]
        raise RuntimeError(f"Discord API HTTP {e.code}: {detail}") from e


def main():
    ap = argparse.ArgumentParser(description="Register /jolnar and /card Discord slash commands.")
    target = ap.add_mutually_exclusive_group()
    target.add_argument("--guild-id", default="", help="Register instantly to one test server ID")
    target.add_argument("--global", dest="is_global", action="store_true", help="Register globally for all servers")
    ap.add_argument("--app-id", default="", help="Discord Application ID (or DISCORD_APP_ID / SSM)")
    ap.add_argument("--bot-token", default="", help="Discord Bot Token (or DISCORD_BOT_TOKEN / SSM)")
    ap.add_argument("--dry-run", action="store_true", help="Print command JSON without calling Discord")
    args = ap.parse_args()

    if args.dry_run:
        print(json.dumps(COMMANDS, ensure_ascii=False, indent=2))
        return

    if not args.guild_id and not args.is_global:
        ap.error("Specify --guild-id <ID>, --global, or --dry-run")

    app_id = _resolve_credential(args.app_id, "DISCORD_APP_ID", "get_discord_app_id")
    bot_token = _resolve_credential(args.bot_token, "DISCORD_BOT_TOKEN", "get_discord_bot_token")
    if not app_id or not bot_token:
        sys.exit("Error: DISCORD_APP_ID and DISCORD_BOT_TOKEN must be provided via flags, env vars, or SSM.")

    scope_label = f"guild {args.guild_id}" if args.guild_id else "GLOBAL"
    registered = register_commands(app_id, bot_token, guild_id=args.guild_id)
    print(f"Registered {len(registered)} command(s) for {scope_label}:")
    for cmd in registered:
        print(f"  /{cmd.get('name')} (id={cmd.get('id')})")


if __name__ == "__main__":
    main()
