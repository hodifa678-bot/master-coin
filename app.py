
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

MAX_ENERGY = 1000
ENERGY_REGEN_SECONDS = 3
REFERRAL_REWARD = 10000

# تكلفة الانتقال إلى المستوى التالي
UPGRADES = {
    1: {"tap": 1, "cost": 0},
    2: {"tap": 2, "cost": 5000},
    3: {"tap": 5, "cost": 15000},
    4: {"tap": 10, "cost": 50000},
    5: {"tap": 25, "cost": 150000},
}

PAID_SKIP_PRICES = {
    2: 3,
    3: 5,
    4: 8,
    5: 12,
}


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

        columns = {
            row["name"]
            for row in db.execute("PRAGMA table_info(players)").fetchall()
        }

        if "level" not in columns:
            db.execute(
                "ALTER TABLE players ADD COLUMN level INTEGER NOT NULL DEFAULT 1"
            )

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
            b"WebAppData",
            BOT_TOKEN.encode(),
            hashlib.sha256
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
    return verify_telegram_data(
        request.headers.get("X-Telegram-Init-Data", "")
    )


def regenerate_energy(row, now):
    elapsed = max(0, now - row["energy_updated_at"])
    regenerated = elapsed // ENERGY_REGEN_SECONDS

    energy = min(MAX_ENERGY, row["energy"] + regenerated)

    if energy >= MAX_ENERGY:
        updated_at = now
    else:
        updated_at = (
            row["energy_updated_at"]
            + regenerated * ENERGY_REGEN_SECONDS
        )

    return energy, updated_at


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

        row = db.execute(
            "SELECT * FROM players WHERE user_id = ?",
            (player["id"],)
        ).fetchone()

        if not row:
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
                INSERT INTO players (
                    user_id, username, coins, energy,
                    energy_updated_at, referred_by,
                    referral_paid, created_at, level
                )
                VALUES (?, ?, 0, ?, ?, ?, 0, ?, 1)
            """, (
                player["id"],
                player["username"],
                MAX_ENERGY,
                now,
                inviter_id,
                now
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

        energy, updated_at = regenerate_energy(row, now)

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

    level = row["level"]

    return jsonify({
        "user_id": player["id"],
        "username": player["username"],
        "coins": row["coins"],
        "energy": energy,
        "max_energy": MAX_ENERGY,
        "level": level,
        "tap_reward": UPGRADES[level]["tap"],
        "next_level_cost": (
            UPGRADES[level + 1]["cost"]
            if level < 5 else None
        ),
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

        energy, updated_at = regenerate_energy(row, now)

        if energy <= 0:
            db.execute("""
                UPDATE players
                SET energy = ?, energy_updated_at = ?
                WHERE user_id = ?
            """, (energy, updated_at, player["id"]))
            db.commit()

            return jsonify({"error": "No energy"}), 400

        level = row["level"]
        reward = UPGRADES[level]["tap"]

        energy -= 1
        coins = row["coins"] + reward

        db.execute("""
            UPDATE players
            SET coins = ?, energy = ?, energy_updated_at = ?
            WHERE user_id = ?
        """, (coins, energy, updated_at, player["id"]))

        db.commit()

    return jsonify({
        "coins": coins,
        "energy": energy,
        "level": level,
        "tap_reward": reward
    })


@app.route("/api/upgrade", methods=["POST"])
def upgrade():
    player = get_player()

    if not player:
        return jsonify({"error": "Telegram verification failed"}), 401

    with connect_db() as db:
        db.execute("BEGIN IMMEDIATE")

        row = db.execute(
            "SELECT * FROM players WHERE user_id = ?",
            (player["id"],)
        ).fetchone()

        if not row:
            db.rollback()
            return jsonify({"error": "Player not registered"}), 404

        current_level = row["level"]

        if current_level >= 5:
            db.rollback()
            return jsonify({"error": "You already have the maximum level"}), 400

        next_level = current_level + 1
        cost = UPGRADES[next_level]["cost"]

        if row["coins"] < cost:
            db.rollback()
            return jsonify({
                "error": "Not enough coins",
                "required": cost,
                "coins": row["coins"]
            }), 400

        new_coins = row["coins"] - cost

        db.execute("""
            UPDATE players
            SET level = ?, coins = ?
            WHERE user_id = ?
        """, (next_level, new_coins, player["id"]))

        db.commit()

    return jsonify({
        "success": True,
        "level": next_level,
        "coins": new_coins,
        "tap_reward": UPGRADES[next_level]["tap"]
    })


@app.route("/api/upgrades", methods=["GET"])
def upgrade_info():
    return jsonify({
        "levels": [
            {
                "level": level,
                "tap_reward": details["tap"],
                "coin_cost": details["cost"],
                "paid_skip_usdt": PAID_SKIP_PRICES.get(level)
            }
            for level, details in UPGRADES.items()
        ]
    })


init_db()
