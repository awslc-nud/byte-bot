"""
AWS Lambda handler for the club Discord verification, roster management, and announcement bot.


Features:
- Ed25519 signature verification for Discord HTTP Interactions.
- Atomic single-claim Student ID verification backed by Amazon DynamoDB.
- 1-to-1 Discord account <-> Student ID enforcement via a 'user-id-index' GSI.
- Idempotent re-verification if a verified member leaves and rejoins the server.
- Automatic Guest -> Member role swap on verification and Member -> Guest + table purge on annual rollover.
- Role-gated /setup-verify, /announce, /seed-roster (file upload or modal paste),

  /reset-user (with button confirmation), and /rollover (with CONFIRM modal) workflows.
"""

import csv
from datetime import datetime, timezone

import io
import json
import os
import re
import time
import urllib.error
import urllib.request
import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError
from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey

PUBLIC_KEY: str = os.environ.get("DISCORD_PUBLIC_KEY", "")
BOT_TOKEN: str = os.environ.get("DISCORD_BOT_TOKEN", "")
GUILD_ID: str = os.environ.get("DISCORD_GUILD_ID", "")
MEMBER_ROLE_ID: str = os.environ.get("MEMBER_ROLE_ID", "")
GUEST_ROLE_ID: str = os.environ.get("GUEST_ROLE_ID", "")
DYNAMODB_TABLE_NAME: str = os.environ.get("DYNAMODB_TABLE", "")
ALLOWED_ROLE_IDS: set[str] = {
    rid.strip()
    for rid in os.environ.get("ALLOWED_ROLE_IDS", "").split(",")
    if rid.strip()
}

DISCORD_API_BASE = "https://discord.com/api/v10"

# Reuse DynamoDB resource across warm Lambda invocations
dynamodb = boto3.resource("dynamodb")
MEMBERS_TABLE = dynamodb.Table(DYNAMODB_TABLE_NAME)


def normalize_id(raw_id: str) -> str:
    """Strips whitespace, hyphens, and non-alphanumeric characters."""
    return re.sub(r"[^A-Z0-9]", "", raw_id.strip().upper())


def verify_discord_signature(headers: dict[str, str], raw_body: str) -> bool:
    """Validates Discord's Ed25519 request signature."""
    signature = headers.get("x-signature-ed25519")
    timestamp = headers.get("x-signature-timestamp")

    if not signature or not timestamp or not PUBLIC_KEY:
        return False

    verify_key = VerifyKey(bytes.fromhex(PUBLIC_KEY))
    try:
        verify_key.verify(
            f"{timestamp}{raw_body}".encode("utf-8"), bytes.fromhex(signature)
        )
        return True
    except (BadSignatureError, ValueError):
        return False


def discord_api_request(method: str, path: str, payload: dict | None = None) -> int:
    """Executes an authenticated REST request against Discord API v10."""
    url = f"{DISCORD_API_BASE}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None

    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bot {BOT_TOKEN}")
    req.add_header("User-Agent", "DiscordBot (https://awslcnud.org, 1.0)")
    if payload is not None:
        req.add_header("Content-Type", "application/json")

    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status
    except urllib.error.HTTPError as err:
        print(
            f"Discord API Error [{method} {path}]: {err.code} - {err.read().decode('utf-8')}"
        )
        return err.code


def ephemeral_response(content: str) -> dict:
    """Returns an HTTP 200 ephemeral message visible only to the caller."""
    return {
        "statusCode": 200,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(
            {
                "type": 4,
                "data": {"content": content, "flags": 64},
            }
        ),
    }


def extract_modal_input(components: list[dict], target_custom_id: str) -> str:
    """Extracts a TextInput value from either a Label (type 18) or Action Row (type 1)."""
    for container in components:
        inner = container.get("component")
        if inner and inner.get("custom_id") == target_custom_id:
            return inner.get("value", "")

        for item in container.get("components", []):
            if item.get("custom_id") == target_custom_id:
                return item.get("value", "")
    return ""


