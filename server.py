import argparse
import json
import random
import re
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

MAX_MSG_SIZE = 1024
MAX_WRONG_GUESSES = 5
TURN_TIMEOUT_SEC = 60.0
SEND_TIMEOUT_SEC = 5.0

ALIAS_PATTERN = re.compile(r"^[A-Za-z0-9_]{1,12}$")
WORD_PATTERN = re.compile(r"^[a-z]{3,12}$")
LETTER_PATTERN = re.compile(r"^[a-z]$")

VALID_MSG_TYPES = {
    "CONNECT",
    "LOBBY_WAIT",
    "GAME_START",
    "MOVE",
    "STATE_UPDATE",
    "ERROR",
    "DISCONNECT",
    "GAME_OVER",
}

WORD_BANK = [
    "planet", "socket", "router", "packet", "python", "binary",
    "bridge", "cipher", "client", "server", "stream", "thread",
    "kernel", "vector", "matrix", "beacon", "signal", "switch",
]


def build_message(msg_type: str, player_id: str, payload: Optional[Dict[str, Any]] = None) -> bytes:
    """Serialize a protocol envelope into UTF-8 newline-delimited JSON bytes."""
    envelope = {
        "msg_type": msg_type,
        "player_id": player_id,
        "payload": payload if payload is not None else {},
        "timestamp": int(time.time()),
    }
    return (json.dumps(envelope, separators=(",", ":")) + "\n").encode("utf-8")


def extract_lines(buffer: bytearray) -> Tuple[List[str], bool]:
    """
    Extract complete newline-delimited lines from a mutable bytearray buffer.
    Clears the buffer and flags overflowed=True if a frame exceeds 1024 bytes.
    """
    lines: List[str] = []
    while True:
        newline_idx = buffer.find(b"\n")
        if newline_idx == -1:
            if len(buffer) > MAX_MSG_SIZE:
                buffer.clear()
                return lines, True
            break

        if newline_idx + 1 > MAX_MSG_SIZE:
            buffer.clear()
            return lines, True

        raw_line = bytes(buffer[:newline_idx])
        del buffer[: newline_idx + 1]

        if not raw_line.strip():
            continue

        lines.append(raw_line.decode("utf-8", errors="replace"))

    return lines, False


def parse_envelope(raw_line: str) -> Tuple[Optional[Dict[str, Any]], Optional[Tuple[str, str]]]:
    """Validate top-level JSON envelope fields per protocol_blueprint.md."""
    try:
        data = json.loads(raw_line)
    except json.JSONDecodeError:
        return None, ("MALFORMED_MESSAGE", "Invalid JSON syntax.")

    if not isinstance(data, dict):
        return None, ("MALFORMED_MESSAGE", "Message root must be a JSON object.")

    required_fields = {"msg_type", "player_id", "payload", "timestamp"}
    if not required_fields.issubset(data.keys()):
        return None, ("MALFORMED_MESSAGE", "Missing required envelope field(s).")

    if (
        not isinstance(data["msg_type"], str)
        or not isinstance(data["player_id"], str)
        or not isinstance(data["payload"], dict)
        or not isinstance(data["timestamp"], int)
        or isinstance(data["timestamp"], bool)
    ):
        return None, ("MALFORMED_MESSAGE", "Invalid envelope field type(s).")

    if data["msg_type"] not in VALID_MSG_TYPES:
        return None, ("UNKNOWN_MSG_TYPE", f"Unknown msg_type: {data['msg_type']}")

    return data, None


@dataclass
class ClientSession:
    sock: socket.socket
    addr: tuple
    alias: Optional[str] = None
    role: Optional[str] = None
    secret_word: str = ""
    guessed_letters: Set[str] = field(default_factory=set)
    wrong_letters: List[str] = field(default_factory=list)
    wrong_remaining: int = MAX_WRONG_GUESSES
    status: str = "ACTIVE"  # "ACTIVE" or "ELIMINATED"
    alive: bool = True

    def masked_word(self) -> str:
        return "".join(ch if ch in self.guessed_letters else "_" for ch in self.secret_word)

    def to_player_state(self) -> dict:
        return {
            "masked_word": self.masked_word(),
            "wrong_letters": list(self.wrong_letters),
            "wrong_remaining": self.wrong_remaining,
            "status": self.status,
            "connected": self.alive,
        }


