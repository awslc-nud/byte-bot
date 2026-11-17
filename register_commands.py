"""
One-time CLI utility to register /setup-verify, /announce, and /seed-roster slash commands
for a specific Discord guild via the Discord v10 REST API.
"""

import json
import os
import urllib.request

APP_ID = os.environ.get("DISCORD_APP_ID")
GUILD_ID = os.environ.get("DISCORD_GUILD_ID")
BOT_TOKEN = os.environ["DISCORD_BOT_TOKEN"]

URL = f"https://discord.com/api/v10/applications/{APP_ID}/guilds/{GUILD_ID}/commands"

COMMANDS = [
    {
        "name": "setup-verify",
        "type": 1,
        "description": "Post the persistent member verification card in this channel",
        "default_member_permissions": "0",
    },
    {
        "name": "announce",
        "type": 1,
        "description": "Post an official embedded announcement to a target channel",
        "default_member_permissions": "0",
        "options": [
            {
                "name": "channel",
                "description": "Target channel",
                "type": 7,
                "channel_types": [0, 5],
                "required": True,
            },
        ],
    },
    {
        "name": "seed-roster",
        "type": 1,
        "description": "Add Student IDs via JSON/CSV file upload or quick-paste modal",
        "default_member_permissions": "0",
        "options": [
            {
                "name": "file",
                "description": "Optional .json or .csv roster file (omit to paste IDs in a modal)",
                "type": 11,
                "required": False,
            },
        ],
    },
    {
        "name": "reset-user",
        "type": 1,
        "description": "Unlink a member's Student ID and revert them back to Guest",
        "default_member_permissions": "0",
        "options": [
            {
                "name": "user",
                "description": "The Discord member to reset",
                "type": 6,  # USER
                "required": True,
            },
            {
                "name": "delete_id",
                "description": "Also delete their Student ID from the roster (default: False)",
                "type": 5,  # BOOLEAN
                "required": False,
            },
        ],
    },
    {
        "name": "rollover",
        "type": 1,
        "description": "Run annual membership rollover (revert all Members to Guest & purge roster)",
        "default_member_permissions": "0",
    },
]


def register_commands() -> None:
    """Sends a bulk overwrite PUT request to register guild slash commands."""
    data = json.dumps(COMMANDS).encode("utf-8")
    req = urllib.request.Request(URL, data=data, method="PUT")
    req.add_header("Authorization", f"Bot {BOT_TOKEN}")
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "DiscordBot (https://awslcnud.org, 1.0)")

    with urllib.request.urlopen(req) as resp:
        print(f"Status: {resp.status}")
        print(resp.read().decode("utf-8"))


if __name__ == "__main__":
    register_commands()