def claim_student_id(
    student_id: str,
    user_id: str,
    username: str,
    display_name: str,
) -> tuple[bool, bool, str]:
    """
    Enforces 1-to-1 Student ID <-> Discord User mapping with rejoin idempotency.

    Returns:
        tuple[bool, bool, str]: (success, is_new_claim, error_message)
    """
    # 1. Check whether this Discord account already owns a Student ID via the GSI
    try:
        existing = MEMBERS_TABLE.query(
            IndexName="user-id-index",
            KeyConditionExpression=Key("claimed_by_user_id").eq(user_id),
            Limit=1,
        )
        items = existing.get("Items", [])
        if items:
            owned_id = items[0]["student_id"]
            if owned_id != student_id:
                return (
                    False,
                    False,
                    (
                        "Verification blocked: Your Discord account has already claimed a Student ID. "
                        "Each account can only verify once."
                    ),
                )

            # Same user + same Student ID (e.g., left server and rejoined): refresh metadata
            MEMBERS_TABLE.update_item(
                Key={"student_id": student_id},
                UpdateExpression="SET claimed_by_username = :uname, claimed_by_display_name = :dname",
                ConditionExpression="claimed_by_user_id = :uid",
                ExpressionAttributeValues={
                    ":uid": user_id,
                    ":uname": username,
                    ":dname": display_name,
                },
            )
            return True, False, ""
    except ClientError as err:
        print(f"DynamoDB Query Error: {err}")
        return (
            False,
            False,
            "An internal database error occurred. Please try again or notify an officer.",
        )

    # 2. Fresh claim: atomically claim only if Student ID exists and is unclaimed
    try:
        MEMBERS_TABLE.update_item(
            Key={"student_id": student_id},
            UpdateExpression=(
                "SET claimed_by_user_id = :uid, "
                "claimed_by_username = :uname, "
                "claimed_by_display_name = :dname, "
                "claimed_at = :ts"
            ),
            ConditionExpression="attribute_exists(student_id) AND attribute_not_exists(claimed_by_user_id)",
            ExpressionAttributeValues={
                ":uid": user_id,
                ":uname": username,
                ":dname": display_name,
                ":ts": datetime.now(timezone.utc).isoformat(),
            },
        )
        return True, True, ""
    except ClientError as err:
        if err.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return (
                False,
                False,
                (
                    "Verification failed: That Student ID is either not on the official club roster "
                    "or has already been claimed by another Discord account. "
                    "If you believe this is an error, please contact an officer."
                ),
            )

        print(f"DynamoDB UpdateItem Error: {err}")
        return (
            False,
            False,
            "An internal database error occurred. Please try again or notify an officer.",
        )


def release_student_id(student_id: str) -> None:
    """Compensating rollback: clears claim attributes so a Student ID can be re-claimed."""

    try:
        MEMBERS_TABLE.update_item(
            Key={"student_id": student_id},
            UpdateExpression=(
                "REMOVE claimed_by_user_id, claimed_by_username, "
                "claimed_by_display_name, claimed_at"
            ),
        )
    except ClientError as err:
        print(f"CRITICAL: Failed to rollback claim for {student_id}: {err}")


