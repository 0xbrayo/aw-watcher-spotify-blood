# spotify + aw-watcher-spotify, in Blood

- `spotify/`: a Spotify Web API client library, modelled on [rspotify](https://github.com/ramsayleung/rspotify).
- `aw-watcher-spotify/`: an [ActivityWatch](https://activitywatch.net) watcher that records what you play, built on it.
- `vendor/aw_client/`: a copy of `lib/` from `aw-client-blood`. Only a test differs, so that it also passes on Windows.

Built with [Blood](https://github.com/anomalyco/blood) 0.0.28 (`blood toolchain install 0.0.28`; `workspace.blood` pins it,
so your default version can stay as it is). The first build downloads a prebuilt AWS-LC, checked against a pinned hash.

> **TLS:** HTTPS goes through [AWS-LC](https://github.com/aws/aws-lc) (`tls.awslc`), not Blood's own TLS. AWS-LC is
> widely used and maintained by AWS, but Blood's authors call their bindings to it unaudited and Blood itself pre-alpha.
> It speaks TLS 1.3 only, and is native code linked into the watcher. The watcher has no client secret, and its token can
> only read what is playing and what played recently.

## The watcher

1. Create an app in the [Spotify dashboard](https://developer.spotify.com/dashboard) and add `http://127.0.0.1:8088` to
   its Redirect URIs. An app made for the Python aw-watcher-spotify works as it is. The app's owner needs Spotify Premium.
2. Build it, and run it once to create the config file:

   ```sh
   export PATH="$HOME/.blood/bin:$PATH"
   blood build aw_watcher_spotify.main -o bin/aw-watcher-spotify
   bin/aw-watcher-spotify
   ```

3. Put the app's client ID in the file it names, and run it again. Your browser opens once to log in.

The config is the Python watcher's file, `aw-watcher-spotify.toml`, in ActivityWatch's config folder
(`~/Library/Application Support/activitywatch/aw-watcher-spotify/` on macOS):

```toml
[aw-watcher-spotify]
client_id = "your client ID"
# redirect_uri = "http://127.0.0.1:8088"
# poll_time = 5.0        # seconds between checks while something plays
# idle_poll_time = 30.0  # and at most while nothing does
```

It writes to the same bucket (`aw-watcher-spotify_<hostname>`) with the same `title`, `artist`, `album` and `uri` as the
Python watcher, so run only one of the two. It leaves out `popularity`, which Spotify removed in February 2026.

- While ActivityWatch is down, events wait on disk and are sent later.
- Plays it missed are filled in from Spotify's history: since the last recorded event at each start, and after 10 minutes
  without a successful check, as when the computer slept. `--sync 7d` (or `24h`, `30m`) reaches further back. Spotify only
  keeps about the last 50 plays, without podcasts, and doesn't report pauses, so a play's start is an estimate.
- When a song changes between two checks, Spotify's position in the new one gives the time it changed.
- It logs to `aw-watcher-spotify.log` in ActivityWatch's log folder (`~/Library/Logs/activitywatch/aw-watcher-spotify/` on
  macOS), and renames it to `-old.log` at 8 MB.
- If aw-server-rust on this computer has an `[auth] api_key` in its config, the watcher uses it. It never sends the key to
  a server elsewhere.
- Failed polls back off up to 5 minutes, or longer if Spotify's `Retry-After` says so.
- Spotify ends every login after 6 months. The watcher then opens the browser again.

`--help` lists the options, such as `--sync`, `--testing`, `--port` and `--no-browser`.

## The library

```blood
namespace my_app

pub fn main() -> u8 {
    provide {
        std.sys.Host, http.DnsLookup, tls.awslc.Sys, tls.awslc.Live,
        http.ClientFetch(http.ClientFetchConfig.default()), spotify.TokenStore.Discard,
    } {
        let client = spotify.Spotify.client_credentials("client id", "client secret")
        try {
            let track = client.track(spotify.Id.parse("spotify:track:4uLU6hMCjMI75M1A2tKUQC")?)?
            std.sys.Stdio.eprintln(track.name)
            0
        } catch {
            e => { std.sys.Stdio.eprintln("$e"); 1 }
        }
    }
}
```

The program picks the TLS backend, so it needs these next to `spotify` in its `package.blood`, and the `grants` from this
repository's `workspace.blood`:

```blood
Dep { name: "http", source: .Blood, caps: [.Clock, .Fs, .Net, .Process, .Random, .Scheduler] }
Dep { name: "tls.awslc", source: .Blood, allow_ffi: true, caps: [.Fs, .Random] }
```

| rspotify | here |
|---|---|
| `ClientCredsSpotify` | `Spotify.client_credentials(id, secret)` |
| `AuthCodeSpotify` | `Spotify.auth_code(id, secret, redirect_uri, scopes)` |
| `AuthCodePkceSpotify` | `Spotify.pkce(id, redirect_uri, scopes)` |
| `prompt_for_token` | `begin_login`, then `wait_for_login` (catches the redirect) or `finish_login` (takes the URL) |
| token cache file | the `TokenStore` service: `TokenStore.File(path)`, `TokenStore.Discard`, or your own layer |
| `TrackId`, `AlbumId`, … | `Id`, which knows its kind; each call checks it |
| paginated streams | `Page<T>` and `next_page` |

Tokens refresh by themselves, before they expire and after a 401. It covers the catalog, search, library, playlists and
player as they are since Spotify's 2026 changes. Audiobooks, playlist cover images and the endpoints Spotify removed are
left out.

## Downloads and releases

GitHub Actions (`.github/workflows/build.yml`) tests and builds every push for Linux (x86-64 and ARM), macOS (Apple
silicon and Intel) and Windows (x86-64). To release a version:

1. Set it in `aw-watcher-spotify/package.blood` and twice in `aw-watcher-spotify/main.blood` (`VERSION` and the
   `cli.Command` line).
2. Push a tag such as `v0.1.0`. That makes a draft release with the binaries and their checksums.
3. Check the draft on GitHub and publish it.

The Linux binaries are built on Ubuntu 24.04 and may not start on older systems, and the macOS ones need macOS 15. None are
signed, so macOS and Windows warn about a downloaded copy. On macOS, `xattr -d com.apple.quarantine aw-watcher-spotify`
clears that.

## Tests

```sh
blood test
python3 tests/e2e.py bin/aw-watcher-spotify
```

The second one runs the built watcher against mock Spotify and ActivityWatch servers, in about 15 seconds.

## Licence

[MIT](LICENSE). The binaries also contain Blood and AWS-LC; their licences are in the `licenses` folder of each download.
