
import os
import json
import hmac
import hashlib
import sqlite3
import time
from urllib.parse import parse_qsl
from flask import Flask, request, jsonify, send_from_directory

app = Flask(__name__)

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
DATABASE_PATH = os.environ.get("DATABASE_PATH", "master_coin.db")

STARTING_COINS = 0
MAX_ENERGY = 1000
ENERGY_REGEN_SECONDS = 3
REFERRAL_REWARD = 10000
COINS_PER_TAP = 1


def connect_db():
    db = sqlite3.connect(DATABASE_PATH, timeout=20)
    db.row_factory = sqlite3.Row
    return db


def init_db():
    with connect_db() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS players (
                user_id INTEGER PRIMARY KEY,
                username TEXT DEFAULT '',
                coins INTEGER NOT NULL DEFAULT 0,
                energy INTEGER NOT NULL DEFAULT 1000,
                energy_updated_at INTEGER NOT NULL,
                referred_by INTEGER,
                referral_paid INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL
            )
        """)
        db.commit()


def verify_telegram_data(init_data):
    if not BOT_TOKEN or not init_data:
        return None

    try:
        values = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = values.pop("hash", None)

        if not received_hash:
            return None

        data_check_string = "\n".join(
            f"{key}={value}" for key, value in sorted(values.items())
        )

        secret_key = hmac.new(
            key=b"WebAppData",
            msg=BOT_TOKEN.encode(),
            digestmod=hashlib.sha256
        ).digest()

        calculated_hash = hmac.new(
            secret_key,
            data_check_string.encode(),
            hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(calculated_hash, received_hash):
            return None

        auth_date = int(values.get("auth_date", "0"))
        if time.time() - auth_date > 86400:
            return None

        user = json.loads(values.get("user", "{}"))
        if not user.get("id"):
            return None

        return {
            "id": int(user["id"]),
            "username": user.get("username", ""),
            "start_param": values.get("start_param", "")
        }

    except (ValueError, TypeError, json.JSONDecodeError):
        return None


def get_player():
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    return verify_telegram_data(init_data)


@app.route("/")
def home():
    return send_from_directory("static", "index.html")


@app.route("/health")
def health():
    return jsonify({"status": "ok"})


@app.route("/api/me", methods=["GET"])
def player_info():
    player = get_player()
    if not player:
        return jsonify({"error": "Telegram verification failed"}), 401

    now = int(time.time())

    with connect_db() as db:
        db.execute("BEGIN IMMEDIATE")

        existing = db.execute(
            "SELECT * FROM players WHERE user_id = ?",
            (player["id"],)
        ).fetchone()

        if not existing:
            inviter_id = None
            start_param = player["start_param"]

            if start_param.startswith("ref_"):
                try:
                    candidate = int(start_param[4:])
                    if candidate != player["id"]:
                        inviter = db.execute(
                            "SELECT user_id FROM players WHERE user_id = ?",
                            (candidate,)
                        ).fetchone()
                        if inviter:
                            inviter_id = candidate
                except ValueError:
                    pass

            db.execute("""
                INSERT INTO players
                (user_id, username, coins, energy, energy_updated_at,
                 referred_by, referral_paid, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 0, ?)
            """, (
                player["id"], player["username"], STARTING_COINS,
                MAX_ENERGY, now, inviter_id, now
            ))

            if inviter_id:
                db.execute("""
                    UPDATE players
                    SET coins = coins + ?
                    WHERE user_id = ?
                """, (REFERRAL_REWARD, inviter_id))

                db.execute("""
                    UPDATE players
                    SET referral_paid = 1
                    WHERE user_id = ?
                """, (player["id"],))

        else:
            db.execute(
                "UPDATE players SET username = ? WHERE user_id = ?",
                (player["username"], player["id"])
            )

        row = db.execute(
            "SELECT * FROM players WHERE user_id = ?",
            (player["id"],)
        ).fetchone()

        elapsed = max(0, now - row["energy_updated_at"])
        regenerated = elapsed // ENERGY_REGEN_SECONDS
        energy = min(MAX_ENERGY, row["energy"] + regenerated)

        updated_at = (
            now if energy == MAX_ENERGY
            else row["energy_updated_at"] + regenerated * ENERGY_REGEN_SECONDS
        )

        db.execute("""
            UPDATE players
            SET energy = ?, energy_updated_at = ?
            WHERE user_id = ?
        """, (energy, updated_at, player["id"]))

        referrals = db.execute(
            "SELECT COUNT(*) FROM players WHERE referred_by = ?",
            (player["id"],)
        ).fetchone()[0]

        db.commit()

    return jsonify({
        "user_id": player["id"],
        "username": player["username"],
        "coins": row["coins"],
        "energy": energy,
        "max_energy": MAX_ENERGY,
        "referrals": referrals,
        "referral_reward": REFERRAL_REWARD,
        "referral_code": f"ref_{player['id']}"
    })


@app.route("/api/tap", methods=["POST"])
def tap():
    player = get_player()
    if not player:
        return jsonify({"error": "Telegram verification failed"}), 401

    now = int(time.time())

    with connect_db() as db:
        db.execute("BEGIN IMMEDIATE")

        row = db.execute(
            "SELECT * FROM players WHERE user_id = ?",
            (player["id"],)
        ).fetchone()

        if not row:
            db.rollback()
            return jsonify({"error": "Player not registered"}), 404

        elapsed = max(0, now - row["energy_updated_at"])
        regenerated = elapsed // ENERGY_REGEN_SECONDS
        energy = min(MAX_ENERGY, row["energy"] + regenerated)

        if energy <= 0:
            db.execute("""
                UPDATE players
                SET energy = ?, energy_updated_at = ?
                WHERE user_id = ?
            """, (energy, now, player["id"]))
            db.commit()
            return jsonify({
                "error": "No energy",
                "coins": row["coins"],
                "energy": energy
            }), 400

        energy -= 1
        coins = row["coins"] + COINS_PER_TAP

        updated_at = (
            now if energy == MAX_ENERGY
            else row["energy_updated_at"] + regenerated * ENERGY_REGEN_SECONDS
        )

        db.execute("""
            UPDATE players
            SET coins = ?, energy = ?, energy_updated_at = ?
            WHERE user_id = ?
        """, (coins, energy, updated_at, player["id"]))

        db.commit()

    return jsonify({
        "coins": coins,
        "energy": energy
    })


init_db()
