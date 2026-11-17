# Officer Operations Manual — Club Verification Bot

This guide covers how club officers manage member verification, update the Student ID roster, post announcements, and run annual membership resets inside Discord.

> **Access Requirement:** Only members holding an authorized Officer/Executive role (`ALLOWED_ROLE_IDS`) can execute these commands. All command responses and confirmations are **ephemeral** (visible only to you).

---

## 1. Initial Setup: Posting the Verification Card

Run this once in your designated verification channel (e.g., `#verify-here`):

```text

/setup-verify

```

* Posts the persistent **Club Member Verification** embed with the **Verify Student ID** button.
* When a member clicks the button and submits a valid Student ID:
  1. Their Student ID is locked to their Discord account (cannot be reused by another account).

  2. They are automatically granted the **Member** role and stripped of the **Guest** role.
  3. `#verify-here` disappears from their channel list automatically.

---

## 2. Adding or Updating Student IDs (`/seed-roster`)

Use `/seed-roster` at the start of the semester or whenever new members register.

### Option A: Bulk Upload via CSV or JSON File (Recommended for Full Rosters)
1. Export your member list from Google Sheets or Excel as `.csv` (with a `student_id` or `Student ID` column) or `.json`.
2. Run:
   ```text
   /seed-roster file:<attach your .csv or .json file>
   ```
3. The bot normalizes formatting (stripping spaces and hyphens automatically) and adds all new IDs.


### Option B: Quick Paste Modal (Best for 1 to ~250 Members)
1. Run `/seed-roster` **without** attaching a file and press **Enter**.
2. A pop-up form appears—type a single Student ID or paste a list separated by new lines, commas, or spaces (up to 4,000 characters), then click **Submit**.

> **Safe Mid-Semester Updates:** Uploading an updated roster or pasting new IDs **never overwrites** members who have already verified.

---

## 3. Resetting a Single Member (`/reset-user`)

Use `/reset-user` if a member verified using the wrong Discord account, needs to re-verify, or was mistakenly added to the roster.


```text
/reset-user user:@MemberName delete_id:<True|False>
```

* **`user`** *(Required)*: Select the Discord member to reset.
* **`delete_id`** *(Optional, default `False`)*:
  * **`False` (Unlink):** Removes their `Member` role, restores `Guest`, and frees their Student ID so it can be claimed again.
  * **`True` (Delete):** Removes their `Member` role, restores `Guest`, and **permanently deletes** that Student ID from the database.
* **Confirmation:** The bot displays an ephemeral preview showing which Student ID(s) are linked to that user. Click **Confirm Reset** (red) to execute or **Cancel** to abort.

---

## 4. Posting Official Announcements (`/announce`)

Publish formatted announcements as clean Discord embeds without needing webhook URLs:

```text
/announce channel:#announcements
```

1. Select the target text or announcement channel.
2. Fill in the **Announcement Headline** and **Announcement Body** (supports standard Discord Markdown such as `**bold**`, bullet lists, and `>` blockquotes).
3. Click **Submit** to publish immediately.

---

## 5. End-of-Year Membership Rollover (`/rollover`)


> ⚠️ **DESTRUCTIVE ACTION:** Running a rollover reverts **every** verified member back to `Guest`, removes their `Member` role, and **deletes the entire Student ID database** so next academic year starts fresh. Back up your master roster spreadsheet before running this.

1. Run:
   ```text
   /rollover
   ```
2. In the confirmation pop-up, type **`CONFIRM`** in all capital letters and click **Submit**.
3. Once complete, upload the new academic year's roster using `/seed-roster`.

---

## 6. Troubleshooting Quick Reference

| Symptom | Cause | Fix |

| :--- | :--- | :--- |
| *"Your ID matched, but role assignment failed (HTTP 403)"* | Someone dragged the `Member` or `Guest` role above the bot's role in Server Settings. | Go to **Server Settings → Roles** and drag the bot's role back above `Member` and `Guest`. |
| *"That Student ID is either not on the official club roster or has already been claimed..."* | Either the ID wasn't uploaded via `/seed-roster`, or another account already claimed it. | Run `/seed-roster` to add the ID, or check if an officer needs to `/reset-user` the previous claim. |
| Verified member accidentally left the server and rejoined | Discord strips roles when a user leaves a server. | Have them click **Verify Student ID** again with their own ID—the bot recognizes their account and restores their `Member` role automatically. |
