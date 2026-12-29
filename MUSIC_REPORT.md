# TGStremio Music: Development Report (29 December 2026)

## Summary
The planned features are built into your master zip. They pass 39 automated checks against a
**stand-in database and Telegram**. They have **not** run against real Telegram, real MongoDB,
Heroku or any BitChord app.

## What was built
| Area | Delivered |
|---|---|
| Web panel `/music` | Admin login; Home, Library, Channels, Connect, Settings; desktop and phone layouts |
| Official BitChord | Addon manifest, search, stream; signed audio links valid 6 hours |
| Browsing (BitChord fork) | Subsonic/OpenSubsonic API: artists, albums, songs, search, covers, genres, play, playlists, stars, play counts, lyrics |
| Indexing | New uploads; history scan with the Userbot, resumable after restart, waits on FloodWait |
| Metadata | FLAC, MP3, M4A, OGG tags; embedded covers; manual edits survive rescans; hide and restore |

## Test results
| Tested | Result |
|---|---|
| Anonymous access to admin actions | Blocked |
| Wrong key, altered link, rotated key | Rejected |
| Scan: restart, FloodWait, rescan | Resumed, no duplicates |
| Edit and hide, then re-index | Both kept |
| Subsonic with an independent client library (py-sonic) | Ping, artists, album, search, album list worked |
| Subsonic XML and JSON | XML parses, JSON behaves |
| Tag reading on generated FLAC, MP3, M4A, OGG | Worked |
| Panel in a headless browser, with sample data | No script errors at desktop and phone width |

Playback in these tests used a fake streamer. The real streaming code was checked earlier only for
a `HEAD` range request.

## Changes to existing files
`Backend/fastapi/main.py` (a few lines), `requirements.txt`, `pyproject.toml`, `uv.lock`
(adds `mutagen`). Everything else is new, in `Backend/music/`.

## Deploy
1. Use a test app, bot and database first. Never run one bot or Userbot session in two places.
2. Push these files to your fork. Set `UPSTREAM_REPO` and `UPSTREAM_BRANCH` to the fork, in the
   environment AND database settings, or `update.py` overwrites the new code at start.
3. Use an always-on dyno and set `BASE_URL` to your HTTPS address.
4. Change the default admin password, open `/music`, turn music on.
5. Add a private channel where the bot is admin and that TGStremio does not already use.
6. For old files press **Scan history** (needs the Userbot in that channel).
7. Official BitChord: Connect > Generate new key > add the manifest URL as an addon.
8. BitChord fork: Connect > Generate new password > enter URL, username and password.

## Acceptance checks on your side
- [ ] A new FLAC plays and seeks in official BitChord (Android and desktop)
- [ ] The fork connects, browses, shows covers and plays
- [ ] A history scan finds your old files
- [ ] After a restart the music code is still there
- [ ] Stremio playback still works

## Known limits
- ZIP albums and split files are not supported.
- BitChord app authentication is not built (desktop cannot pass it); the app may say "Outdated addon".
- Files with missing tags stay out of search until you edit them.
- Covers are not resized; covers over 1.5 MB are skipped.
- Browsing loads the whole library per request. Fine for a small library; not measured for large ones.
- No transcoding: the original file is always sent.

## Security notes
- The music app password is stored **unencrypted** in MongoDB (the design said encrypted).
- Addon keys and Subsonic logins are in URLs, so Heroku router logs contain them.
- The failed-login limit relies on the proxy's client address; without a proxy it can be bypassed.
- Existing TGStremio behaviour worth fixing: the stored Userbot session is only compressed and
  re-encoded, not encrypted. Anyone who can read your database can use that Telegram account.
