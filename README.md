# Telegram Auto Filter Bot

A search bot for your own channels. Connect one or more channels, the bot indexes their files, and people type a name in a group (or in private chat) to get matching files as buttons with pages.

Everything is stored in one SQLite file with built-in full-text search. No MongoDB is needed.

## How it works
1. You add the bot as admin in a channel and index it (old files and all new posts).
2. In a group you authorized, a member types a name, for example `ocean life`.
3. The bot replies with a list of matching files (10 per page, Prev / Next buttons).
4. The member taps a file. In a group this opens the bot's private chat, and the file arrives there. In private chat the file is sent straight away.

Files are copied inside Telegram, so the server does not download anything.

## Features
- Several channels at once; new posts are indexed automatically
- Old files are indexed with `/addindex` (re-running it never creates duplicates)
- Search ignores case, dots, underscores, dashes and accents; word starts work (`spac` finds `Space...`)
- Only the person who searched can flip the pages
- Result lists in groups delete themselves after a few minutes
- Force-subscribe, auto-delete of delivered files, protect content, custom caption
- Authorized groups only, so nobody can add your bot to a random group and use it
- Files deleted from the channel are removed from the search automatically

## Setup
1. Create the bot with @BotFather. Then in BotFather: `/setprivacy` -> choose your bot -> **Disable**. Without this the bot cannot see normal messages in groups.
2. Add the bot as **admin** in each channel you want to search.
3. Start the bot, open it in private chat and index a channel:
   ```
   /addindex -1001234567890 5200
   ```
   `5200` is the number at the end of the link of the newest message in the channel (`t.me/c/1234567890/5200`). Indexing runs in the background; use `/stopindex` to stop it.
4. Add the bot to your group, make it admin if you want it to delete messages there, and send `/authorize` inside the group (admins only).
5. Type a name in the group to test.

## Environment variables
| Name | Required | Default | Description |
|------|----------|---------|-------------|
| API_ID | Yes | | Numeric API ID from my.telegram.org |
| API_HASH | Yes | | API hash from my.telegram.org |
| BOT_TOKEN | Yes | | Token from @BotFather |
| OWNER_ID | No | set in code | Owner's Telegram ID |
| ADMIN_IDS | No | empty | Extra admins, comma separated |
| AUTO_DELETE_MINUTES | No | 0 | Starting value for deleting delivered files (0 = off) |
| RESULT_DELETE_MINUTES | No | 5 | Starting value for deleting result lists in groups |
| PROTECT_CONTENT | No | false | Starting value for blocking forward/save |
| RESULTS_PER_PAGE | No | 10 | Between 3 and 15 |
| SEARCH_COOLDOWN_SECONDS | No | 3 | Minimum time between two searches by the same person |
| DATA_DIR | No | `data` | Folder for the database and session file |

## Admin commands (private chat)
| Command | What it does |
|---------|--------------|
| `/addindex CHAT_ID LAST_ID` | Connect a channel and index its files |
| `/stopindex` | Stop a running index job |
| `/channels`, `/removechannel CHAT_ID` | List channels / remove one with its files |
| `/groups` | List authorized groups |
| `/pmsearch on\|off` | Allow search in private chat |
| `/noresultmsg on\|off` | Reply "No files found" in groups (off by default, so normal chat is not answered) |
| `/setautodelete MIN`, `/setresultdelete MIN` | Auto-delete times (0 = off) |
| `/protect on\|off` | Block forwarding and saving |
| `/setcaption TEXT\|off` | Custom caption with `{filename}`, `{size}`, `{caption}` |
| `/addfsub CHAT`, `/delfsub CHAT_ID`, `/fsub` | Force-subscribe channels |
| `/stats` | Summary |

Inside a group: `/authorize` and `/unauthorize` (admins only).

## Run
```bash
pip install -r requirements.txt
export API_ID=123456
export API_HASH=your_hash
export BOT_TOKEN=your_token
python AutoFilterBot.py
```

## Run 24/7 on a VPS (systemd)
Create `/etc/systemd/system/autofilterbot.service`:

```ini
[Unit]
Description=Auto Filter Bot
After=network.target

[Service]
WorkingDirectory=/home/ubuntu/autofilter
Environment=API_ID=123456
Environment=API_HASH=your_hash
Environment=BOT_TOKEN=your_token
ExecStart=/usr/bin/python3 AutoFilterBot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now autofilterbot
journalctl -u autofilterbot -f
```

## Important
- Keep the `data` folder and back up `data/autofilter.db`. It holds the whole index.
- File links inside the bot use the file's number in the index, so anyone who can open the bot can fetch any indexed file. Treat every indexed file as public to your users.
- Only index files you have the right to share.
- Do not run this on Render's free plan: files are deleted on restart and the index would be lost.
- Never commit API_HASH or BOT_TOKEN to GitHub.