def execute_user_reset(target_user_id: str, delete_id: bool = False) -> str:
    """Reverts a single Discord user to Guest and either unlinks or deletes their Student ID."""

    try:
        resp = MEMBERS_TABLE.query(
            IndexName="user-id-index",
            KeyConditionExpression=Key("claimed_by_user_id").eq(target_user_id),
        )
        claimed_items = resp.get("Items", [])
    except ClientError as err:
        print(f"DynamoDB Query Error in execute_user_reset: {err}")
        return "Database error while looking up that user's verification record."

    if GUEST_ROLE_ID:
        discord_api_request(
            "PUT", f"/guilds/{GUILD_ID}/members/{target_user_id}/roles/{GUEST_ROLE_ID}"
        )
    if MEMBER_ROLE_ID:
        discord_api_request(
            "DELETE",
            f"/guilds/{GUILD_ID}/members/{target_user_id}/roles/{MEMBER_ROLE_ID}",
        )

    if not claimed_items:
        return (
            f"Reset complete for <@{target_user_id}>: no claimed Student ID was found in DynamoDB, "
            "and their Discord roles were reverted to `Guest`."
        )

    affected_ids: list[str] = []

    for item in claimed_items:
        sid = item["student_id"]
        if delete_id:
            MEMBERS_TABLE.delete_item(Key={"student_id": sid})
        else:
            release_student_id(sid)
        affected_ids.append(sid)

    action_label = (
        "deleted from the roster" if delete_id else "unlinked and available to re-claim"
    )
    return (
        f"Reset complete for <@{target_user_id}>: Student ID(s) `{', '.join(affected_ids)}` {action_label}, "
        "and their Discord roles were reverted to `Guest`."
    )


def run_annual_rollover(purge_table: bool = True) -> dict:
    """
    Reverts all verified members back to Guest, removes Member, and purges the roster table.

    Args:
        purge_table: When True, deletes all items (claimed and unclaimed) so next year's
                     roster starts completely fresh.

    Returns:
        dict: Summary counts of processed, reverted, deleted, and failed records.
    """
    if not GUEST_ROLE_ID or not MEMBER_ROLE_ID:
        return {
            "statusCode": 500,
            "body": "GUEST_ROLE_ID or MEMBER_ROLE_ID is not configured.",
        }

    all_items: list[dict] = []
    scan_kwargs: dict = {
        "ProjectionExpression": "student_id, claimed_by_user_id",
    }

    while True:
        resp = MEMBERS_TABLE.scan(**scan_kwargs)
        all_items.extend(resp.get("Items", []))
        last_key = resp.get("LastEvaluatedKey")
        if not last_key:
            break
        scan_kwargs["ExclusiveStartKey"] = last_key

    reverted = 0
    failed = 0
    ids_to_delete: list[str] = []

    for item in all_items:
        sid = item["student_id"]
        uid = item.get("claimed_by_user_id")

        if not uid:
            ids_to_delete.append(sid)
            continue

        add_guest = discord_api_request(
            "PUT", f"/guilds/{GUILD_ID}/members/{uid}/roles/{GUEST_ROLE_ID}"
        )
        rem_member = discord_api_request(
            "DELETE", f"/guilds/{GUILD_ID}/members/{uid}/roles/{MEMBER_ROLE_ID}"
        )

        # 204 = success; 404 = user left the server (safe to purge their old record)
        if add_guest in (204, 404) and rem_member in (204, 404):
            reverted += 1
            ids_to_delete.append(sid)
        else:
            failed += 1
            print(
                f"Rollover failed for user {uid} (student_id={sid}): guest={add_guest}, member={rem_member}"
            )

        # Stay well below Discord's 50 req/sec global rate limit

        time.sleep(0.05)

    deleted = 0
    if purge_table and ids_to_delete:
        with MEMBERS_TABLE.batch_writer() as batch:
            for sid in ids_to_delete:
                batch.delete_item(Key={"student_id": sid})
                deleted += 1

    summary = {
        "total_items": len(all_items),
        "reverted": reverted,
        "deleted": deleted,
        "failed": failed,
    }
    print(f"Annual Rollover Complete: {json.dumps(summary)}")
    return {"statusCode": 200, "body": json.dumps(summary)}


