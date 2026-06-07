"""
LAN Chess Server
================
Run this script, then open http://<your-ip>:5000 in any browser on the LAN.
"""

import os
import uuid
import random
import socket as pysocket
import time
from datetime import datetime

import chess
from flask import Flask, render_template, request
from flask_socketio import SocketIO, emit, join_room, leave_room

app = Flask(__name__)
app.config["SECRET_KEY"] = "lan-chess-secret-key"
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")

# ──────────────────────────────────────────────
# Constants
# ──────────────────────────────────────────────

CENTER_SQUARES = {chess.E4, chess.D4, chess.E5, chess.D5}

VARIANT_NAMES = {
    "standard":        "Standard Chess",
    "chess960":        "Chess 960 (Fischer Random)",
    "three_check":     "Three-Check",
    "king_of_the_hill":"King of the Hill",
    "antichess":       "Antichess (Losing Chess)",
}

VARIANT_DESCRIPTIONS = {
    "standard":        "Classic chess with standard rules.",
    "chess960":        "Pieces start in a random shuffled position. Same rules otherwise.",
    "three_check":     "First player to give check THREE times wins.",
    "king_of_the_hill":"Move your king to the center (e4/d4/e5/d5) to win.",
    "antichess":       "You MUST capture if possible. Win by losing all your pieces.",
}

# ──────────────────────────────────────────────
# Game Logic
# ──────────────────────────────────────────────