class GameRoom:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.phase: str = "WAITING_FOR_PLAYERS"
        self.players: List[ClientSession] = []
        self.active_player: Optional[str] = None
        self.last_move: Dict[str, Any] = {
            "player_id": "SYSTEM",
            "guess_type": "STATUS",
            "guess": "",
            "correct": True,
        }

    def _send_raw(self, client: ClientSession, data: bytes) -> bool:
        """Send bytes to a single client while state_lock is held."""
        if not client.alive:
            return False
        prev_timeout = client.sock.gettimeout()
        try:
            client.sock.settimeout(SEND_TIMEOUT_SEC)
            client.sock.sendall(data)
            return True
        except (ConnectionResetError, BrokenPipeError, OSError):
            client.alive = False
            return False
        finally:
            try:
                client.sock.settimeout(prev_timeout)
            except OSError:
                pass

    def _send_error(self, client: ClientSession, code: str, detail: str) -> None:
        msg = build_message("ERROR", "SERVER", {"code": code, "detail": detail})
        self._send_raw(client, msg)

    def _close_socket_quietly(self, sock: Optional[socket.socket]) -> None:
        if sock is None:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    def _players_snapshot_locked(self) -> Dict[str, dict]:
        return {p.alias: p.to_player_state() for p in self.players if p.alias}

    def _build_state_update_msg_locked(
        self,
        last_move: Optional[Dict[str, Any]] = None,
        event: Optional[str] = None,
        notice: Optional[str] = None,
    ) -> bytes:
        payload: Dict[str, Any] = {
            "last_move": last_move if last_move is not None else dict(self.last_move),
            "players": self._players_snapshot_locked(),
            "active_player": self.active_player if self.active_player else "",
            "room_phase": self.phase,
        }
        if event:
            payload["event"] = event
        if notice:
            payload["notice"] = notice
        return build_message("STATE_UPDATE", "SERVER", payload)

    def _reset_room_locked(self) -> None:
        """CLEANUP state: close sockets, wipe room state, return to WAITING_FOR_PLAYERS."""
        for p in self.players:
            p.alive = False
            self._close_socket_quietly(p.sock)
        self.players.clear()
        self.active_player = None
        self.phase = "WAITING_FOR_PLAYERS"
        print("[ROOM] Cleanup complete. State -> WAITING_FOR_PLAYERS")

    def _trigger_game_over_locked(self, result: str, winner: Optional[str], reason: str) -> None:
        """Broadcast GAME_OVER with revealed words and transition through CLEANUP."""
        self.phase = "GAME_OVER"
        words_map = {p.alias: p.secret_word for p in self.players if p.alias}
        payload = {
            "result": result,
            "winner": winner,
            "reason": reason,
            "words": words_map,
        }
        msg = build_message("GAME_OVER", "SERVER", payload)
        for p in self.players:
            if p.alive:
                self._send_raw(p, msg)
        print(f"[ROOM] GAME_OVER ({result}, winner={winner}, reason={reason})")
        self._reset_room_locked()

    def _pick_shared_word(self) -> str:
        return random.choice(WORD_BANK)

    def _next_active_player_locked(self) -> Optional[str]:
        """Switch active_player to opponent, skipping any ELIMINATED player."""
        if len(self.players) < 2:
            return None
        p1, p2 = self.players[0], self.players[1]
        current = p1 if self.active_player == p1.alias else p2
        other = p2 if current is p1 else p1

        if other.status == "ACTIVE":
            return other.alias
        if current.status == "ACTIVE":
            return current.alias
        return None

    def _reconnect_player_locked(
        self, incoming: ClientSession, existing: ClientSession
    ) -> Tuple[bool, Optional[ClientSession]]:
        """Re-attach a disconnected player's socket to their existing in-memory session."""
        old_sock = existing.sock
        existing.sock = incoming.sock
        existing.addr = incoming.addr
        existing.alive = True
        self._close_socket_quietly(old_sock)

        opponent = next((p for p in self.players if p is not existing), None)
        opp_name = opponent.alias if opponent and opponent.alias else ""
        word_len = len(existing.secret_word)

        start_sync = build_message(
            "GAME_START",
            "SERVER",
            {
                "your_role": existing.role or "Player",
                "opponent": opp_name,
                "word_length": word_len,
                "opponent_word_length": word_len,
                "max_wrong_guesses": MAX_WRONG_GUESSES,
                "active_player": self.active_player or "",
                "reconnected": True,
            },
        )
        if not self._send_raw(existing, start_sync):
            self._handle_disconnect_locked(existing, reason="OPPONENT_DROPPED")
            return False, None

        all_online = all(p.alive for p in self.players)
        if all_online:
            self.phase = "PLAYER_TURN"

        reconnect_notice = f"Player '{existing.alias}' reconnected. Game state restored."
        if all_online:
            reconnect_notice += f" Resuming turn: {self.active_player}."

        state_msg = self._build_state_update_msg_locked(
            event="PLAYER_RECONNECTED",
            notice=reconnect_notice,
        )
        if not self._send_raw(existing, state_msg):
            self._handle_disconnect_locked(existing, reason="OPPONENT_DROPPED")
            return False, None

        if opponent and opponent.alive:
            if not self._send_raw(opponent, state_msg):
                self._handle_disconnect_locked(opponent, reason="OPPONENT_DROPPED")
                if not existing.alive:
                    return False, None

        print(
            f"[RECONNECT] '{existing.alias}' ({existing.role}) re-attached from {existing.addr} "
            f"| Phase -> {self.phase} | Active turn: {self.active_player}"
        )
        return True, existing

    def handle_message(self, client: ClientSession, msg: dict) -> Tuple[bool, ClientSession]:
        """
        Process a parsed message inside state_lock.
        Returns (keep_running, effective_session).
        """
        with self.lock:
            if not client.alive:
                return False, client

            msg_type = msg["msg_type"]
            sender_id = msg["player_id"]
            payload = msg["payload"]

            # 1. Pre-registration (CONNECT expected, including reconnect to PAUSED_RECONNECT)
            if client.alias is None:
                if msg_type != "CONNECT":
                    self._send_error(client, "INVALID_STATE", "Must send CONNECT first.")
                    client.alive = False
                    self._close_socket_quietly(client.sock)
                    return False, client

                if not ALIAS_PATTERN.match(sender_id):
                    self._send_error(
                        client,
                        "MALFORMED_MESSAGE",
                        "Alias must be 1-12 chars (letters, digits, underscore).",
                    )
                    client.alive = False
                    self._close_socket_quietly(client.sock)
                    return False, client

                existing = next((p for p in self.players if p.alias == sender_id), None)
                if existing is not None:
                    if not existing.alive and self.phase in ("PAUSED_RECONNECT", "PLAYER_TURN", "GAME_START"):
                        ok, attached = self._reconnect_player_locked(client, existing)
                        if not ok or attached is None:
                            return False, client
                        return True, attached
                    self._send_error(client, "DUPLICATE_ALIAS", f"Alias '{sender_id}' is already in use.")
                    client.alive = False
                    self._close_socket_quietly(client.sock)
                    return False, client

                if self.phase not in ("WAITING_FOR_PLAYERS", "LOBBY_WAIT") or len(self.players) >= 2:
                    self._send_error(client, "ROOM_FULL", "Game room already has two players.")
                    client.alive = False
                    self._close_socket_quietly(client.sock)
                    return False, client

                # Register valid new player
                client.alias = sender_id
                if len(self.players) == 0:
                    client.role = "Player_1"
                    self.players.append(client)
                    self.phase = "LOBBY_WAIT"
                    lobby_msg = build_message(
                        "LOBBY_WAIT",
                        "SERVER",
                        {"message": "Waiting for Player 2 to connect..."},
                    )
                    self._send_raw(client, lobby_msg)
                    print(f"[LOBBY] Player_1 '{client.alias}' joined from {client.addr}")
                    return True, client
                else:
                    client.role = "Player_2"
                    self.players.append(client)
                    self.phase = "GAME_START"

                    p1, p2 = self.players[0], self.players[1]
                    shared_word = self._pick_shared_word()
                    p1.secret_word = shared_word
                    p2.secret_word = shared_word
                    self.active_player = p1.alias
                    self.last_move = {
                        "player_id": "SYSTEM",
                        "guess_type": "START",
                        "guess": "",
                        "correct": True,
                    }

                    start_p1 = build_message(
                        "GAME_START",
                        "SERVER",
                        {
                            "your_role": "Player_1",
                            "opponent": p2.alias,
                            "word_length": len(p1.secret_word),
                            "opponent_word_length": len(p2.secret_word),
                            "max_wrong_guesses": MAX_WRONG_GUESSES,
                            "active_player": p1.alias,
                        },
                    )
                    start_p2 = build_message(
                        "GAME_START",
                        "SERVER",
                        {
                            "your_role": "Player_2",
                            "opponent": p1.alias,
                            "word_length": len(p2.secret_word),
                            "opponent_word_length": len(p1.secret_word),
                            "max_wrong_guesses": MAX_WRONG_GUESSES,
                            "active_player": p1.alias,
                        },
                    )

                    ok1 = self._send_raw(p1, start_p1)
                    ok2 = self._send_raw(p2, start_p2)
                    if not ok1 and ok2:
                        self._handle_disconnect_locked(p1, reason="OPPONENT_DROPPED")
                        return False, client
                    if not ok2 and ok1:
                        self._handle_disconnect_locked(p2, reason="OPPONENT_DROPPED")
                        return False, client
                    if not ok1 and not ok2:
                        self._reset_room_locked()
                        return False, client

                    self.phase = "PLAYER_TURN"
                    print(f"[GAME] Started: {p1.alias} vs {p2.alias} | Shared word: '{shared_word}'")
                    return True, client

            # 2. Registered player envelope identity check
            if sender_id != client.alias:
                self._send_error(client, "MALFORMED_MESSAGE", "player_id does not match registered alias.")
                return True, client

            # 3. Explicit DISCONNECT -> pause and allow reconnect
            if msg_type == "DISCONNECT":
                self._handle_disconnect_locked(client, reason="OPPONENT_QUIT")
                return False, client

            # 4. State check for MOVE
            if msg_type != "MOVE" or self.phase != "PLAYER_TURN":
                self._send_error(client, "INVALID_STATE", f"Cannot process {msg_type} in state {self.phase}.")
                return True, client

            # 5. Turn check
            if self.active_player != client.alias:
                self._send_error(client, "OUT_OF_TURN", f"It is {self.active_player}'s turn.")
                return True, client

            # 6. Guess validation
            guess_type = payload.get("guess_type")
            guess = payload.get("guess")
            if not isinstance(guess_type, str) or not isinstance(guess, str):
                self._send_error(client, "INVALID_GUESS", "guess_type and guess must be strings.")
                return True, client

            if guess_type == "LETTER":
                if not LETTER_PATTERN.match(guess):
                    self._send_error(client, "INVALID_GUESS", "LETTER guess must be a single lowercase a-z character.")
                    return True, client
                if guess in client.guessed_letters:
                    self._send_error(client, "ALREADY_GUESSED", f"Letter '{guess}' was already guessed.")
                    return True, client
            elif guess_type == "WORD":
                if not WORD_PATTERN.match(guess) or len(guess) != len(client.secret_word):
                    self._send_error(
                        client,
                        "INVALID_GUESS",
                        f"WORD guess must be {len(client.secret_word)} lowercase a-z characters.",
                    )
                    return True, client
            else:
                self._send_error(client, "INVALID_GUESS", "guess_type must be 'LETTER' or 'WORD'.")
                return True, client

            # 7. EVALUATE_MOVE (Shared board state across both players)
            self.phase = "EVALUATE_MOVE"
            won_by_word = False

            if guess_type == "LETTER":
                for p in self.players:
                    p.guessed_letters.add(guess)
                if guess in client.secret_word:
                    correct = True
                    if "_" not in client.masked_word():
                        won_by_word = True
                else:
                    correct = False
                    for p in self.players:
                        p.wrong_letters.append(guess)
                        p.wrong_remaining -= 1
                        if p.wrong_remaining <= 0:
                            p.wrong_remaining = 0
                            p.status = "ELIMINATED"
            else:  # WORD
                if guess == client.secret_word:
                    correct = True
                    won_by_word = True
                    for p in self.players:
                        p.guessed_letters.update(p.secret_word)
                else:
                    correct = False  # Wrong word guess has no penalty

            next_active = self._next_active_player_locked()
            self.active_player = next_active
            self.last_move = {
                "player_id": client.alias,
                "guess_type": guess_type,
                "guess": guess,
                "correct": correct,
            }

            update_msg = self._build_state_update_msg_locked(last_move=self.last_move)
            for p in list(self.players):
                if p.alive and not self._send_raw(p, update_msg):
                    self._handle_disconnect_locked(p, reason="OPPONENT_DROPPED")
                    if not client.alive:
                        return False, client

            if won_by_word:
                self._trigger_game_over_locked("WIN", client.alias, "WORD_GUESSED")
                return False, client

            if all(p.status == "ELIMINATED" for p in self.players):
                self._trigger_game_over_locked("NO_WINNER", None, "BOTH_ELIMINATED")
                return False, client

            if self.phase != "PAUSED_RECONNECT":
                self.phase = "PLAYER_TURN"
            return True, client

    def send_malformed_error(self, client: ClientSession, code: str, detail: str) -> None:
        with self.lock:
            if client.alive:
                self._send_error(client, code, detail)

    def handle_disconnect(self, client: ClientSession, reason: str = "OPPONENT_DROPPED") -> None:
        with self.lock:
            self._handle_disconnect_locked(client, reason)

    def _handle_disconnect_locked(self, client: ClientSession, reason: str) -> None:
        sock = client.sock
        was_alive = client.alive
        client.alive = False
        self._close_socket_quietly(sock)

        if client not in self.players:
            return

        if not was_alive and self.phase == "PAUSED_RECONNECT":
            return

        if self.phase == "LOBBY_WAIT":
            print(f"[LOBBY] Player_1 '{client.alias}' left lobby.")
            self.players.clear()
            self.active_player = None
            self.phase = "WAITING_FOR_PLAYERS"
            return

        if self.phase in ("GAME_START", "PLAYER_TURN", "EVALUATE_MOVE", "PAUSED_RECONNECT"):
            self.phase = "PAUSED_RECONNECT"
            print(
                f"[DISCONNECT] Player '{client.alias}' ({client.role}) disconnected ({reason}). "
                f"State -> PAUSED_RECONNECT | Preserved word='{client.secret_word}', "
                f"turn='{self.active_player}'"
            )
            survivor = next((p for p in self.players if p is not client and p.alive), None)
            if survivor is not None:
                notice = (
                    f"Player '{client.alias}' disconnected ({reason}). "
                    f"Game paused in memory—waiting for '{client.alias}' to reconnect."
                )
                pause_msg = self._build_state_update_msg_locked(
                    event="PLAYER_DISCONNECTED",
                    notice=notice,
                )
                if not self._send_raw(survivor, pause_msg):
                    self._handle_disconnect_locked(survivor, reason="OPPONENT_DROPPED")
            return

    def is_active_player(self, client: ClientSession) -> bool:
        with self.lock:
            return (
                client.alive
                and self.phase == "PLAYER_TURN"
                and client.alias is not None
                and self.active_player == client.alias
            )


