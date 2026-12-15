
import os
import json
import hmac
import hashlib
import sqlite3
import time
from urllib.parse import parse_qsl

import psycopg2
from psycopg2.extras import DictCursor

from flask import Flask, request, jsonify, send_from_directory

app = Flask(__name__)

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
DATABASE_URL = os.environ.get("DATABASE_URL", "")
DATABASE_PATH = os.environ.get("DATABASE_PATH", "master_coin.db")
BOT_USERNAME = os.environ.get(
    "BOT_USERNAME", "MasterCoinMiningBot"
).lstrip("@")

MAX_ENERGY = 1000
ENERGY_REGEN_SECONDS = 3
REFERRAL_REWARD = 10000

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
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is missing in Render Environment")

    return psycopg2.connect(
        DATABASE_URL,
        sslmode="require",
        connect_timeout=15,
        cursor_factory=DictCursor
    )


def init_db():
    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS players (
                    user_id BIGINT PRIMARY KEY,
                    username TEXT DEFAULT '',
                    coins BIGINT NOT NULL DEFAULT 0,
                    energy INTEGER NOT NULL DEFAULT 1000,
                    energy_updated_at BIGINT NOT NULL,
                    referred_by BIGINT,
                    referral_paid INTEGER NOT NULL DEFAULT 0,
                    created_at BIGINT NOT NULL,
                    level INTEGER NOT NULL DEFAULT 1
                )
            """)

            cur.execute("""
                ALTER TABLE players
                ADD COLUMN IF NOT EXISTS level INTEGER NOT NULL DEFAULT 1
            """)
            cur.execute("""
                ALTER TABLE players
                ADD COLUMN IF NOT EXISTS referred_by BIGINT
            """)
            cur.execute("""
                ALTER TABLE players
                ADD COLUMN IF NOT EXISTS referral_paid INTEGER NOT NULL DEFAULT 0
            """)
            cur.execute("""
                ALTER TABLE players
                ADD COLUMN IF NOT EXISTS username TEXT DEFAULT ''
            """)
            cur.execute("""
                ALTER TABLE players
                ADD COLUMN IF NOT EXISTS coins BIGINT NOT NULL DEFAULT 0
            """)
            cur.execute("""
                ALTER TABLE players
                ADD COLUMN IF NOT EXISTS energy INTEGER NOT NULL DEFAULT 1000
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_players_referred_by
                ON players(referred_by)
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS app_migrations (
                    migration_name TEXT PRIMARY KEY,
                    completed_at BIGINT NOT NULL
                )
            """)


def migrate_sqlite_data():
    """
    ينقل بيانات master_coin.db القديمة إلى Neon مرة واحدة.
    لا يحذف ملف SQLite ولا يستبدل بيانات موجودة في Neon.
    """
    if not os.path.exists(DATABASE_PATH):
        print("SQLite migration skipped: old database file not found.")
        return

    with connect_db() as pg:
        with pg.cursor() as cur:
            cur.execute("""
                SELECT migration_name
                FROM app_migrations
                WHERE migration_name = %s
            """, ("sqlite_players_v1",))

            if cur.fetchone():
                print("SQLite migration already completed.")
                return

    try:
        old_db = sqlite3.connect(DATABASE_PATH)
        old_db.row_factory = sqlite3.Row

        old_rows = old_db.execute(
            "SELECT * FROM players"
        ).fetchall()

        old_db.close()

    except Exception as exc:
        print("SQLite migration read error:", str(exc))
        return

    migrated = 0

    with connect_db() as pg:
        with pg.cursor() as cur:
            for row in old_rows:
                data = dict(row)

                cur.execute("""
                    INSERT INTO players (
                        user_id, username, coins, energy,
                        energy_updated_at, referred_by,
                        referral_paid, created_at, level
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (user_id) DO NOTHING
                """, (
                    data["user_id"],
                    data.get("username", ""),
                    data.get("coins", 0),
                    data.get("energy", MAX_ENERGY),
                    data.get("energy_updated_at", int(time.time())),
                    data.get("referred_by"),
                    data.get("referral_paid", 0),
                    data.get("created_at", int(time.time())),
                    data.get("level", 1)
                ))

                migrated += cur.rowcount

            cur.execute("""
                INSERT INTO app_migrations (migration_name, completed_at)
                VALUES (%s, %s)
                ON CONFLICT (migration_name) DO NOTHING
            """, ("sqlite_players_v1", int(time.time())))

    print("SQLite migration finished. New rows:", migrated)


def verify_telegram_data(init_data):
    if not BOT_TOKEN or not init_data:
        return None

    try:
        values = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = values.pop("hash", None)

        if not received_hash:
            return None

        data_check_string = "\n".join(
            f"{key}={value}"
            for key, value in sorted(values.items())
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


def get_referral_link(user_id):
    return (
        f"https://t.me/{BOT_USERNAME}"
        f"?startapp=ref_{user_id}"
    )


def apply_referral(db, player_id, start_param):
    if not start_param or not start_param.startswith("ref_"):
        return False

    try:
        inviter_id = int(start_param[4:])
    except (ValueError, TypeError):
        return False

    if inviter_id == player_id:
        return False

    with db.cursor() as cur:
        cur.execute("""
            SELECT user_id
            FROM players
            WHERE user_id = %s
        """, (inviter_id,))

        if not cur.fetchone():
            return False

        cur.execute("""
            UPDATE players
            SET referred_by = %s, referral_paid = 1
            WHERE user_id = %s
              AND referred_by IS NULL
              AND referral_paid = 0
        """, (inviter_id, player_id))

        if cur.rowcount != 1:
            return False

        cur.execute("""
            UPDATE players
            SET coins = coins + %s
            WHERE user_id = %s
        """, (REFERRAL_REWARD, inviter_id))

    return True


def referral_data(db, user_id):
    with db.cursor() as cur:
        cur.execute("""
            SELECT COUNT(*)
            FROM players
            WHERE referred_by = %s
        """, (user_id,))

        count = cur.fetchone()[0]

    link = get_referral_link(user_id)

    return {
        "referrals": count,
        "referral_count": count,
        "total_referrals": count,
        "referral_reward": REFERRAL_REWARD,
        "referral_earnings": count * REFERRAL_REWARD,
        "referral_code": f"ref_{user_id}",
        "referral_link": link,
        "referral_url": link,
        "invite_link": link
    }


@app.route("/")
def home():
    return send_from_directory("static", "index.html")


@app.route("/health")
def health():
    try:
        with connect_db() as db:
            with db.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()

        return jsonify({
            "status": "ok",
            "database": "connected"
        })

    except Exception as exc:
        return jsonify({
            "status": "error",
            "database": "disconnected",
            "message": str(exc)
        }), 500


@app.route("/api/me", methods=["GET"])
def player_info():
    player = get_player()

    if not player:
        return jsonify({"error": "Telegram verification failed"}), 401

    now = int(time.time())

    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("""
                INSERT INTO players (
                    user_id, username, coins, energy,
                    energy_updated_at, referred_by,
                    referral_paid, created_at, level
                )
                VALUES (%s, %s, 0, %s, %s, NULL, 0, %s, 1)
                ON CONFLICT (user_id) DO NOTHING
            """, (
                player["id"], player["username"],
                MAX_ENERGY, now, now
            ))

            cur.execute("""
                UPDATE players
                SET username = %s
                WHERE user_id = %s
            """, (player["username"], player["id"]))

            cur.execute("""
                SELECT *
                FROM players
                WHERE user_id = %s
                FOR UPDATE
            """, (player["id"],))

            row = cur.fetchone()

            apply_referral(
                db,
                player["id"],
                player["start_param"]
            )

            cur.execute("""
                SELECT *
                FROM players
                WHERE user_id = %s
            """, (player["id"],))

            row = cur.fetchone()

            energy, updated_at = regenerate_energy(row, now)

            cur.execute("""
                UPDATE players
                SET energy = %s, energy_updated_at = %s
                WHERE user_id = %s
            """, (energy, updated_at, player["id"]))

            cur.execute("""
                SELECT *
                FROM players
                WHERE user_id = %s
            """, (player["id"],))

            row = cur.fetchone()
            referrals = referral_data(db, player["id"])

    level = row["level"]

    return jsonify({
        "user_id": player["id"],
        "username": player["username"],
        "coins": row["coins"],
        "energy": row["energy"],
        "max_energy": MAX_ENERGY,
        "level": level,
        "tap_reward": UPGRADES[level]["tap"],
        "next_level_cost": (
            UPGRADES[level + 1]["cost"]
            if level < 5 else None
        ),
        **referrals
    })


@app.route("/api/referrals", methods=["GET"])
def referrals_info():
    player = get_player()

    if not player:
        return jsonify({"error": "Telegram verification failed"}), 401

    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("""
                SELECT user_id
                FROM players
                WHERE user_id = %s
            """, (player["id"],))

            if not cur.fetchone():
                return jsonify({"error": "Player not registered"}), 404

        data = referral_data(db, player["id"])

    return jsonify({"success": True, **data})


@app.route("/api/tap", methods=["POST"])
def tap():
    player = get_player()

    if not player:
        return jsonify({"error": "Telegram verification failed"}), 401

    now = int(time.time())

    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("""
                SELECT *
                FROM players
                WHERE user_id = %s
                FOR UPDATE
            """, (player["id"],))

            row = cur.fetchone()

            if not row:
                return jsonify({"error": "Player not registered"}), 404

            energy, updated_at = regenerate_energy(row, now)

            if energy <= 0:
                cur.execute("""
                    UPDATE players
                    SET energy = %s, energy_updated_at = %s
                    WHERE user_id = %s
                """, (energy, updated_at, player["id"]))

                return jsonify({"error": "No energy"}), 400

            level = row["level"]
            reward = UPGRADES[level]["tap"]

            energy -= 1
            coins = row["coins"] + reward

            cur.execute("""
                UPDATE players
                SET coins = %s, energy = %s, energy_updated_at = %s
                WHERE user_id = %s
            """, (coins, energy, updated_at, player["id"]))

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
        with db.cursor() as cur:
            cur.execute("""
                SELECT *
                FROM players
                WHERE user_id = %s
                FOR UPDATE
            """, (player["id"],))

            row = cur.fetchone()

            if not row:
                return jsonify({"error": "Player not registered"}), 404

            current_level = row["level"]

            if current_level >= 5:
                return jsonify({
                    "error": "You already have the maximum level"
                }), 400

            next_level = current_level + 1
            cost = UPGRADES[next_level]["cost"]

            if row["coins"] < cost:
                return jsonify({
                    "error": "Not enough coins",
                    "required": cost,
                    "coins": row["coins"]
                }), 400

            new_coins = row["coins"] - cost

            cur.execute("""
                UPDATE players
                SET level = %s, coins = %s
                WHERE user_id = %s
            """, (next_level, new_coins, player["id"]))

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


# Create tables, then attempt the one-time SQLite migration.
init_db()
migrate_sqlite_data()
