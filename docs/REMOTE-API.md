# MeshTerm remote app API (protocol 1)

A small WebSocket endpoint built into MeshTerm so the MeshTerm phone app can chat through a Pi from anywhere. It is not a
web server: it answers only `/ws` (anything else gets 404). MeshTerm keeps the radio the whole time, so the Pi keeps
recording messages, nodes and stats while the app is connected.

## Reaching it
- **Home network:** `ws://<pi-ip>:8765/ws` (port is the `remote_port` setting).
- **Away from home:** `wss://<pi-name>.<tailnet>.ts.net/ws` through Tailscale Funnel. No Tailscale app is needed on the phone.
  The Pi's Funnel forwards HTTPS (port 443) to the endpoint; Tailscale supplies the TLS certificate.
- Turn it on at the Pi: **System > Phone app: On**. Funnel is switched on with it if Tailscale is running.

## Pairing (once per phone)
1. At the Pi: **Pair phone (QR)**. It shows a QR code containing
   `meshhop://pair?code=<10 chars>&lan=<ip>:<port>&host=<name>.ts.net` (older apps use the scheme `meshterm://`, same fields)
   (`host` only appears when the public address is active; `code` is single use and expires after 10 minutes).
2. The app scans it, opens a WebSocket (to `host` with `wss://`, else to `lan` with `ws://`) and sends:
   `{"op":"pair","code":"ABCDE23456","name":"My iPhone","id":1}`
3. The Pi answers `{"op":"paired","token":"<43 chars>","re":1}` and closes the connection.
   **Store the token in the Keychain.** It is the phone's permanent login (the Pi keeps only its SHA-256).
   The Pi's **Forget N apps** button revokes every token.
4. Five wrong logins or pairing codes in a minute lock all logins for the rest of that minute.

## Every connection
Send `hello` within 15 seconds or the Pi drops you:
`{"op":"hello","token":"<token>","client":"ios","id":1}`
Reply: `{"op":"hello","ok":true,"proto":1,"version":"1.8.x","node":"<radio name>","connected":true,"max_len":140,"re":1}`
A bad token gives `{"op":"error","error":"not paired"}` and the Pi closes the socket: show the pairing screen.

## Messages
JSON text frames, one object each. A request may carry `"id"`; the reply carries it back as `"re"` and echoes `"op"`.
Failures look like `{"error":"..."}` (and `"op"`, `"re"` as above).

| Request | Reply (besides op/re) |
|---|---|
| `{"op":"state"}` | `node`, `connected`, `status`, `sig`, `version`, `convs` (list), `max_len`, `me` ({lat,lon} or null), `now` |
| `{"op":"msgs","key":"dm:0123456789ab"}` | `key`, `label`, `msgs` (last 200; each `ts`,`who`,`text`,`dir` "in"/"out",`st`,`snr`,`hops`,`id`,`route`) |
| `{"op":"nodes"}` | `nodes` (list of node rows), `me`, `now` |
| `{"op":"node","key":"<12+ hex of public key>"}` | one node's detail row |
| `{"op":"info"}` | Pi and radio details (same as the web app's info page) |
| `{"op":"send","key":"dm:...|ch:0","text":"hello"}` | `{"ok":true}`, or `error` (unknown chat, empty, too long) |
| `{"op":"read","key":"..."}` | `{"ok":true}` (clears the unread count on the Pi) |
| `{"op":"dm","key":"<node key>"}` | `{"key":"dm:..."}` (opens/creates a direct chat with that node) |
| `{"op":"ping"}` | `{"now":...}` |
| `{"op":"bye"}` | `{"ok":true}` and the Pi closes |

Conversation keys: channels are `ch:<index>`, direct chats are `dm:<first 12 hex of the node's public key>`.
A conversation in `convs` has `key,label,kind,unread,fav,muted,autorc,last` (`last` = newest message preview or null).
`send` is only a request to transmit: delivery state arrives later as the message's `st` (empty, then a delivery mark or `FAIL`).
Texts must be at most `max_len` bytes (a longer one is refused). Lines starting with `/` are refused (Pi-only commands).

## Live events (pushed by the Pi, no request needed)
- `{"op":"event","type":"msg","key":"dm:...","label":"@Name","msg":{ts,who,text,dir,st,snr,hops,id}}` for each new message in any chat
  (your own sent messages too; the Pi may push up to 30 per tick).
- `{"op":"event","type":"status","connected":true,"status":"...","node":"..."}`: the radio connected or disconnected, or its status text changed.
- `{"op":"event","type":"convs"}`: the chat list changed (new chat, reordered): ask for `state` again.
The Pi pings every 25 seconds; reply pongs automatically (URLSessionWebSocketTask does). If no frame arrives for ~60 seconds, reconnect.

## Client checklist (for the app)
- Use `URLSessionWebSocketTask` (iOS) with `URLRequest(url: wss://host/ws)`; send/receive `.string` messages; decode with `Codable`.
- Connect order: `hello`, then `state`, then `msgs` for the open chat; keep applying `event` frames.
- Reconnect with backoff (1, 2, 4... up to 30 s) and run the connect order again; after a reconnect re-fetch `msgs` for the open chat
  (events sent while you were away are not replayed).
- Prefer `host` (wss) when on cellular; try `lan` (ws) first on the home Wi-Fi if it answers within ~1 second.
  iOS blocks plain `ws://` unless the app allows local networking (`NSAppTransportSecurity` > `NSAllowsLocalNetworking`,
  and the `NSLocalNetworkUsageDescription` text). `wss://` needs nothing.
- Never log the token. Offer "Forget this Pi" which deletes it.
- The pairing QR is a custom URL: scan it with `AVCaptureMetadataOutput` (QR) and parse with `URLComponents`.
- Unknown `op`/`type` values must be ignored (the protocol only grows by adding things; `proto` changes if something breaks).

## Limits
- One radio per Pi: chats, nodes and messages are the Pi's. Several phones can be paired and connected at the same time.
- Adverts, trace and other radio tools are not in protocol 1.
- Nothing is encrypted by MeshTerm itself: use `wss://` (Funnel) away from home.