def parse_roster_attachment(filename: str, raw_bytes: bytes) -> set[str]:
    """Extracts normalized student IDs from an uploaded .json or .csv roster file."""
    text = raw_bytes.decode("utf-8-sig")
    lower_name = filename.lower()
    unique_ids: set[str] = set()

    if lower_name.endswith(".json"):
        data = json.loads(text)
        if isinstance(data, dict):
            data = data.get("student_ids") or data.get("members") or []
        if not isinstance(data, list):
            raise ValueError(
                "JSON must be a list of student IDs or an object containing 'student_ids'."
            )

        for entry in data:
            if isinstance(entry, str):
                cleaned = normalize_id(entry)
                if cleaned:
                    unique_ids.add(cleaned)
            elif isinstance(entry, dict):
                raw_val = (
                    entry.get("student_id")
                    or entry.get("Student ID")
                    or entry.get("id")
                    or ""
                )
                cleaned = normalize_id(str(raw_val))
                if cleaned:
                    unique_ids.add(cleaned)
        return unique_ids

    if lower_name.endswith(".csv"):
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames:
            return unique_ids

        target_col = next(
            (
                col
                for col in reader.fieldnames
                if col.strip().lower() in {"student_id", "student id", "id"}
            ),
            reader.fieldnames[0],
        )
        for row in reader:
            cleaned = normalize_id(row.get(target_col, ""))

            if cleaned:
                unique_ids.add(cleaned)
        return unique_ids

    raise ValueError("Unsupported file type. Please upload a .json or .csv file.")


def handle_seed_roster(payload: dict) -> dict:
    """Handles /seed-roster via file attachment OR opens a quick-paste modal if no file is attached."""
    options = {opt["name"]: opt["value"] for opt in payload["data"].get("options", [])}
    attachment_id = options.get("file")

    if not attachment_id:
        modal_response = {
            "type": 9,
            "data": {
                "custom_id": "seed_roster_modal",
                "title": "Add Student IDs to Roster",
                "components": [
                    {
                        "type": 18,
                        "label": "Student ID(s)",
                        "description": "Enter one ID or paste a list (separated by new lines, commas, or spaces).",
                        "component": {
                            "type": 4,
                            "custom_id": "raw_ids_input",
                            "style": 2,
                            "max_length": 4000,
                            "placeholder": "2023-101234\n2023-105678",
                            "required": True,
                        },
                    }
                ],
            },
        }
        return {
            "statusCode": 200,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps(modal_response),
        }

    attachments = payload["data"].get("resolved", {}).get("attachments", {})
    attachment = attachments.get(attachment_id)
    if not attachment:
        return ephemeral_response("Could not resolve the uploaded file attachment.")

    filename = attachment.get("filename", "")
    file_url = attachment.get("url", "")
    if attachment.get("size", 0) > 1_000_000:
        return ephemeral_response("File too large (max 1 MB).")

    try:
        req = urllib.request.Request(
            file_url, headers={"User-Agent": "DiscordBot (https://awslcnud.org, 1.0)"}
        )
        with urllib.request.urlopen(req, timeout=2) as resp:
            raw_bytes = resp.read()
        unique_ids = parse_roster_attachment(filename, raw_bytes)
    except (ValueError, json.JSONDecodeError, UnicodeDecodeError) as err:
        return ephemeral_response(f"Invalid roster file: {err}")
    except urllib.error.URLError as err:
        print(f"Attachment download failed: {err}")
        return ephemeral_response("Failed to download attachment from Discord.")

    if not unique_ids:
        return ephemeral_response("No valid Student IDs were found in that file.")

    # UpdateItem acts as a safe upsert that never overwrites existing claimed_by_* records
    for sid in unique_ids:
        MEMBERS_TABLE.update_item(Key={"student_id": sid})

    return ephemeral_response(
        f"Roster synced from `{filename}`: **{len(unique_ids)}** unique Student IDs active in DynamoDB."
    )


