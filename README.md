# GW Web Player

Runs the GW client in a browser via WebAssembly. A local Python server handles all cross-origin networking (CDN, login, game TCP) so no browser flags or extensions are required.

## Requirements

- Python 3.7+ (standard library only — no `pip install` needed)

## Setup

Copy `.env.example` to `.env` and fill in your access key:

```
ACCESS_KEY=your-key-here
```

The server reads this at startup and injects it into CDN requests.

## Starting the server

```bash
python3 serve.py          # listens on port 8080
python3 serve.py 9000     # custom port
```

Then open **http://localhost:8080/** in your browser.

## Files

| File | Purpose |
|------|---------|
| `index.html` | Main launcher and game player |
| `gw-wasm-downloader.html` | Standalone tool to download WASM/game files from the CDN |
| `serve.py` | Local development server — static file serving + all proxy routes |
| `.env` | Access key configuration (gitignored) |
| `assets/public/logo.svg` | Logo shown in the launcher and loading screen |

## Server routes

| Route | Proxies to |
|-------|-----------|
| `/cdn/...` | ArenaNet patching CDN (manifest + chunk files) |
| `/webgate/...` | NCSoft web gateway (login / session) |
| `/account/...` | ArenaNet account management |
| `/ws?d=HOST:PORT` | WebSocket → raw TCP bridge (game servers) |
| `/config` | Local JSON endpoint — serves `accessKey` from `.env` |

## Launcher options

**Proxy mode** (default) — all CDN and login traffic routes through the local server. No CORS issues, works in any browser.

**Direct mode** — CDN and login go straight to ArenaNet. Requires the browser to allow cross-origin requests (e.g. `--disable-web-security` in Chrome). The access key from `.env` is pre-filled automatically.

**WASM variant** — detected automatically at launch:
- `Gw.jspi.wasm` — used when the browser supports WebAssembly JSPI (faster)
- `Gw.wasm` — Asyncify build, works in all browsers

**Preload** — downloads all CDN chunks to browser IndexedDB storage so future logins and map loads are instant. Can be cancelled and resumed.

**Disable audio** — stubs out the Web Audio API so the game runs silently and reduces overhead.

## HUD (in-game overlay)

Once the game launches, a small gear icon appears in the top-right corner:

- **Fullscreen** — toggles browser fullscreen
- **Net Log** — shows a live log of WebSocket connections and XHR rewrites

## How the VFS layer works

Game assets are served as content-addressed chunks from the CDN. The client fetches `manifest.json` to discover all file paths and their chunk hashes, then loads chunks on demand. Chunks are cached in IndexedDB (`GwWeb-image` database) so they survive page reloads.

The `VfsImage` class in `index.html` implements this layer and is exposed to the WASM module as `Module.image`.

## WASM Downloader

Open **http://localhost:8080/gw-wasm-downloader.html** to browse the manifest and download individual files (e.g. `Gw.wasm`, `Gw.jspi.wasm`) directly to disk. Useful for archiving or inspecting specific builds.

Paste a previously saved `manifest.json` into the "Older Versions" section to download files from a specific historical build (chunks are content-addressed and not deleted from the CDN while referenced).
