# copilot-companion

Record or upload audio from your phone or browser, have it transcribed by Whisper on a PC you choose, then
read and download the transcript.

```
app (phone, browser) ──audio──▶ server ──audio──▶ the PC assigned to that user (whisper)
          ◀──transcript──          │   ◀──transcript──
                                   └── admin page: PCs, users, progress, activity
```

- **Your login decides the PC.** An admin gives each user a PC: the server itself or any other one.
- **PCs connect out to the server**, so they need no open port. If a PC is off, its recordings wait. If it
  goes silent halfway, the recording is queued again; after three times it is marked as failed.
- **Audio is deleted once transcribed**, unless the user keeps it, by default or per recording. If
  transcription fails, the audio stays until the user retries or deletes it.
- Transcripts download as TXT, SRT, VTT or JSON. Kept audio can be played from any line, or downloaded.

The decoding and Whisper code comes from [stellarica-copilot](https://github.com/stellarica/stellarica-copilot),
included as a wheel in `vendor/`. Nothing else has to be installed with pip.

## Server

Needs Python 3.11+. To transcribe on the server too, it also needs what a PC needs (below); without that
it only forwards audio.

```sh
python3 companion.py serve                   # this computer only: http://127.0.0.1:8770
python3 companion.py serve --host 0.0.0.0    # reachable from your network
```

The first start prints the password of the `admin` user. Sign in at `/admin/`, add your PCs, then add users
and pick a PC for each.

**Outside your home network, put it behind HTTPS** (Tailscale Serve, Caddy, Cloudflare Tunnel) and keep
`--host 127.0.0.1`. Over plain http, passwords and audio cross the network unencrypted, and browsers
refuse to record on http pages, except on `localhost`. The Android app can record either way. Cloudflare's free plan limits an
upload to 100 MB.

Everything is stored in `~/.local/share/copilot-companion` (`--data` changes it). To add an admin when all
passwords are lost: `python3 companion.py add-user NAME --admin`.

## A PC that transcribes

Needs Python 3.11+, `ffmpeg`, `whisper-server` from [whisper.cpp](https://github.com/ggml-org/whisper.cpp)
in the PATH, and a [GGML model](https://huggingface.co/ggerganov/whisper.cpp).

1. In the admin page, choose **Add a PC**. It shows a command and a token.
2. On the PC, run that command from a copy of this repository, and paste the token when asked:

```sh
python3 companion.py agent --server https://your-server --model ~/models/ggml-large-v3-turbo-q5_0.bin
```

The address and token are remembered, so later `agent` alone is enough; `--model` is not remembered, but
`COMPANION_MODEL` can hold it. `--whisper-url` uses a whisper-server you already run. The model is unloaded
after five idle minutes to free graphics memory. `deploy/` has systemd units for both sides.

## App

- **Browser:** open the server's address. It can be installed from the browser's menu.
- **Android:** build it, install the APK, and enter the server's address when signing in.

```sh
cd mobile && npm ci && npm run apk   # needs JDK 21 and ANDROID_HOME
# → mobile/android/app/build/outputs/apk/debug/app-debug.apk
```

This is a debug build, signed with the key of the machine that made it: updating needs the same machine, or
uninstalling first. Each CI run also has an APK attached.

## Limits

- Recording needs the app open with the screen on, and a recording lives in memory until it is uploaded.
- One PC transcribes one recording at a time. Files can be up to 2 GB; video files are refused.
- There are no speaker names.
- Admins see file names, users and progress, but not transcripts. Whoever runs the server can read its database.
- The agent should work on Windows and macOS but has only been run on Linux.

## Develop

| Path | What |
|---|---|
| `companion/store.py` | Database, queue, leases |
| `companion/server.py` | HTTP API and web pages |
| `companion/agent.py` | The transcribing loop, used by PCs and by the server itself |
| `web/app`, `web/admin` | The two web apps: plain JavaScript, no build step |
| `mobile` | Capacitor wrapper that puts `web/app` in an Android app |

```sh
python3 -m pytest     # needs ffmpeg; uses a stand-in for whisper
```

To update the Whisper code, build a wheel in stellarica-copilot (`pip wheel --no-deps -w dist .`) and replace
the one in `vendor/`.