def handle_slash_command(payload: dict) -> dict:
    """Routes admin slash commands."""
    command_name = payload["data"]["name"]
    caller_roles = set(payload.get("member", {}).get("roles", []))

    if not (caller_roles & ALLOWED_ROLE_IDS):
        return ephemeral_response(
            "You do not have the required role to run this command."
        )

    if command_name == "seed-roster":
        return handle_seed_roster(payload)

    if command_name == "rollover":
        modal_response = {
            "type": 9,
            "data": {
                "custom_id": "confirm_rollover_modal",
                "title": "Confirm Annual Membership Rollover",
                "components": [
                    {
                        "type": 18,
                        "label": "Type CONFIRM to proceed",
                        "description": "Reverts ALL Members to Guest and purges the entire DynamoDB roster.",
                        "component": {
                            "type": 4,
                            "custom_id": "rollover_confirm_text",
                            "style": 1,
                            "min_length": 7,
                            "max_length": 7,
                            "placeholder": "CONFIRM",
                            "required": True,
                        },
                    }
                ],
            },
        }
        return {
            "statusCode": 200,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps(modal_response),
        }

    if command_name == "reset-user":
        options = {
            opt["name"]: opt["value"] for opt in payload["data"].get("options", [])
        }
        target_user_id = options.get("user")
        delete_id = options.get("delete_id", False)

        if not target_user_id:
            return ephemeral_response("Please select a valid Discord user.")

        try:
            resp = MEMBERS_TABLE.query(
                IndexName="user-id-index",
                KeyConditionExpression=Key("claimed_by_user_id").eq(target_user_id),
            )

            claimed_items = resp.get("Items", [])
        except ClientError as err:
            print(f"DynamoDB Query Error in reset-user: {err}")

            return ephemeral_response(
                "Database error while looking up that user's record."
            )

        claimed_summary = (
            ", ".join(f"`{item['student_id']}`" for item in claimed_items)
            if claimed_items
            else "*None*"
        )
        delete_flag = "1" if delete_id else "0"
        action_note = (
            "**permanently delete** their Student ID from the roster"
            if delete_id
            else "**unlink** their Student ID so it can be re-claimed"
        )

        return {
            "statusCode": 200,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps(
                {
                    "type": 4,
                    "data": {
                        "content": (
                            f"⚠️ **Confirm User Reset**\n"
                            f"• **Member:** <@{target_user_id}>\n"
                            f"• **Linked Student ID(s):** {claimed_summary}\n"
                            f"• **Action:** Revert roles to `Guest` and {action_note}."
                        ),
                        "flags": 64,
                        "components": [
                            {
                                "type": 1,
                                "components": [
                                    {
                                        "type": 2,
                                        "style": 4,
                                        "label": "Confirm Reset",
                                        "custom_id": f"confirm_reset:{target_user_id}:{delete_flag}",
                                    },
                                    {
                                        "type": 2,
                                        "style": 2,
                                        "label": "Cancel",
                                        "custom_id": "cancel_destructive_action",
                                    },
                                ],
                            }
                        ],
                    },
                }
            ),
        }

    if command_name == "setup-verify":
        channel_id = payload["channel_id"]
        card_payload = {
            "embeds": [
                {
                    "title": "🔐 • CLUB MEMBER VERIFICATION",
                    "description": (
                        "Welcome to the server! To unlock member channels and resources, "
                        "verify your official club membership below.\n\n"
                        "**How to verify:**\n"
                        "• Click the **Verify Student ID** button below.\n"
                        "• Enter your official university Student ID in the pop-up form.\n"
                        "• Your Member role will be granted automatically."
                    ),
                    "color": 3447003,
                    "footer": {"text": "AWS Learning Club • Verification System"},
                }
            ],
            "components": [
                {
                    "type": 1,
                    "components": [
                        {
                            "type": 2,
                            "style": 1,
                            "label": "Verify Student ID",
                            "emoji": {"name": "🪪"},
                            "custom_id": "open_verify_modal",
                        }
                    ],
                }
            ],
        }
        status = discord_api_request(
            "POST", f"/channels/{channel_id}/messages", card_payload
        )

        if status in (200, 201):
            return ephemeral_response("Verification card posted successfully.")
        return ephemeral_response(
            f"Failed to post verification card (HTTP {status}). Check bot permissions."
        )

    if command_name == "announce":
        options = {
            opt["name"]: opt["value"] for opt in payload["data"].get("options", [])
        }
        target_channel = options["channel"]

        modal_response = {
            "type": 9,
            "data": {
                "custom_id": f"announce_modal:{target_channel}",
                "title": "Compose Club Announcement",
                "components": [
                    {
                        "type": 18,
                        "label": "Announcement Headline",
                        "component": {
                            "type": 4,
                            "custom_id": "announce_title",
                            "style": 1,
                            "max_length": 256,
                            "placeholder": "e.g. 🚀 • Upcoming AWS Workshop",
                            "required": True,
                        },
                    },
                    {
                        "type": 18,
                        "label": "Announcement Body (Supports Markdown)",
                        "description": "Use Enter for new lines and > for blockquotes.",
                        "component": {
                            "type": 4,
                            "custom_id": "announce_body",
                            "style": 2,
                            "max_length": 4000,
                            "placeholder": "Write your announcement here...",
                            "required": True,
                        },
                    },
                ],
            },
        }
        return {
            "statusCode": 200,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps(modal_response),
        }

    return ephemeral_response("Unknown command.")


