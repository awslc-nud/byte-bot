# Club Discord Verification & Operations Bot

Serverless Discord HTTP Interactions bot built on **AWS Lambda** and **Amazon DynamoDB** for the **AWS Learning Club — National University Dasmariñas**.

> **Looking for day-to-day slash command instructions?** See the **[Officer Operations Manual](docs/OFFICER_MANUAL.md)**.

---

## 1. Architecture Overview

Instead of running a persistent WebSocket gateway bot, this system uses **Discord HTTP Interactions** routed directly to an AWS Lambda Function URL:

1. **Ingress & Security:** Discord sends signed `POST` payloads (`X-Signature-Ed25519` + `X-Signature-Timestamp`) to the Lambda `prod` alias Function URL. `lambda_function.py` verifies the signature using `PyNaCl` before executing any business logic.
2. **1-to-1 Atomic Verification:**
   * Queries the `user-id-index` Global Secondary Index (GSI) on `claimed_by_user_id` to prevent a single Discord account from claiming multiple Student IDs while supporting idempotent re-verification if a member leaves and rejoins.
   * Executes a conditional `UpdateItem` (`attribute_exists(student_id) AND attribute_not_exists(claimed_by_user_id)`) to prevent race conditions or duplicate claims.
3. **Role Swap & Compensating Rollback:** Grants `MEMBER_ROLE_ID` and revokes `GUEST_ROLE_ID` via Discord REST API v10. If Discord returns an error (e.g., `403 Missing Permissions`), the DynamoDB claim is rolled back automatically.
4. **Lifecycle Management:** Supports officer-driven roster uploads (`/seed-roster`), individual resets (`/reset-user`), and end-of-year membership rollovers (`/rollover` or EventBridge Scheduler).

```text
Discord User / Officer
       │ (Signed HTTP POST)
       ▼
AWS Lambda Function URL (prod alias)
       ├──► PyNaCl Ed25519 Signature Check
       ├──► Amazon DynamoDB (discord-club-members + user-id-index GSI)
       └──► Discord REST API v10 (Role Assignment & Embeds)
```

---

## 2. Repository Structure


```text
├── README.md                 # System architecture, AWS setup, deployment & engineering guide
├── docs/
│   └── OFFICER_MANUAL.md     # Non-technical slash command guide for club officers
├── lambda_function.py        # Production AWS Lambda handler

├── register_commands.py      # One-time CLI utility to register guild slash commands
└── requirements.txt          # Python dependencies (pynacl)
```

---

## 3. DynamoDB Schema

* **Table Name:** `discord-club-members`
* **Partition Key:** `student_id` (`String`) — normalized uppercase alphanumeric ID (e.g., `2023101234`)
* **Capacity Mode:** Provisioned (`2 RCU` / `2 WCU`, Auto Scaling disabled to stay strictly inside AWS Always-Free Tier)

### Global Secondary Index (GSI)
* **Index Name:** `user-id-index`
* **Partition Key:** `claimed_by_user_id` (`String`)
* **Projected Attributes:** `ALL` (or `KEYS_ONLY`)
* **Capacity:** Provisioned (`1 RCU` / `1 WCU`)


### Item Attributes (Once Claimed)
| Attribute | Type | Description |
| :--- | :--- | :--- |
| `student_id` | `String` | Primary key; normalized Student ID |
| `claimed_by_user_id` | `String` | Discord snowflake user ID |
| `claimed_by_username` | `String` | Discord username at time of claim |
| `claimed_by_display_name` | `String` | Server nickname or global display name |
| `claimed_at` | `String` | ISO-8601 UTC timestamp |

---


## 4. AWS IAM & Lambda Configuration

### IAM Inline Policy (`ClubMembersDynamoDBAccess`)
Attach to the Lambda execution role (`club-bot-execution-role`) alongside `AWSLambdaBasicExecutionRole`:


```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "AllowClubMembersTableAndIndexOperations",
      "Effect": "Allow",
      "Action": [
        "dynamodb:GetItem",
        "dynamodb:UpdateItem",
        "dynamodb:DeleteItem",
        "dynamodb:BatchWriteItem",
        "dynamodb:Scan",
        "dynamodb:Query"
      ],
      "Resource": [
        "arn:aws:dynamodb:ap-southeast-2:<ACCOUNT_ID>:table/discord-club-members",
        "arn:aws:dynamodb:ap-southeast-2:<ACCOUNT_ID>:table/discord-club-members/index/*"
      ]
    }
  ]
}
```

### Lambda Runtime & Environment Variables
* **Runtime:** Python 3.15+ (x86_64 or arm64)

* **Timeout:** `1 minute` (required so annual rollovers across ~100 members do not time out)
* **Function URL:** `AuthType: NONE` on the `prod` alias

| Environment Variable | Description |
| :--- | :--- |
| `DISCORD_PUBLIC_KEY` | Ed25519 Public Key from Discord Developer Portal → General Information |
| `DISCORD_BOT_TOKEN` | Bot token from Discord Developer Portal → Bot |
| `DISCORD_GUILD_ID` | Target Discord server (guild) ID |
| `MEMBER_ROLE_ID` | Role ID granted upon successful verification |
| `GUEST_ROLE_ID` | Default unverified role ID removed upon verification & restored on rollover |
| `DYNAMODB_TABLE` | DynamoDB table name (`discord-club-members`) |
| `ALLOWED_ROLE_IDS` | Comma-separated list of Officer/Admin role IDs authorized to run admin commands |


---

## 5. Packaging, Deployment & Command Registration


### Build & Deploy Lambda Zip
> **Note:** Build dependencies using `--platform manylinux2014_x86_64` (or `aarch64` if running arm64 Lambda) so `PyNaCl` compiled C binaries match the AWS Lambda Linux runtime.

```bash
pip install --platform manylinux2014_x86_64 --target ./package --implementation cp --python-version 3.15 --only-binary=:all: pynacl
rm -f deployment.zip
cd package && zip -r ../deployment.zip . && cd ..
zip deployment.zip lambda_function.py
```

1. Upload `deployment.zip` to the Lambda function (`$LATEST`).
2. Publish a new immutable version (**Actions → Publish new version**).
3. Point the `prod` alias to the new version.


### Register Guild Slash Commands
Run once whenever command names, descriptions, or options change:

```bash
DISCORD_APP_ID="<APP_ID>" \
DISCORD_GUILD_ID="<GUILD_ID>" \
DISCORD_BOT_TOKEN="<BOT_TOKEN>" \
python3 register_commands.py
```

---

## 6. Automating the Annual Rollover (EventBridge Scheduler)

To schedule an automatic yearly reset without hitting Discord's 3-second HTTP interaction timeout:
1. Open **Amazon EventBridge → Schedules → Create schedule**.

2. Set a recurring cron schedule (e.g., `0 0 1 8 ? *` in `Asia/Manila` for August 1).

3. Target the `prod` alias of your Lambda function with payload:
   ```json
   {
     "action": "annual_rollover",
     "purge_table": true
   }
   ```

---

## 7. Discord Server Prerequisites

1. **Role Hierarchy:** In **Server Settings → Roles**, drag the bot's role strictly **above** both `Member` and `Guest`.
2. **Verification Channel (`#verify-here`):**

   * `@everyone`: `View Channel = ❌`
   * `Guest`: `View Channel = ✅`, `Send Messages = ❌`
   * `Member`: `View Channel = ❌`
   * `Officers` & `Bot`: `View Channel = ✅`
