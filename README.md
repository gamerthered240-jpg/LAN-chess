# ♟ LAN Chess

A local-network chess server you run on one machine — anyone on the same Wi-Fi or LAN can join through their browser. No accounts, no internet required (after first install).

---

## Quick Start

### 1. Install dependencies

```bash
pip install -r requirements.txt
```

### 2. Run the server

```bash
python server.py
```

You'll see output like:

```
  ♟  LAN Chess Server
  ────────────────────────────────────────
  Local:   http://localhost:5000
  Network: http://192.168.1.42:5000

  Share the Network URL with players on your LAN!
```

### 3. Play

- Open the **Network URL** in your browser.
- Share that URL (or the game code) with your opponent.
- Both players can be on phones, tablets, or computers on the same network.

---

## Features

### Variants

| Variant | Description |
|---|---|
| **Standard** | Classic FIDE chess |
| **Chess 960** | Fischer Random — pieces shuffled into one of 960 starting positions |
| **Three-Check** | First to give check 3 times wins |
| **King of the Hill** | Move your king to e4/d4/e5/d5 to win |
| **Antichess** | Must capture when possible; win by losing all pieces |

### Game Options

- **Custom Starting Position** — Paste any FEN string to start from a specific position
- **Colour Assignment** — Choose White, Black, or Random for the host
- **Live move validation** — Illegal moves are rejected server-side (python-chess)
- **Legal move hints** — Hover a piece to see dots on valid target squares
- **Promotion modal** — Pick queen/rook/bishop/knight when a pawn promotes
- **Chess 960 castling** — Drag your king toward the rook; the server handles the notation

### Lobby

- See all open, in-progress, and finished games
- Join by clicking a game card or entering an 8-character game code
- Watch ongoing games as a spectator
- URL parameter auto-join: share `http://<ip>:5000?join=GAMECODE`

### In-game

- Chat panel
- Move history (paired, scrollable)
- Resign or offer/accept/decline draws
- Flip board button
- Check indicators and Three-Check counters
- Game-over banner with result

---

## File Structure

```
chess_lan/
├── server.py          ← Run this
├── requirements.txt
├── README.md
└── templates/
    └── index.html     ← Full browser UI (served automatically)
```

---

## Troubleshooting

**"Address already in use"** — another process is on port 5000. Change the port at the bottom of `server.py`:
```python
socketio.run(app, host='0.0.0.0', port=5001, debug=False)
```

**Opponent can't reach the server** — Make sure your firewall allows inbound connections on port 5000. On Windows you may need to add a rule; on macOS you'll get a pop-up the first time.

**Pieces not showing** — The board pieces are loaded from `chessboardjs.com`. You need internet access on the client browser (just for the images). All game logic runs locally.

**Chess 960 castling looks wrong** — Drag your king *toward* the rook's original square. The server will find the legal castling move in that direction.

---

## Extending

- **Add time controls**: Add a `time_left` dict to `ChessGame`, decrement with a background thread, and emit on each move.
- **More variants**: The `make_move` method has clearly labelled variant blocks — add your win condition there.
- **Persistent history**: Swap the `games` dict for SQLite with `flask-sqlalchemy`.