def handle_component_click(payload: dict) -> dict:
    """Routes button clicks (verification modal trigger and destructive-action confirmations)."""
    custom_id = payload["data"].get("custom_id", "")

    if custom_id == "open_verify_modal":
        modal_response = {
            "type": 9,
            "data": {
                "custom_id": "verify_modal_submit",
                "title": "Club Member Verification",
                "components": [
                    {
                        "type": 18,
                        "label": "University Student ID",
                        "description": "Enter your official university student ID number",
                        "component": {
                            "type": 4,
                            "custom_id": "student_id_input",
                            "style": 1,
                            "min_length": 4,
                            "max_length": 25,
                            "placeholder": "e.g. 2023-101234",
                            "required": True,
                        },
                    }
                ],
            },
        }
        return {
            "statusCode": 200,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps(modal_response),
        }

    if custom_id == "cancel_destructive_action":
        return {
            "statusCode": 200,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps(
                {
                    "type": 7,
                    "data": {
                        "content": "Action cancelled. No changes were made.",
                        "components": [],
                    },
                }
            ),
        }

    if custom_id.startswith("confirm_reset:"):
        caller_roles = set(payload.get("member", {}).get("roles", []))
        if not (caller_roles & ALLOWED_ROLE_IDS):
            return ephemeral_response(
                "You do not have the required role to confirm this action."
            )

        _, target_user_id, delete_flag = custom_id.split(":", 2)
        result_msg = execute_user_reset(target_user_id, delete_id=(delete_flag == "1"))

        return {
            "statusCode": 200,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps(
                {
                    "type": 7,
                    "data": {"content": result_msg, "components": []},
                }
            ),
        }

    return ephemeral_response("Unhandled button interaction.")


