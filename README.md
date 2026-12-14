# pluto-resolver

Your own Pluto TV playlist, guide and **self-healing stream links** for Jellyfin, Plex, Kodi, TVHeadend
and anything else that reads M3U + XMLTV. No account, no third-party services, no dependencies
(Python 3.8+ standard library only).

> Unofficial. Not affiliated with or endorsed by Pluto TV / Paramount. It only talks to Pluto's own
> public, anonymous endpoints, the same ones the Pluto web player uses, and it never touches or
> removes ads. For personal use. Pluto can change things at any time.

## Why this exists

Pluto stream links carry a short-lived session token. A published playlist full of finished links goes
stale within hours, and that is why community playlists keep breaking. This project doesn't publish
stream links at all:

| Piece | What it does |
|---|---|
| **GitHub Action** (every 3 h) | Builds `pluto_us.m3u` (channel list), `pluto_us.xml.gz` (guide), `channels.json` and `status.json` and publishes them on the `data` branch. **No tokens and no stream links** are published. |
| **Local helper** (`serve`) | Runs on your own machine. Jellyfin asks it for `http://127.0.0.1:7878/plu-<channelId>.m3u8`; it makes sure it has a valid session, checks the channel's stream answers, repairs itself if not, then answers with a redirect to the real Pluto stream. Video never passes through it. |

### What "self-healing" means

- The Pluto session is renewed before it expires (and a new one is made at once if Pluto rejects it).
- Each channel is checked before it is handed out; if it doesn't answer, the helper makes a brand-new
  session, re-reads the channel list and tries again before giving up.
- Unknown or retired channel IDs get a clean 404 and are written to `state/dead-channels.json`.
- The build refuses to overwrite published files with something worse (too few channels, empty guide),
  so a Pluto outage never wipes your playlist.

## Use it

Playlist and guide (updated every 3 hours):

```
https://raw.githubusercontent.com/Eli1230t2/pluto-resolver/data/pluto_us.m3u
https://raw.githubusercontent.com/Eli1230t2/pluto-resolver/data/pluto_us.xml.gz
```

Stream addresses in the playlist point at the local helper, so you also need to run it:

```
python pluto_resolver.py serve                 # listens on 127.0.0.1:7878
```

**Windows (background task that starts at boot and restarts itself):** in an Administrator PowerShell
run `.\install-windows.ps1`. Python must be installed for all users.

Check it: <http://127.0.0.1:7878/health> and <http://127.0.0.1:7878/status>.

### Other commands

```
python pluto_resolver.py build --out out [--hours 36] [--base-url http://127.0.0.1:7878]
python pluto_resolver.py check --out out            # tests every stream, writes out/status.json
```

Channel IDs in the guide and playlist are Pluto's own IDs (`tvg-id` = channel ID), so they match other
Pluto guides that use native IDs.

## Notes

- Region: Pluto picks the lineup by the IP address that asks. The Action sees the US national lineup;
  the helper on your own machine gets whatever your own connection gets.
- Pluto briefly throttles bursts of requests, so `check` re-tests failures one at a time before calling
  a channel dead.
- Pluto delivers picture and sound as separate streams and inserts its own ad breaks. This project does
  not change that.

MIT licensed.