def client_handler(room: GameRoom, client: ClientSession) -> None:
    buffer = bytearray()
    current = client
    try:
        while current.alive:
            is_turn_wait = current.alias is None or room.is_active_player(current)
            timeout_sec = TURN_TIMEOUT_SEC if is_turn_wait else 1.0
            sock = current.sock
            try:
                sock.settimeout(timeout_sec)
                chunk = sock.recv(1024)
            except socket.timeout:
                if timeout_sec == TURN_TIMEOUT_SEC:
                    print(f"[TIMEOUT] Client {current.alias or current.addr} timed out (60s).")
                    room.handle_disconnect(current, reason="TURN_TIMEOUT")
                    break
                continue
            except ConnectionResetError as exc:
                print(f"[SOCKET] ConnectionResetError from {current.alias or current.addr}: {exc}")
                room.handle_disconnect(current, reason="OPPONENT_DROPPED")
                break
            except (BrokenPipeError, ConnectionAbortedError, OSError):
                room.handle_disconnect(current, reason="OPPONENT_DROPPED")
                break

            if not chunk:
                room.handle_disconnect(current, reason="OPPONENT_DROPPED")
                break

            buffer.extend(chunk)
            lines, overflowed = extract_lines(buffer)
            if overflowed:
                room.send_malformed_error(current, "MALFORMED_MESSAGE", "Message exceeded 1024 bytes.")
                continue

            for line in lines:
                parsed, err = parse_envelope(line)
                if err is not None:
                    code, detail = err
                    room.send_malformed_error(current, code, detail)
                    continue

                assert parsed is not None
                keep, updated = room.handle_message(current, parsed)
                current = updated
                if not keep:
                    return
    finally:
        room.handle_disconnect(current, reason="OPPONENT_DROPPED")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Two-Player Hangman Duel Server")
    parser.add_argument("-p", "--port", type=int, required=True, help="Listening TCP port (binds to 0.0.0.0)")
    args = parser.parse_args()
    if not (1 <= args.port <= 65535):
        parser.error("Port must be between 1 and 65535.")
    return args


def main() -> None:
    args = parse_args()
    room = GameRoom()

    server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

    try:
        server_sock.bind(("0.0.0.0", args.port))
        server_sock.listen(5)
        server_sock.settimeout(1.0)
    except OSError as exc:
        print(f"[ERROR] Failed to bind/listen on 0.0.0.0:{args.port}: {exc}", file=sys.stderr)
        sys.exit(1)

    print(f"[SERVER] Listening on 0.0.0.0:{args.port} (State: WAITING_FOR_PLAYERS)")

    try:
        while True:
            try:
                conn, addr = server_sock.accept()
            except socket.timeout:
                continue
            session = ClientSession(sock=conn, addr=addr)
            t = threading.Thread(target=client_handler, args=(room, session), daemon=True)
            t.start()
    except KeyboardInterrupt:
        print("\n[SERVER] Shutting down.")
    finally:
        server_sock.close()


if __name__ == "__main__":
    main()