def handle_modal_submit(payload: dict) -> dict:
    """Routes verification, announcement, roster-seeding, and rollover confirmation modals."""
    custom_id = payload["data"].get("custom_id", "")
    components = payload["data"].get("components", [])

    if custom_id == "confirm_rollover_modal":
        caller_roles = set(payload.get("member", {}).get("roles", []))
        if not (caller_roles & ALLOWED_ROLE_IDS):
            return ephemeral_response(
                "You do not have the required role to run a rollover."
            )

        typed = extract_modal_input(components, "rollover_confirm_text").strip()
        if typed != "CONFIRM":
            return ephemeral_response(
                "Rollover aborted: you must type `CONFIRM` in all caps."
            )

        result = run_annual_rollover(purge_table=True)
        return ephemeral_response(f"Rollover complete: `{result['body']}`")

    if custom_id == "seed_roster_modal":
        caller_roles = set(payload.get("member", {}).get("roles", []))
        if not (caller_roles & ALLOWED_ROLE_IDS):
            return ephemeral_response(
                "You do not have the required role to update the roster."
            )

        raw_block = extract_modal_input(components, "raw_ids_input")
        tokens = re.split(r"[\s,;]+", raw_block.strip())
        unique_ids = {normalize_id(tok) for tok in tokens if normalize_id(tok)}

        if not unique_ids:
            return ephemeral_response("No valid Student IDs were found in your input.")

        for sid in unique_ids:
            MEMBERS_TABLE.update_item(Key={"student_id": sid})

        return ephemeral_response(
            f"Added/verified **{len(unique_ids)}** Student ID(s) in the roster."
        )

    if custom_id.startswith("announce_modal:"):
        caller_roles = set(payload.get("member", {}).get("roles", []))
        if not (caller_roles & ALLOWED_ROLE_IDS):
            return ephemeral_response(
                "You do not have the required role to post announcements."
            )

        target_channel = custom_id.split(":", 1)[1]
        title = extract_modal_input(components, "announce_title")
        body_text = extract_modal_input(components, "announce_body")

        embed_payload = {
            "embeds": [
                {
                    "title": title,
                    "description": body_text,
                    "color": 16753920,
                }
            ]
        }
        status = discord_api_request(
            "POST", f"/channels/{target_channel}/messages", embed_payload
        )
        if status in (200, 201):
            return ephemeral_response(f"Announcement published to <#{target_channel}>.")
        return ephemeral_response(
            f"Failed to post announcement (HTTP {status}). Check bot permissions in that channel."
        )

    if custom_id == "verify_modal_submit":
        raw_student_id = extract_modal_input(components, "student_id_input")
        cleaned_id = normalize_id(raw_student_id)

        if not cleaned_id:
            return ephemeral_response("Please enter a valid Student ID.")

        member = payload.get("member", {})
        user = member.get("user", {})

        user_id = user.get("id", "")
        username = user.get("username", "unknown")
        display_name = member.get("nick") or user.get("global_name") or username

        claimed, is_new_claim, error_msg = claim_student_id(
            cleaned_id, user_id, username, display_name
        )
        if not claimed:
            return ephemeral_response(error_msg)

        status = discord_api_request(
            "PUT",
            f"/guilds/{GUILD_ID}/members/{user_id}/roles/{MEMBER_ROLE_ID}",
        )

        if status == 204:
            if GUEST_ROLE_ID:
                discord_api_request(
                    "DELETE",
                    f"/guilds/{GUILD_ID}/members/{user_id}/roles/{GUEST_ROLE_ID}",
                )
            if is_new_claim:
                return ephemeral_response(
                    f"Verified! Student ID `{raw_student_id.strip()}` has been linked to your account. "
                    "Welcome to the club!"
                )
            return ephemeral_response(
                f"Welcome back! Your existing verification for `{raw_student_id.strip()}` has been restored."
            )

        # Only roll back if this was a brand-new claim so returning members keep their record
        if is_new_claim:
            release_student_id(cleaned_id)
        return ephemeral_response(
            f"Your ID matched, but role assignment failed (HTTP {status}). "
            "Please notify an admin to check the bot's role hierarchy."
        )

    return ephemeral_response("Unknown modal submission.")


def lambda_handler(event: dict, context: object) -> dict:
    """AWS Lambda entry point for Discord Function URL and EventBridge Scheduler."""
    # Internal scheduled/manual trigger (EventBridge Scheduler or Lambda Test console)
    if "headers" not in event and event.get("action") == "annual_rollover":
        return run_annual_rollover(purge_table=event.get("purge_table", True))

    headers = {k.lower(): v for k, v in event.get("headers", {}).items()}
    raw_body = event.get("body", "")

    if not verify_discord_signature(headers, raw_body):
        return {"statusCode": 401, "body": "Invalid request signature"}

    payload = json.loads(raw_body)
    interaction_type = payload.get("type")

    if interaction_type == 1:
        return {
            "statusCode": 200,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps({"type": 1}),
        }
    if interaction_type == 2:
        return handle_slash_command(payload)
    if interaction_type == 3:
        return handle_component_click(payload)
    if interaction_type == 5:
        return handle_modal_submit(payload)

    return {"statusCode": 400, "body": "Unhandled interaction type"}