class ChessGame:
    def __init__(self, game_id, name, variant, color_mode, time_control=None, custom_fen=None):
        self.game_id     = game_id
        self.name        = name
        self.variant     = variant
        self.color_mode  = color_mode   # "white_first" | "black_first" | "random"
        self.time_control = self._normalise_time_control(time_control)
        self.players     = {}           # sid -> {"name": str, "color": chess.WHITE/BLACK}
        self.spectators  = []
        self.status      = "waiting"    # waiting | playing | finished
        self.result      = None
        self.move_history = []          # list of UCI strings
        self.san_history  = []          # list of SAN strings (for display)
        self.chat        = []
        self.created_at  = datetime.now().strftime("%H:%M")
        self._color_pool = None         # used for random color assignment
        self.pending_draw_offer_sid = None
        now = time.time()
        self.clock_state = {
            chess.WHITE: self.time_control["initial_seconds"],
            chess.BLACK: self.time_control["initial_seconds"],
        }
        self.turn_started_at = now if not self.time_control["unlimited"] else None

        # Build board
        self.board = self._make_board(variant, custom_fen)
        self.chess960_pos = None

        if variant == "chess960":
            pos = random.randint(0, 959)
            self.chess960_pos = pos
            fen = chess.Board.from_chess960_pos(pos).board_fen()
            self.board = chess.Board(fen + " w KQkq - 0 1", chess960=True)

        # Variant state
        self.checks_given = {chess.WHITE: 0, chess.BLACK: 0}

    @staticmethod
    def _make_board(variant, custom_fen):
        if custom_fen:
            return chess.Board(custom_fen)
        return chess.Board()

    @staticmethod
    def _normalise_time_control(time_control):
        tc = time_control or {}
        unlimited = bool(tc.get("unlimited", True))
        if unlimited:
            return {
                "unlimited": True,
                "initial_seconds": None,
                "increment_seconds": 0,
                "display": "Unlimited",
            }

        unit = tc.get("unit", "minutes")
        value = int(tc.get("value", 10) or 10)
        increment = int(tc.get("increment_seconds", 0) or 0)
        multipliers = {
            "hours": 3600,
            "minutes": 60,
            "seconds": 1,
        }
        unit = unit if unit in multipliers else "minutes"
        value = max(1, value)
        increment = max(0, min(60, increment))
        initial_seconds = value * multipliers[unit]
        unit_label = unit[:-1] if value == 1 else unit
        increment_label = f" + {increment}s" if increment else ""
        return {
            "unlimited": False,
            "unit": unit,
            "value": value,
            "initial_seconds": initial_seconds,
            "increment_seconds": increment,
            "display": f"{value} {unit_label}{increment_label}",
        }

    # ── Colour assignment ──────────────────────

    def _get_color_pool(self):
        if self._color_pool is None:
            pool = [chess.WHITE, chess.BLACK]
            if self.color_mode == "random":
                random.shuffle(pool)
            elif self.color_mode == "black_first":
                pool = [chess.BLACK, chess.WHITE]
            # white_first is the default order
            self._color_pool = pool
        return self._color_pool

    def add_player(self, sid, name):
        player_num = len(self.players)
        color = self._get_color_pool()[player_num]
        self.players[sid] = {"name": name, "color": color}
        if len(self.players) == 2:
            self.status = "playing"
            if not self.time_control["unlimited"]:
                self.turn_started_at = time.time()
        return color

    # ── Move parsing ───────────────────────────

    def _parse_move(self, uci_str):
        """Parse UCI move, with Chess960 castling fallback."""
        try:
            move = chess.Move.from_uci(uci_str)
            if move in self.board.legal_moves:
                return move

            # Chess960: client may send king-to-target-file style (e1g1 / e1c1)
            # instead of king-to-rook (e1h1 / e1a1). Detect intent from direction.
            if len(uci_str) >= 4:
                from_sq = chess.parse_square(uci_str[:2])
                to_sq   = chess.parse_square(uci_str[2:4])
                piece   = self.board.piece_at(from_sq)
                if piece and piece.piece_type == chess.KING:
                    going_right = (to_sq % 8) > (from_sq % 8)
                    for m in self.board.legal_moves:
                        if self.board.is_castling(m) and m.from_square == from_sq:
                            rook_file = m.to_square % 8
                            king_file = from_sq % 8
                            if going_right and rook_file > king_file:
                                return m
                            if not going_right and rook_file < king_file:
                                return m
        except Exception:
            pass
        return None

    # ── Make move ─────────────────────────────

    def _clock_snapshot(self):
        if self.time_control["unlimited"]:
            return {
                "enabled": False,
                "white_ms": None,
                "black_ms": None,
                "running_color": None,
            }

        white_seconds = self.clock_state[chess.WHITE]
        black_seconds = self.clock_state[chess.BLACK]
        running_color = None

        if self.status == "playing" and self.turn_started_at is not None:
            running_color = self.board.turn
            elapsed = max(0.0, time.time() - self.turn_started_at)
            if running_color == chess.WHITE:
                white_seconds = max(0.0, white_seconds - elapsed)
            else:
                black_seconds = max(0.0, black_seconds - elapsed)

        return {
            "enabled": True,
            "white_ms": int(round(white_seconds * 1000)),
            "black_ms": int(round(black_seconds * 1000)),
            "running_color": "white" if running_color == chess.WHITE else "black" if running_color == chess.BLACK else None,
        }

    def _apply_elapsed_to_current_turn(self):
        if self.time_control["unlimited"] or self.turn_started_at is None or self.status != "playing":
            return False

        current_color = self.board.turn
        elapsed = max(0.0, time.time() - self.turn_started_at)
        self.clock_state[current_color] = max(0.0, self.clock_state[current_color] - elapsed)
        self.turn_started_at = time.time()

        if self.clock_state[current_color] <= 0:
            self.clock_state[current_color] = 0.0
            loser = current_color
            self.status = "finished"
            self.result = "0-1" if loser == chess.WHITE else "1-0"
            return True
        return False

    def _finish_on_time(self):
        loser = self.board.turn
        loser_name = next((info["name"] for info in self.players.values() if info["color"] == loser), "Player")
        winner = chess.BLACK if loser == chess.WHITE else chess.WHITE
        self.status = "finished"
        self.result = "0-1" if loser == chess.WHITE else "1-0"
        self.turn_started_at = None
        return loser_name, winner

    def make_move(self, sid, uci_str):
        """
        Returns: (success: bool, error: str|None, game_over: bool, result: str|None)
        """
        if sid not in self.players:
            return False, "You are not a player in this game.", False, None
        if self.status != "playing":
            return False, "The game is not in progress.", False, None
        if self.players[sid]["color"] != self.board.turn:
            return False, "It's not your turn.", False, None
        if self._apply_elapsed_to_current_turn():
            return True, None, True, self.result

        # Antichess: must capture if possible
        if self.variant == "antichess":
            captures = [m for m in self.board.legal_moves if self.board.is_capture(m)]
            if captures:
                try:
                    proposed = chess.Move.from_uci(uci_str)
                    if not self.board.is_capture(proposed):
                        return False, "You must capture when a capture is available.", False, None
                except Exception:
                    pass

        move = self._parse_move(uci_str)
        if move is None:
            return False, "Illegal or invalid move.", False, None

        # Record SAN before pushing
        try:
            san = self.board.san(move)
        except Exception:
            san = uci_str

        mover = self.board.turn
        self.board.push(move)
        self.move_history.append(move.uci())
        self.san_history.append(san)

        if not self.time_control["unlimited"]:
            self.clock_state[mover] += self.time_control["increment_seconds"]
            self.turn_started_at = time.time()

        # ── Check win conditions ───────────────
        game_over = False
        result    = None

        if self.variant == "three_check":
            if self.board.is_check():
                mover = not self.board.turn   # turn flipped after push
                self.checks_given[mover] += 1
                if self.checks_given[mover] >= 3:
                    game_over = True
                    result = "1-0" if mover == chess.WHITE else "0-1"

        elif self.variant == "king_of_the_hill":
            wk = self.board.king(chess.WHITE)
            bk = self.board.king(chess.BLACK)
            if wk is not None and wk in CENTER_SQUARES:
                game_over, result = True, "1-0"
            elif bk is not None and bk in CENTER_SQUARES:
                game_over, result = True, "0-1"

        elif self.variant == "antichess":
            # Win = no pieces left (or no legal moves → stalemate = win for mover)
            white_pieces = len(self.board.pieces(chess.PAWN,   chess.WHITE)) + \
                           len(self.board.pieces(chess.KNIGHT, chess.WHITE)) + \
                           len(self.board.pieces(chess.BISHOP, chess.WHITE)) + \
                           len(self.board.pieces(chess.ROOK,   chess.WHITE)) + \
                           len(self.board.pieces(chess.QUEEN,  chess.WHITE)) + \
                           len(self.board.pieces(chess.KING,   chess.WHITE))
            black_pieces = len(self.board.pieces(chess.PAWN,   chess.BLACK)) + \
                           len(self.board.pieces(chess.KNIGHT, chess.BLACK)) + \
                           len(self.board.pieces(chess.BISHOP, chess.BLACK)) + \
                           len(self.board.pieces(chess.ROOK,   chess.BLACK)) + \
                           len(self.board.pieces(chess.QUEEN,  chess.BLACK)) + \
                           len(self.board.pieces(chess.KING,   chess.BLACK))
            if white_pieces == 0:
                game_over, result = True, "1-0"
            elif black_pieces == 0:
                game_over, result = True, "0-1"

        # Standard checkmate / draw checks (for all variants)
        if not game_over:
            if self.board.is_checkmate():
                game_over = True
                result = "1-0" if self.board.turn == chess.BLACK else "0-1"
            elif (self.board.is_stalemate() or
                  self.board.is_insufficient_material() or
                  self.board.is_seventyfive_moves() or
                  self.board.is_fivefold_repetition()):
                game_over = True
                # Antichess: stalemate = win for the side that is stalemated
                if self.variant == "antichess" and self.board.is_stalemate():
                    result = "1-0" if self.board.turn == chess.WHITE else "0-1"
                else:
                    result = "1/2-1/2"

        if game_over:
            self.status = "finished"
            self.result = result
            self.turn_started_at = None

        return True, None, game_over, result

    # ── Serialise ─────────────────────────────

    def to_dict(self):
        players_list = []
        for sid, info in self.players.items():
            players_list.append({
                "sid":   sid,
                "name":  info["name"],
                "color": "white" if info["color"] == chess.WHITE else "black",
            })

        legal_moves = [m.uci() for m in self.board.legal_moves]

        # Pair up SAN moves for display: 1. e4 e5, 2. Nf3 ...
        pairs = []
        for i in range(0, len(self.san_history), 2):
            w = self.san_history[i]
            b = self.san_history[i + 1] if i + 1 < len(self.san_history) else "…"
            pairs.append({"num": i // 2 + 1, "white": w, "black": b})

        return {
            "game_id":     self.game_id,
            "name":        self.name,
            "variant":     self.variant,
            "variant_name": VARIANT_NAMES.get(self.variant, self.variant),
            "color_mode":  self.color_mode,
            "time_control": self.time_control,
            "status":      self.status,
            "result":      self.result,
            "players":     players_list,
            "spectators":  len(self.spectators),
            "fen":         self.board.fen(),
            "turn":        "white" if self.board.turn == chess.WHITE else "black",
            "legal_moves": legal_moves,
            "move_history": self.move_history,
            "move_pairs":  pairs,
            "san_history": self.san_history,
            "checks_given": {
                "white": self.checks_given[chess.WHITE],
                "black": self.checks_given[chess.BLACK],
            },
            "in_check":    self.board.is_check(),
            "chess960_pos": self.chess960_pos,
            "created_at":  self.created_at,
            "pending_draw_offer_sid": self.pending_draw_offer_sid,
            "clock": self._clock_snapshot(),
        }


# ──────────────────────────────────────────────
# State
# ──────────────────────────────────────────────

games: dict[str, ChessGame] = {}
player_game: dict[str, str] = {}   # sid -> game_id


# ──────────────────────────────────────────────
# Routes
# ──────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")


# ──────────────────────────────────────────────
# Socket.IO events
# ──────────────────────────────────────────────

def broadcast_lobby():
    socketio.emit("lobby_update", {"games": [g.to_dict() for g in games.values()]})


@socketio.on("connect")
def on_connect():
    emit("lobby_update", {"games": [g.to_dict() for g in games.values()]})


@socketio.on("disconnect")
def on_disconnect():
    sid = request.sid
    if sid not in player_game:
        return

    game_id = player_game.pop(sid)
    game = games.get(game_id)
    if not game:
        return

    if sid in game.players:
        pname = game.players[sid]["name"]
        if game.pending_draw_offer_sid == sid:
            game.pending_draw_offer_sid = None
        del game.players[sid]
        if game.status == "playing":
            game.status = "finished"
            game.result = "abandoned"
            socketio.emit("game_update", game.to_dict(), room=game_id)
            socketio.emit("chat_message",
                          {"system": True, "msg": f"{pname} disconnected – game abandoned."},
                          room=game_id)
    elif sid in game.spectators:
        game.spectators.remove(sid)

    broadcast_lobby()


@socketio.on("create_game")
def on_create_game(data):
    sid         = request.sid
    name        = (data.get("name") or "Chess Game")[:40]
    player_name = (data.get("player_name") or "Player 1")[:20]
    variant     = data.get("variant", "standard")
    color_mode  = data.get("color_mode", "random")
    time_control = data.get("time_control") or {"unlimited": True}
    custom_fen  = (data.get("custom_fen") or "").strip() or None

    if variant not in VARIANT_NAMES:
        emit("error", {"msg": "Unknown variant."})
        return

    if custom_fen:
        try:
            chess.Board(custom_fen)
        except Exception:
            emit("error", {"msg": "Invalid FEN string. Check the position and try again."})
            return

    game_id = str(uuid.uuid4())[:8].upper()
    game    = ChessGame(game_id, name, variant, color_mode, time_control, custom_fen)
    color   = game.add_player(sid, player_name)

    games[game_id]     = game
    player_game[sid]   = game_id

    join_room(game_id)
    emit("game_joined", {
        "game":       game.to_dict(),
        "your_color": "white" if color == chess.WHITE else "black",
        "game_id":    game_id,
    })
    broadcast_lobby()


@socketio.on("join_game")
def on_join_game(data):
    sid         = request.sid
    game_id     = data.get("game_id", "").upper()
    player_name = (data.get("player_name") or "Player 2")[:20]
    as_spectator = data.get("spectator", False)

    game = games.get(game_id)
    if not game:
        emit("error", {"msg": "Game not found."})
        return

    join_room(game_id)
    player_game[sid] = game_id

    if as_spectator or len(game.players) >= 2:
        game.spectators.append(sid)
        emit("game_joined", {
            "game":       game.to_dict(),
            "your_color": "spectator",
            "game_id":    game_id,
        })
        return

    color = game.add_player(sid, player_name)
    emit("game_joined", {
        "game":       game.to_dict(),
        "your_color": "white" if color == chess.WHITE else "black",
        "game_id":    game_id,
    })

    if game.status == "playing":
        p = game.to_dict()["players"]
        white_name = next((x["name"] for x in p if x["color"] == "white"), "White")
        black_name = next((x["name"] for x in p if x["color"] == "black"), "Black")
        socketio.emit("game_update", game.to_dict(), room=game_id)
        socketio.emit("chat_message", {
            "system": True,
            "msg": f"Game started! ♔ {white_name} vs ♚ {black_name}",
        }, room=game_id)

    broadcast_lobby()


@socketio.on("make_move")
def on_make_move(data):
    sid = request.sid
    if sid not in player_game:
        emit("error", {"msg": "You're not in a game."})
        return

    game = games.get(player_game[sid])
    if not game:
        return

    uci_str = data.get("move", "")
    success, error, game_over, result = game.make_move(sid, uci_str)

    if not success:
        emit("error", {"msg": error})
        return

    socketio.emit("game_update", game.to_dict(), room=game.game_id)

    if game_over:
        timeout_result_text = None
        if not game.time_control["unlimited"] and result in ("1-0", "0-1"):
            loser_color = "white" if result == "0-1" else "black"
            clock = game.to_dict().get("clock", {})
            remaining = clock.get(f"{loser_color}_ms")
            if remaining == 0:
                timeout_result_text = f"{loser_color.title()} flagged on time!"

        result_text = timeout_result_text or {
            "1-0":       "White wins!",
            "0-1":       "Black wins!",
            "1/2-1/2":   "Draw!",
            "abandoned": "Game abandoned.",
        }.get(result, result)
        socketio.emit("game_over", {"result": result, "text": result_text}, room=game.game_id)
        socketio.emit("chat_message",
                      {"system": True, "msg": f"Game over — {result_text}"},
                      room=game.game_id)


@socketio.on("resign")
def on_resign(_data):
    sid = request.sid
    if sid not in player_game:
        return
    game = games.get(player_game[sid])
    if not game or sid not in game.players:
        return

    color  = game.players[sid]["color"]
    result = "0-1" if color == chess.WHITE else "1-0"
    name   = game.players[sid]["name"]
    game.status = "finished"
    game.result = result
    game.turn_started_at = None

    socketio.emit("game_update", game.to_dict(), room=game.game_id)
    socketio.emit("game_over", {"result": result, "text": f"{name} resigned!"}, room=game.game_id)
    socketio.emit("chat_message",
                  {"system": True, "msg": f"{name} resigned."},
                  room=game.game_id)


@socketio.on("offer_draw")
def on_offer_draw(_data):
    sid = request.sid
    if sid not in player_game:
        return
    game = games.get(player_game[sid])
    if not game or sid not in game.players:
        return
    if game.status != "playing":
        return
    opponent_sids = [player_sid for player_sid in game.players if player_sid != sid]
    if not opponent_sids:
        return
    name = game.players[sid]["name"]
    game.pending_draw_offer_sid = sid
    socketio.emit("draw_offered", {"from_name": name, "from_sid": sid}, room=opponent_sids[0])
    emit("chat_message", {"system": True, "msg": f"{name} offered a draw."}, room=game.game_id)


@socketio.on("accept_draw")
def on_accept_draw(_data):
    sid = request.sid
    if sid not in player_game:
        return
    game = games.get(player_game[sid])
    if not game or sid not in game.players:
        return
    if game.status != "playing" or not game.pending_draw_offer_sid or game.pending_draw_offer_sid == sid:
        return
    if game.pending_draw_offer_sid not in game.players:
        game.pending_draw_offer_sid = None
        return
    game.status = "finished"
    game.result = "1/2-1/2"
    game.pending_draw_offer_sid = None
    game.turn_started_at = None
    socketio.emit("game_update",  game.to_dict(), room=game.game_id)
    socketio.emit("game_over",    {"result": "1/2-1/2", "text": "Draw agreed!"}, room=game.game_id)
    socketio.emit("chat_message", {"system": True, "msg": "Draw agreed."}, room=game.game_id)


@socketio.on("decline_draw")
def on_decline_draw(_data):
    sid = request.sid
    if sid not in player_game:
        return
    game = games.get(player_game[sid])
    if not game or game.status != "playing":
        return
    if not game.pending_draw_offer_sid or game.pending_draw_offer_sid == sid:
        return
    offerer_sid = game.pending_draw_offer_sid
    game.pending_draw_offer_sid = None
    socketio.emit("draw_declined", {}, room=game.game_id)
    if offerer_sid in game.players:
        emit("chat_message",
             {"system": True, "msg": f"{game.players[sid]['name']} declined the draw offer."},
             room=game.game_id)
    socketio.emit("chat_message",
                  {"system": True, "msg": "Draw offer declined."},
                  room=game.game_id)


@socketio.on("chat")
def on_chat(data):
    sid = request.sid
    if sid not in player_game:
        return
    game = games.get(player_game[sid])
    if not game:
        return
    name = game.players.get(sid, {}).get("name", "Spectator")
    msg  = (data.get("msg") or "").strip()[:200]
    if msg:
        socketio.emit("chat_message", {"system": False, "name": name, "msg": msg},
                      room=game.game_id)


@socketio.on("leave_game")
def on_leave_game(_data):
    sid = request.sid
    if sid not in player_game:
        return
    game_id = player_game.pop(sid)
    game = games.get(game_id)
    if game:
        leave_room(game_id)
        if game.pending_draw_offer_sid == sid:
            game.pending_draw_offer_sid = None
        elif game.pending_draw_offer_sid and game.pending_draw_offer_sid not in game.players:
            game.pending_draw_offer_sid = None
        if sid in game.players:
            del game.players[sid]
        elif sid in game.spectators:
            game.spectators.remove(sid)
    emit("left_game", {})
    broadcast_lobby()


@socketio.on("delete_game")
def on_delete_game(data):
    """Host can delete a finished/waiting game from the lobby."""
    sid     = request.sid
    game_id = data.get("game_id", "").upper()
    game    = games.get(game_id)
    if not game:
        return
    if sid in game.players and game.status in ("finished", "waiting"):
        del games[game_id]
        broadcast_lobby()


# ──────────────────────────────────────────────
# Entry point
# ──────────────────────────────────────────────

if __name__ == "__main__":
    try:
        hostname  = pysocket.gethostname()
        local_ip  = pysocket.gethostbyname(hostname)
    except Exception:
        local_ip = "unknown"

    print()
    print("  ♟  LAN Chess Server")
    print("  " + "─" * 36)
    print(f"  Local:   http://localhost:5000")
    print(f"  Network: http://{local_ip}:5000")
    print()
    print("  Share the Network URL with players on your LAN!")
    print("  Press Ctrl+C to stop.")
    print()

    socketio.run(app, host="0.0.0.0", port=5000, debug=False, allow_unsafe_werkzeug=True)
