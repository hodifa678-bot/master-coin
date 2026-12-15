import os
import json
import base64
import secrets
import hmac
import hashlib
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import parse_qsl, urlencode
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError
from contextlib import contextmanager

import psycopg2
from psycopg2.extras import RealDictCursor
from flask import Flask, request, jsonify, send_from_directory
from coincurve import PublicKey
from Crypto.Hash import keccak

app = Flask(__name__)

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
DATABASE_URL = os.environ.get("DATABASE_URL", "")
TRONGRID_API_KEY = os.environ.get("TRONGRID_API_KEY", "")
PAYMENT_WALLET = os.environ.get("PAYMENT_WALLET", "").strip()
BOT_USERNAME = os.environ.get(
    "BOT_USERNAME", "MasterCoinMiningBot"
).lstrip("@")

MAX_ENERGY = 1000
ENERGY_REGEN_SECONDS = 3
REFERRAL_REWARD = 10000
MAX_TAP_BATCH = 25

# MASTER COIN PREMIUM: دفعة واحدة مدى الحياة، والتعدين يُحتسب من وقت الخادم.
PREMIUM_PRICE_USDT = 10
PREMIUM_MINING_RATE = 10  # MC per minute
PREMIUM_MINING_INTERVAL = 60
PREMIUM_MAX_OFFLINE_SECONDS = 24 * 60 * 60  # أقصى تراكم: 24 ساعة
TRON_USDT_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
TRONGRID_BASE_URL = "https://api.trongrid.io"
# Disabled by default. Enable only temporarily in Render for administrator testing.
PREMIUM_TEST_MODE = os.environ.get("PREMIUM_TEST_MODE", "false").strip().lower() == "true"

# أرقام حسابات المديرين مفصولة بفواصل في Render.
# مثال: ADMIN_TELEGRAM_IDS=1794573828
ADMIN_TELEGRAM_IDS = {
    int(value.strip())
    for value in os.environ.get("ADMIN_TELEGRAM_IDS", "").split(",")
    if value.strip().isdigit()
}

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

DAILY_TASKS = {
    "daily_login": {
        "title": "تسجيل الدخول اليومي",
        "reward": 500,
        "target": 1
    },
    "play_5_minutes": {
        "title": "اللعب لمدة 5 دقائق",
        "reward": 1000,
        "target": 300
    },
    "tap_100": {
        "title": "تنفيذ 100 ضغطة",
        "reward": 500,
        "target": 100
    }
}

ACHIEVEMENTS = {
    "coins_10000": {
        "title": "جمع 10,000 MC إجمالياً",
        "description": "اجمع 10,000 عملة من جميع مصادر المكافآت.",
        "target": 10000,
        "reward": 1000,
        "metric": "total_earned"
    },
    "referrals_5": {
        "title": "دعوة 5 أصدقاء",
        "description": "قم بدعوة 5 لاعبين جدد.",
        "target": 5,
        "reward": 5000,
        "metric": "referrals"
    },
    "level_5": {
        "title": "الوصول إلى المستوى الخامس",
        "description": "قم بترقية حسابك إلى المستوى الخامس.",
        "target": 5,
        "reward": 10000,
        "metric": "level"
    },
    "taps_1000": {
        "title": "تنفيذ 1,000 ضغطة",
        "description": "نفّذ 1,000 ضغطة في اللعبة.",
        "target": 1000,
        "reward": 2500,
        "metric": "total_taps"
    }
}

# أنواع الشروط التي يمكن للنظام التحقق منها تلقائياً.
AUTO_CONDITIONS = {
    "total_taps": "إجمالي الضغطات",
    "total_earned": "إجمالي العملات المكتسبة",
    "referrals": "عدد الإحالات",
    "level": "المستوى"
}


# ==========================================
# DATABASE CONNECTION - NEON POSTGRESQL
# ==========================================

@contextmanager
def connect_db():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is missing")

    conn = psycopg2.connect(
        DATABASE_URL,
        sslmode="require",
        connect_timeout=15,
        cursor_factory=RealDictCursor
    )

    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS players (
                    user_id BIGINT PRIMARY KEY,
                    username TEXT NOT NULL DEFAULT '',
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
                ADD COLUMN IF NOT EXISTS total_taps BIGINT NOT NULL DEFAULT 0
            """)

            cur.execute("""
                ALTER TABLE players
                ADD COLUMN IF NOT EXISTS total_earned BIGINT NOT NULL DEFAULT 0
            """)

            cur.execute("""
                ALTER TABLE players
                ADD COLUMN IF NOT EXISTS premium_active BOOLEAN NOT NULL DEFAULT FALSE
            """)

            cur.execute("""
                ALTER TABLE players
                ADD COLUMN IF NOT EXISTS premium_started_at BIGINT
            """)

            cur.execute("""
                ALTER TABLE players
                ADD COLUMN IF NOT EXISTS premium_last_mined_at BIGINT
            """)

            cur.execute("""
                ALTER TABLE players
                ADD COLUMN IF NOT EXISTS wallet_address TEXT
            """)

            cur.execute("""
                ALTER TABLE players
                ADD COLUMN IF NOT EXISTS premium_test_mode BOOLEAN NOT NULL DEFAULT FALSE
            """)

            cur.execute("""
                ALTER TABLE players
                ADD COLUMN IF NOT EXISTS premium_test_mined_total BIGINT NOT NULL DEFAULT 0
            """)

            cur.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_players_wallet_address_unique
                ON players (LOWER(wallet_address))
                WHERE wallet_address IS NOT NULL AND wallet_address <> ''
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS wallet_challenges (
                    nonce TEXT PRIMARY KEY,
                    user_id BIGINT NOT NULL REFERENCES players(user_id) ON DELETE CASCADE,
                    wallet_address TEXT NOT NULL,
                    message TEXT NOT NULL,
                    created_at BIGINT NOT NULL,
                    expires_at BIGINT NOT NULL,
                    used_at BIGINT
                )
            """)

            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_wallet_challenges_user
                ON wallet_challenges(user_id, created_at DESC)
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS premium_payments (
                    id BIGSERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL REFERENCES players(user_id) ON DELETE CASCADE,
                    txid TEXT NOT NULL UNIQUE,
                    amount_usdt NUMERIC(20, 6) NOT NULL,
                    from_address TEXT NOT NULL DEFAULT '',
                    to_address TEXT NOT NULL,
                    created_at BIGINT NOT NULL,
                    confirmed_at BIGINT NOT NULL
                )
            """)

            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_premium_payments_user
                ON premium_payments(user_id, confirmed_at DESC)
            """)

            # Migrate an existing administrator-only test activation from the old schema.
            # A real recorded payment always takes precedence and is never marked as test.
            if ADMIN_TELEGRAM_IDS:
                admin_ids = list(ADMIN_TELEGRAM_IDS)
                cur.execute("""
                    UPDATE players p
                    SET premium_test_mode = TRUE,
                        premium_test_mined_total = GREATEST(
                            premium_test_mined_total,
                            LEAST(14400, GREATEST(0,
                                ((COALESCE(p.premium_last_mined_at, p.premium_started_at)
                                  - p.premium_started_at) / 60) * 10
                            ))
                        )
                    WHERE p.user_id = ANY(%s)
                      AND p.premium_active = TRUE
                      AND p.premium_started_at IS NOT NULL
                      AND NOT EXISTS (
                          SELECT 1 FROM premium_payments pay
                          WHERE pay.user_id = p.user_id
                      )
                """, (admin_ids,))

            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_players_referred_by
                ON players(referred_by)
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS daily_tasks (
                    id BIGSERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL REFERENCES players(user_id)
                        ON DELETE CASCADE,
                    task_date DATE NOT NULL,
                    task_key TEXT NOT NULL,
                    progress INTEGER NOT NULL DEFAULT 0,
                    claimed BOOLEAN NOT NULL DEFAULT FALSE,
                    last_ping_at BIGINT,
                    UNIQUE(user_id, task_date, task_key)
                )
            """)

            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_daily_tasks_user_date
                ON daily_tasks(user_id, task_date)
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS achievement_claims (
                    user_id BIGINT NOT NULL REFERENCES players(user_id)
                        ON DELETE CASCADE,
                    achievement_key TEXT NOT NULL,
                    claimed_at BIGINT NOT NULL,
                    PRIMARY KEY (user_id, achievement_key)
                )
            """)

            # المهمات الخاصة التي ينشئها المدير.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS special_tasks (
                    id BIGSERIAL PRIMARY KEY,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    reward BIGINT NOT NULL CHECK (reward > 0),
                    task_type TEXT NOT NULL
                        CHECK (task_type IN ('manual', 'automatic')),
                    condition_type TEXT,
                    condition_target BIGINT,
                    active BOOLEAN NOT NULL DEFAULT TRUE,
                    created_at BIGINT NOT NULL
                )
            """)

            # طلبات إنجاز المهمات اليدوية وسجل مكافآت المهمات التلقائية.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS special_task_submissions (
                    id BIGSERIAL PRIMARY KEY,
                    task_id BIGINT NOT NULL REFERENCES special_tasks(id)
                        ON DELETE CASCADE,
                    user_id BIGINT NOT NULL REFERENCES players(user_id)
                        ON DELETE CASCADE,
                    proof TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'approved', 'rejected')),
                    reward_paid BOOLEAN NOT NULL DEFAULT FALSE,
                    created_at BIGINT NOT NULL,
                    reviewed_at BIGINT,
                    reviewed_by BIGINT,
                    UNIQUE(task_id, user_id)
                )
            """)

            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_special_tasks_active
                ON special_tasks(active)
            """)

            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_special_submissions_status
                ON special_task_submissions(status)
            """)


# ==========================================
# COMMON HELPERS
# ==========================================

def error_response(message, status=400, **extra):
    payload = {"success": False, "error": message}
    payload.update(extra)
    return jsonify(payload), status


def get_jordan_date(now=None):
    if now is None:
        now = int(time.time())

    return datetime.fromtimestamp(
        now,
        ZoneInfo("Asia/Amman")
    ).date()


def ensure_daily_tasks(db, user_id, now):
    task_date = get_jordan_date(now)

    with db.cursor() as cur:
        for task_key in DAILY_TASKS:
            initial_progress = 1 if task_key == "daily_login" else 0

            cur.execute("""
                INSERT INTO daily_tasks (
                    user_id, task_date, task_key,
                    progress, claimed, last_ping_at
                )
                VALUES (%s, %s, %s, %s, FALSE, %s)
                ON CONFLICT (user_id, task_date, task_key)
                DO NOTHING
            """, (
                user_id,
                task_date,
                task_key,
                initial_progress,
                now if task_key == "play_5_minutes" else None
            ))


def get_daily_tasks(db, user_id, now):
    ensure_daily_tasks(db, user_id, now)
    task_date = get_jordan_date(now)

    with db.cursor() as cur:
        cur.execute("""
            SELECT task_key, progress, claimed
            FROM daily_tasks
            WHERE user_id = %s AND task_date = %s
        """, (user_id, task_date))
        rows = cur.fetchall()

    result = []

    for row in rows:
        key = row["task_key"]
        config = DAILY_TASKS.get(key)
        if not config:
            continue

        progress = int(row["progress"])
        target = config["target"]

        result.append({
            "key": key,
            "title": config["title"],
            "reward": config["reward"],
            "progress": min(progress, target),
            "target": target,
            "claimed": bool(row["claimed"]),
            "can_claim": progress >= target and not row["claimed"]
        })

    result.sort(key=lambda item: list(DAILY_TASKS).index(item["key"]))
    return result


# ==========================================
# TELEGRAM AUTHENTICATION
# ==========================================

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
        current_time = int(time.time())

        # رفض بيانات تسجيل الدخول القديمة أو ذات التاريخ المستقبلي.
        if auth_date <= 0 or auth_date > current_time + 60:
            return None
        if current_time - auth_date > 86400:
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


def get_admin():
    player = get_player()
    if not player or player["id"] not in ADMIN_TELEGRAM_IDS:
        return None
    return player


# ==========================================
# ENERGY SYSTEM
# ==========================================

def regenerate_energy(row, now):
    elapsed = max(0, now - int(row["energy_updated_at"]))
    regenerated = elapsed // ENERGY_REGEN_SECONDS

    energy = min(MAX_ENERGY, int(row["energy"]) + regenerated)

    if energy >= MAX_ENERGY:
        updated_at = now
    else:
        updated_at = (
            int(row["energy_updated_at"])
            + regenerated * ENERGY_REGEN_SECONDS
        )

    return energy, updated_at


# ==========================================
# REFERRAL SYSTEM
# ==========================================

def get_referral_link(user_id):
    return f"https://t.me/{BOT_USERNAME}?startapp=ref_{user_id}"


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
        cur.execute(
            "SELECT user_id FROM players WHERE user_id = %s",
            (inviter_id,)
        )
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
            SET coins = coins + %s,
                total_earned = total_earned + %s
            WHERE user_id = %s
        """, (REFERRAL_REWARD, REFERRAL_REWARD, inviter_id))

        return cur.rowcount == 1


def referral_data(db, user_id):
    with db.cursor() as cur:
        cur.execute("""
            SELECT COUNT(*) AS total
            FROM players
            WHERE referred_by = %s
        """, (user_id,))
        count = int(cur.fetchone()["total"])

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


# ==========================================
# ACHIEVEMENTS
# ==========================================

def achievement_progress(db, user_row):
    referrals = referral_data(db, int(user_row["user_id"]))["referrals"]

    metrics = {
        "total_earned": int(user_row["total_earned"]),
        "referrals": referrals,
        "level": int(user_row["level"]),
        "total_taps": int(user_row["total_taps"])
    }

    with db.cursor() as cur:
        cur.execute("""
            SELECT achievement_key
            FROM achievement_claims
            WHERE user_id = %s
        """, (int(user_row["user_id"]),))
        claimed_keys = {row["achievement_key"] for row in cur.fetchall()}

    result = []
    for key, config in ACHIEVEMENTS.items():
        progress = min(metrics[config["metric"]], config["target"])
        claimed = key in claimed_keys
        completed = progress >= config["target"]

        result.append({
            "key": key,
            "title": config["title"],
            "description": config["description"],
            "progress": progress,
            "target": config["target"],
            "reward": config["reward"],
            "claimed": claimed,
            "completed": completed,
            "can_claim": completed and not claimed
        })

    return result


@app.route("/api/achievements", methods=["GET"])
def achievements_info():
    player = get_player()
    if not player:
        return error_response("Telegram verification failed", 401)

    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute(
                "SELECT * FROM players WHERE user_id = %s",
                (player["id"],)
            )
            row = cur.fetchone()
            if not row:
                return error_response("Player not registered", 404)

        achievements = achievement_progress(db, row)

    return jsonify({"success": True, "achievements": achievements})


@app.route("/api/achievements/claim", methods=["POST"])
def claim_achievement():
    player = get_player()
    if not player:
        return error_response("Telegram verification failed", 401)

    data = request.get_json(silent=True) or {}
    achievement_key = data.get("achievement_key")

    if achievement_key not in ACHIEVEMENTS:
        return error_response("Invalid achievement")

    config = ACHIEVEMENTS[achievement_key]
    user_id = player["id"]
    now = int(time.time())

    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("""
                SELECT * FROM players
                WHERE user_id = %s
                FOR UPDATE
            """, (user_id,))
            row = cur.fetchone()

            if not row:
                return error_response("Player not registered", 404)

            current = achievement_progress(db, row)
            status = next(item for item in current if item["key"] == achievement_key)

            if status["claimed"]:
                return error_response("Achievement already claimed")
            if not status["completed"]:
                return error_response(
                    "Achievement not completed",
                    progress=status["progress"],
                    target=status["target"]
                )

            cur.execute("""
                INSERT INTO achievement_claims (user_id, achievement_key, claimed_at)
                VALUES (%s, %s, %s)
                ON CONFLICT (user_id, achievement_key) DO NOTHING
            """, (user_id, achievement_key, now))

            if cur.rowcount != 1:
                return error_response("Achievement already claimed")

            reward = config["reward"]
            cur.execute("""
                UPDATE players
                SET coins = coins + %s,
                    total_earned = total_earned + %s
                WHERE user_id = %s
                RETURNING coins
            """, (reward, reward, user_id))
            new_coins = int(cur.fetchone()["coins"])

    return jsonify({
        "success": True,
        "achievement_key": achievement_key,
        "reward": reward,
        "coins": new_coins
    })


# ==========================================
# SPECIAL TASKS - HELPERS
# ==========================================

def get_player_metric(db, user_id, metric):
    with db.cursor() as cur:
        cur.execute("""
            SELECT user_id, total_taps, total_earned, level
            FROM players
            WHERE user_id = %s
        """, (user_id,))
        row = cur.fetchone()

    if not row:
        return None

    if metric == "total_taps":
        return int(row["total_taps"])
    if metric == "total_earned":
        return int(row["total_earned"])
    if metric == "level":
        return int(row["level"])
    if metric == "referrals":
        return referral_data(db, user_id)["referrals"]

    return None


def special_task_public_data(task, submission=None, player_metric=None):
    task_type = task["task_type"]
    result = {
        "id": int(task["id"]),
        "title": task["title"],
        "description": task["description"],
        "reward": int(task["reward"]),
        "task_type": task_type,
        "active": bool(task["active"]),
        "created_at": int(task["created_at"])
    }

    if task_type == "automatic":
        result["condition_type"] = task["condition_type"]
        result["condition_name"] = AUTO_CONDITIONS.get(
            task["condition_type"], task["condition_type"]
        )
        result["condition_target"] = int(task["condition_target"] or 0)
        result["progress"] = int(player_metric or 0)
        result["completed"] = (
            player_metric is not None
            and player_metric >= int(task["condition_target"] or 0)
        )

    if submission:
        result["submission_id"] = int(submission["id"])
        result["submission_status"] = submission["status"]
        result["reward_paid"] = bool(submission["reward_paid"])
        result["proof"] = submission["proof"]

    return result


def validate_special_task_payload(data, partial=False):
    allowed = {"title", "description", "reward", "task_type",
               "condition_type", "condition_target", "active"}

    if not isinstance(data, dict):
        return None, "Invalid task data"

    if set(data.keys()) - allowed:
        return None, "Unknown task fields"

    normalized = {}

    if not partial or "title" in data:
        title = data.get("title")
        if not isinstance(title, str) or not title.strip() or len(title.strip()) > 100:
            return None, "Title must be 1-100 characters"
        normalized["title"] = title.strip()

    if not partial or "description" in data:
        description = data.get("description", "")
        if not isinstance(description, str) or len(description) > 1000:
            return None, "Description must be 0-1000 characters"
        normalized["description"] = description.strip()

    if not partial or "reward" in data:
        reward = data.get("reward")
        if isinstance(reward, bool) or not isinstance(reward, int) or reward < 1 or reward > 1000000000:
            return None, "Reward must be a positive whole number"
        normalized["reward"] = reward

    if not partial or "task_type" in data:
        task_type = data.get("task_type")
        if task_type not in ("manual", "automatic"):
            return None, "Task type must be manual or automatic"
        normalized["task_type"] = task_type

    task_type = normalized.get("task_type", data.get("task_type"))

    if task_type == "automatic":
        if not partial or "condition_type" in data or "task_type" in data:
            condition_type = data.get("condition_type")
            if condition_type not in AUTO_CONDITIONS:
                return None, "Invalid automatic condition"
            normalized["condition_type"] = condition_type

        if not partial or "condition_target" in data or "task_type" in data:
            target = data.get("condition_target")
            if isinstance(target, bool) or not isinstance(target, int) or target < 1 or target > 1000000000:
                return None, "Condition target must be a positive whole number"
            normalized["condition_target"] = target

    elif task_type == "manual":
        normalized["condition_type"] = None
        normalized["condition_target"] = None

    if "active" in data:
        if not isinstance(data["active"], bool):
            return None, "Active must be true or false"
        normalized["active"] = data["active"]

    return normalized, None


# ==========================================
# SPECIAL TASKS - PLAYER ENDPOINTS
# ==========================================

@app.route("/api/special-tasks", methods=["GET"])
def special_tasks_info():
    player = get_player()
    if not player:
        return error_response("Telegram verification failed", 401)

    user_id = player["id"]

    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("""
                SELECT *
                FROM players
                WHERE user_id = %s
            """, (user_id,))
            if not cur.fetchone():
                return error_response("Player not registered", 404)

            cur.execute("""
                SELECT t.*, s.id AS submission_id,
                       s.proof, s.status, s.reward_paid
                FROM special_tasks t
                LEFT JOIN special_task_submissions s
                  ON s.task_id = t.id AND s.user_id = %s
                WHERE t.active = TRUE
                ORDER BY t.created_at DESC, t.id DESC
            """, (user_id,))
            rows = cur.fetchall()

        tasks = []
        for task in rows:
            metric = None
            if task["task_type"] == "automatic":
                metric = get_player_metric(db, user_id, task["condition_type"])

            submission = None
            if task["submission_id"] is not None:
                submission = {
                    "id": task["submission_id"],
                    "proof": task["proof"],
                    "status": task["status"],
                    "reward_paid": task["reward_paid"]
                }

            tasks.append(special_task_public_data(task, submission, metric))

    return jsonify({"success": True, "tasks": tasks})


@app.route("/api/special-tasks/submit", methods=["POST"])
def submit_special_task():
    player = get_player()
    if not player:
        return error_response("Telegram verification failed", 401)

    data = request.get_json(silent=True) or {}
    task_id = data.get("task_id")
    proof = data.get("proof", "")

    if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id < 1:
        return error_response("Invalid task ID")
    if not isinstance(proof, str) or not proof.strip() or len(proof.strip()) > 2000:
        return error_response("Proof must be 1-2000 characters")

    user_id = player["id"]
    now = int(time.time())

    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("""
                SELECT id, task_type, active
                FROM special_tasks
                WHERE id = %s
            """, (task_id,))
            task = cur.fetchone()

            if not task or not task["active"]:
                return error_response("Task not found or inactive", 404)
            if task["task_type"] != "manual":
                return error_response("This task is not a manual task")

            cur.execute(
                "SELECT user_id FROM players WHERE user_id = %s",
                (user_id,)
            )
            if not cur.fetchone():
                return error_response("Player not registered", 404)

            cur.execute("""
                INSERT INTO special_task_submissions (
                    task_id, user_id, proof, status, reward_paid, created_at
                )
                VALUES (%s, %s, %s, 'pending', FALSE, %s)
                ON CONFLICT (task_id, user_id)
                DO UPDATE SET
                    proof = EXCLUDED.proof,
                    status = 'pending',
                    created_at = EXCLUDED.created_at,
                    reviewed_at = NULL,
                    reviewed_by = NULL
                WHERE special_task_submissions.status = 'rejected'
                  AND special_task_submissions.reward_paid = FALSE
                RETURNING id
            """, (task_id, user_id, proof.strip(), now))

            submission = cur.fetchone()
            if not submission:
                return error_response("You have already submitted this task")

    return jsonify({
        "success": True,
        "message": "Submission sent for admin review",
        "submission_id": int(submission["id"])
    })


@app.route("/api/special-tasks/claim", methods=["POST"])
def claim_automatic_special_task():
    player = get_player()
    if not player:
        return error_response("Telegram verification failed", 401)

    data = request.get_json(silent=True) or {}
    task_id = data.get("task_id")

    if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id < 1:
        return error_response("Invalid task ID")

    user_id = player["id"]
    now = int(time.time())

    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("""
                SELECT * FROM players
                WHERE user_id = %s
                FOR UPDATE
            """, (user_id,))
            player_row = cur.fetchone()

            if not player_row:
                return error_response("Player not registered", 404)

            cur.execute("""
                SELECT * FROM special_tasks
                WHERE id = %s AND active = TRUE
                FOR UPDATE
            """, (task_id,))
            task = cur.fetchone()

            if not task:
                return error_response("Task not found or inactive", 404)
            if task["task_type"] != "automatic":
                return error_response("This task requires manual proof")

            metric = get_player_metric(db, user_id, task["condition_type"])
            target = int(task["condition_target"] or 0)

            if metric is None or metric < target:
                return error_response(
                    "Task condition not completed",
                    progress=int(metric or 0),
                    target=target
                )

            cur.execute("""
                INSERT INTO special_task_submissions (
                    task_id, user_id, proof, status,
                    reward_paid, created_at, reviewed_at, reviewed_by
                )
                VALUES (%s, %s, '', 'approved', TRUE, %s, %s, 0)
                ON CONFLICT (task_id, user_id) DO NOTHING
                RETURNING id
            """, (task_id, user_id, now, now))

            submission = cur.fetchone()
            if not submission:
                return error_response("Task reward already claimed")

            reward = int(task["reward"])
            cur.execute("""
                UPDATE players
                SET coins = coins + %s,
                    total_earned = total_earned + %s
                WHERE user_id = %s
                RETURNING coins
            """, (reward, reward, user_id))
            new_coins = int(cur.fetchone()["coins"])

    return jsonify({
        "success": True,
        "task_id": task_id,
        "reward": reward,
        "coins": new_coins
    })


# ==========================================
# ADMIN - TASK MANAGEMENT
# ==========================================

@app.route("/api/admin/me", methods=["GET"])
def admin_me():
    admin = get_admin()
    if not admin:
        return error_response("Admin access denied", 403)
    return jsonify({
        "success": True,
        "is_admin": True,
        "admin_id": admin["id"]
    })


@app.route("/api/admin/tasks", methods=["GET", "POST"])
def admin_tasks():
    admin = get_admin()
    if not admin:
        return error_response("Admin access denied", 403)

    if request.method == "GET":
        with connect_db() as db:
            with db.cursor() as cur:
                cur.execute("""
                    SELECT t.*,
                           COUNT(s.id) AS submissions_count,
                           COUNT(s.id) FILTER (WHERE s.status = 'pending') AS pending_count
                    FROM special_tasks t
                    LEFT JOIN special_task_submissions s ON s.task_id = t.id
                    GROUP BY t.id
                    ORDER BY t.created_at DESC, t.id DESC
                """)
                rows = cur.fetchall()

        result = []
        for row in rows:
            item = dict(row)
            item["id"] = int(item["id"])
            item["reward"] = int(item["reward"])
            item["created_at"] = int(item["created_at"])
            item["active"] = bool(item["active"])
            item["submissions_count"] = int(item["submissions_count"])
            item["pending_count"] = int(item["pending_count"])
            if item["condition_target"] is not None:
                item["condition_target"] = int(item["condition_target"])
            result.append(item)

        return jsonify({"success": True, "tasks": result})

    data = request.get_json(silent=True) or {}
    normalized, error = validate_special_task_payload(data)
    if error:
        return error_response(error)

    now = int(time.time())
    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("""
                INSERT INTO special_tasks (
                    title, description, reward, task_type,
                    condition_type, condition_target, active, created_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
            """, (
                normalized["title"],
                normalized["description"],
                normalized["reward"],
                normalized["task_type"],
                normalized.get("condition_type"),
                normalized.get("condition_target"),
                normalized.get("active", True),
                now
            ))
            task_id = int(cur.fetchone()["id"])

    return jsonify({"success": True, "task_id": task_id}), 201


@app.route("/api/admin/tasks/<int:task_id>", methods=["PATCH", "DELETE"])
def admin_task_detail(task_id):
    admin = get_admin()
    if not admin:
        return error_response("Admin access denied", 403)

    if request.method == "DELETE":
        # تعطيل المهمة بدلاً من حذف السجل حتى لا نفقد سجل المراجعات.
        with connect_db() as db:
            with db.cursor() as cur:
                cur.execute("""
                    UPDATE special_tasks
                    SET active = FALSE
                    WHERE id = %s
                    RETURNING id
                """, (task_id,))
                if not cur.fetchone():
                    return error_response("Task not found", 404)

        return jsonify({"success": True, "deactivated": True})

    data = request.get_json(silent=True) or {}
    normalized, error = validate_special_task_payload(data, partial=True)
    if error:
        return error_response(error)
    if not normalized:
        return error_response("No fields to update")

    columns = []
    values = []
    for field in (
        "title", "description", "reward", "task_type",
        "condition_type", "condition_target", "active"
    ):
        if field in normalized:
            columns.append(f"{field} = %s")
            values.append(normalized[field])

    values.append(task_id)

    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute(
                f"UPDATE special_tasks SET {', '.join(columns)} "
                "WHERE id = %s RETURNING id",
                values
            )
            if not cur.fetchone():
                return error_response("Task not found", 404)

    return jsonify({"success": True})


# ==========================================
# ADMIN - SUBMISSIONS REVIEW
# ==========================================

@app.route("/api/admin/submissions", methods=["GET"])
def admin_submissions():
    admin = get_admin()
    if not admin:
        return error_response("Admin access denied", 403)

    status = request.args.get("status", "pending")
    if status not in ("pending", "approved", "rejected", "all"):
        return error_response("Invalid status filter")

    with connect_db() as db:
        with db.cursor() as cur:
            where_sql = "" if status == "all" else "WHERE s.status = %s"
            params = () if status == "all" else (status,)

            cur.execute(f"""
                SELECT s.id, s.task_id, s.user_id, s.proof,
                       s.status, s.reward_paid, s.created_at,
                       s.reviewed_at, s.reviewed_by,
                       t.title AS task_title, t.reward AS task_reward,
                       p.username
                FROM special_task_submissions s
                JOIN special_tasks t ON t.id = s.task_id
                JOIN players p ON p.user_id = s.user_id
                {where_sql}
                ORDER BY
                    CASE WHEN s.status = 'pending' THEN 0 ELSE 1 END,
                    s.created_at DESC
                LIMIT 500
            """, params)
            rows = cur.fetchall()

    submissions = []
    for row in rows:
        submissions.append({
            "id": int(row["id"]),
            "task_id": int(row["task_id"]),
            "user_id": int(row["user_id"]),
            "username": row["username"] or "",
            "task_title": row["task_title"],
            "task_reward": int(row["task_reward"]),
            "proof": row["proof"],
            "status": row["status"],
            "reward_paid": bool(row["reward_paid"]),
            "created_at": int(row["created_at"]),
            "reviewed_at": (
                int(row["reviewed_at"])
                if row["reviewed_at"] is not None else None
            ),
            "reviewed_by": (
                int(row["reviewed_by"])
                if row["reviewed_by"] is not None else None
            )
        })

    return jsonify({"success": True, "submissions": submissions})


@app.route("/api/admin/submissions/<int:submission_id>/review", methods=["POST"])
def admin_review_submission(submission_id):
    admin = get_admin()
    if not admin:
        return error_response("Admin access denied", 403)

    data = request.get_json(silent=True) or {}
    decision = data.get("decision")

    if decision not in ("approve", "reject"):
        return error_response("Decision must be approve or reject")

    now = int(time.time())

    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("""
                SELECT s.*, t.reward, t.active
                FROM special_task_submissions s
                JOIN special_tasks t ON t.id = s.task_id
                WHERE s.id = %s
                FOR UPDATE OF s
            """, (submission_id,))
            submission = cur.fetchone()

            if not submission:
                return error_response("Submission not found", 404)

            if submission["status"] != "pending":
                return error_response("Submission has already been reviewed")

            if decision == "reject":
                cur.execute("""
                    UPDATE special_task_submissions
                    SET status = 'rejected',
                        reviewed_at = %s,
                        reviewed_by = %s
                    WHERE id = %s AND status = 'pending'
                """, (now, admin["id"], submission_id))

                return jsonify({
                    "success": True,
                    "decision": "rejected"
                })

            if submission["reward_paid"]:
                return error_response("Reward already paid")

            reward = int(submission["reward"])

            cur.execute("""
                UPDATE special_task_submissions
                SET status = 'approved',
                    reward_paid = TRUE,
                    reviewed_at = %s,
                    reviewed_by = %s
                WHERE id = %s
                  AND status = 'pending'
                  AND reward_paid = FALSE
            """, (now, admin["id"], submission_id))

            if cur.rowcount != 1:
                return error_response("Submission has already been processed")

            cur.execute("""
                UPDATE players
                SET coins = coins + %s,
                    total_earned = total_earned + %s
                WHERE user_id = %s
                RETURNING coins
            """, (reward, reward, submission["user_id"]))

            player_row = cur.fetchone()
            if not player_row:
                raise RuntimeError("Player record not found during reward")

            new_coins = int(player_row["coins"])

    return jsonify({
        "success": True,
        "decision": "approved",
        "reward": reward,
        "coins": new_coins
    })


# ==========================================
# MAIN PAGE
# ==========================================

@app.route("/")
def home():
    return send_from_directory("static", "index.html")


# ==========================================
# HEALTH CHECK
# ==========================================

@app.route("/health")
def health():
    try:
        with connect_db() as db:
            with db.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()

        return jsonify({"status": "ok", "database": "connected"})

    except Exception:
        app.logger.exception("Database health check failed")
        return jsonify({
            "status": "error",
            "database": "unavailable"
        }), 503


# ==========================================
# PREMIUM MINING AND TRC20 PAYMENT HELPERS
# ==========================================

def apply_premium_mining(db, user_id, now):
    """Credit whole elapsed mining minutes, capped at 24 hours offline."""
    with db.cursor() as cur:
        cur.execute("""
            SELECT premium_active, premium_last_mined_at, premium_test_mode
            FROM players WHERE user_id = %s FOR UPDATE
        """, (user_id,))
        row = cur.fetchone()
        if not row or not row["premium_active"]:
            return 0

        last_mined = row["premium_last_mined_at"]
        if last_mined is None:
            cur.execute("""
                UPDATE players SET premium_last_mined_at = %s
                WHERE user_id = %s
            """, (now, user_id))
            return 0

        raw_elapsed = max(0, now - int(last_mined))
        elapsed = min(raw_elapsed, PREMIUM_MAX_OFFLINE_SECONDS)
        minutes = elapsed // PREMIUM_MINING_INTERVAL
        if minutes <= 0:
            return 0

        reward = int(minutes * PREMIUM_MINING_RATE)

        # If the player was away longer than 24 hours, discard the excess
        # offline time so it cannot be collected in repeated 24-hour claims.
        if raw_elapsed > PREMIUM_MAX_OFFLINE_SECONDS:
            new_last_mined = int(now)
        else:
            new_last_mined = int(last_mined) + int(minutes * PREMIUM_MINING_INTERVAL)

        cur.execute("""
            UPDATE players
            SET coins = coins + %s,
                total_earned = total_earned + %s,
                premium_test_mined_total = premium_test_mined_total + %s,
                premium_last_mined_at = %s
            WHERE user_id = %s
        """, (reward, reward, reward if row["premium_test_mode"] else 0,
              new_last_mined, user_id))
        return reward


def tron_b58decode(address):
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    if not isinstance(address, str) or not address:
        raise ValueError("Invalid TRON address")
    number = 0
    for char in address:
        if char not in alphabet:
            raise ValueError("Invalid TRON address")
        number = number * 58 + alphabet.index(char)
    raw = number.to_bytes((number.bit_length() + 7) // 8, "big") if number else b""
    leading = len(address) - len(address.lstrip("1"))
    decoded = b"\x00" * leading + raw
    if len(decoded) != 25:
        raise ValueError("Invalid TRON address length")
    payload, checksum = decoded[:-4], decoded[-4:]
    expected = hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]
    if not hmac.compare_digest(checksum, expected) or payload[0] != 0x41:
        raise ValueError("Invalid TRON address checksum")
    return payload


def tron_b58encode(payload):
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    checksum = hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]
    data = payload + checksum
    number = int.from_bytes(data, "big")
    encoded = ""
    while number:
        number, remainder = divmod(number, 58)
        encoded = alphabet[remainder] + encoded
    leading = len(data) - len(data.lstrip(b"\x00"))
    return "1" * leading + (encoded or "")


def tron_address_hex(address):
    return tron_b58decode(address).hex()


def verify_tron_message_signature(message, signature_hex):
    """Recover the TRON signer from a TronLink signMessageV2 signature."""
    if not isinstance(signature_hex, str):
        return None
    signature_hex = signature_hex.strip()
    if signature_hex.startswith("0x"):
        signature_hex = signature_hex[2:]
    try:
        signature = bytes.fromhex(signature_hex)
    except ValueError:
        return None
    if len(signature) != 65:
        return None
    recovery_id = signature[64]
    if recovery_id >= 27:
        recovery_id -= 27
    if recovery_id not in (0, 1):
        return None
    compact_signature = signature[:64] + bytes([recovery_id])
    message_bytes = message.encode("utf-8")
    prefix = b"\x19TRON Signed Message:\n" + str(len(message_bytes)).encode("ascii")
    digest = keccak.new(digest_bits=256)
    digest.update(prefix + message_bytes)
    try:
        public_key = PublicKey.from_signature_and_message(
            compact_signature, digest.digest(), hasher=None
        ).format(compressed=False)
    except Exception:
        return None
    address_hash = keccak.new(digest_bits=256)
    address_hash.update(public_key[1:])
    tron_payload = b"\x41" + address_hash.digest()[-20:]
    return tron_b58encode(tron_payload)


def verify_premium_usdt_transfer(txid):
    """Verify one solidified USDT TRC20 Transfer event by its exact TXID."""
    if not TRONGRID_API_KEY:
        raise RuntimeError("TRONGRID_API_KEY غير مضبوط في إعدادات الخادم")
    if not PAYMENT_WALLET:
        raise RuntimeError("PAYMENT_WALLET غير مضبوط في إعدادات الخادم")
    try:
        project_hex = tron_address_hex(PAYMENT_WALLET)[2:].lower()
        contract_hex = tron_address_hex(TRON_USDT_CONTRACT)[2:].lower()
    except ValueError as exc:
        raise RuntimeError("عنوان محفظة الدفع أو عقد USDT غير صالح") from exc

    headers = {
        "TRON-PRO-API-KEY": TRONGRID_API_KEY,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "MASTER-COIN-PREMIUM/2.0"
    }

    def post(path):
        req = Request(
            f"{TRONGRID_BASE_URL}/walletsolidity/{path}",
            data=json.dumps({"value": txid}).encode("utf-8"),
            headers=headers,
            method="POST"
        )
        try:
            with urlopen(req, timeout=20) as response:
                return json.loads(response.read().decode("utf-8"))
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError("تعذر الاتصال بشبكة TRON للتحقق من التحويل المؤكد. حاول لاحقاً.") from exc

    tx = post("gettransactionbyid")
    info = post("gettransactioninfobyid")
    if not tx or not info or str(info.get("id", "")).lower() != txid.lower():
        return None
    receipt = info.get("receipt") or {}
    if receipt.get("result") != "SUCCESS":
        return None
    if not info.get("blockNumber") or not isinstance(info.get("log"), list):
        return None

    transfer_topic = "ddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
    matches = []
    for log in info.get("log", []):
        if str(log.get("address", "")).lower().removeprefix("0x") != contract_hex:
            continue
        topics = log.get("topics") or []
        if len(topics) < 3 or str(topics[0]).lower().removeprefix("0x") != transfer_topic:
            continue
        from_hex = str(topics[1]).lower().removeprefix("0x")[-40:]
        to_hex = str(topics[2]).lower().removeprefix("0x")[-40:]
        try:
            amount = int(str(log.get("data", "0x0")), 16)
        except ValueError:
            continue
        if to_hex == project_hex and amount == PREMIUM_PRICE_USDT * 1_000_000:
            matches.append(from_hex)

    # Reject ambiguous transactions with more than one qualifying payment event.
    if len(matches) != 1:
        return None
    sender_payload = b"\x41" + bytes.fromhex(matches[0])
    sender = tron_b58encode(sender_payload)
    return {
        "amount_usdt": PREMIUM_PRICE_USDT,
        "from_address": sender,
        "to_address": PAYMENT_WALLET,
        "txid": txid.lower()
    }


# ==========================================
# PLAYER REGISTRATION AND PROFILE
# ==========================================

@app.route("/api/me", methods=["GET"])
def player_info():
    player = get_player()
    if not player:
        return error_response("Telegram verification failed", 401)

    now = int(time.time())
    user_id = player["id"]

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
                user_id, player["username"], MAX_ENERGY, now, now
            ))

            cur.execute("""
                SELECT * FROM players
                WHERE user_id = %s
                FOR UPDATE
            """, (user_id,))
            row = cur.fetchone()

            if not row:
                raise RuntimeError("Player registration failed")

            cur.execute("""
                UPDATE players SET username = %s
                WHERE user_id = %s
            """, (player["username"], user_id))

            apply_referral(db, user_id, player["start_param"])

            cur.execute(
                "SELECT * FROM players WHERE user_id = %s",
                (user_id,)
            )
            row = cur.fetchone()

            energy, updated_at = regenerate_energy(row, now)
            cur.execute("""
                UPDATE players
                SET energy = %s, energy_updated_at = %s
                WHERE user_id = %s
            """, (energy, updated_at, user_id))

            premium_mined = apply_premium_mining(db, user_id, now)
            cur.execute("SELECT * FROM players WHERE user_id = %s", (user_id,))
            row = cur.fetchone()

            referrals = referral_data(db, user_id)
            tasks = get_daily_tasks(db, user_id, now)
            level = int(row["level"])

            if level not in UPGRADES:
                raise RuntimeError("Invalid player level")

            response = {
                "user_id": user_id,
                "username": player["username"],
                "coins": int(row["coins"]),
                "energy": energy,
                "max_energy": MAX_ENERGY,
                "level": level,
                "tap_reward": UPGRADES[level]["tap"],
                "total_taps": int(row["total_taps"]),
                "total_earned": int(row["total_earned"]),
                "premium_active": bool(row["premium_active"]),
                "premium_started_at": row["premium_started_at"],
                "premium_mining_rate": PREMIUM_MINING_RATE if row["premium_active"] else 0,
                "premium_mined_now": int(premium_mined),
                "next_level_cost": (
                    UPGRADES[level + 1]["cost"] if level < 5 else None
                ),
                **referrals,
                "daily_tasks": tasks
            }

    return jsonify(response)


# ==========================================
# PREMIUM - LIFETIME PURCHASE AND AUTO MINING
# ==========================================

@app.route("/api/wallet/status", methods=["GET"])
def wallet_status():
    player = get_player()
    if not player:
        return error_response("Telegram verification failed", 401)
    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("SELECT wallet_address FROM players WHERE user_id = %s", (player["id"],))
            row = cur.fetchone()
    return jsonify({"success": True, "wallet_address": row["wallet_address"] if row else None,
                    "wallet_verified": bool(row and row["wallet_address"])})


@app.route("/api/wallet/challenge", methods=["POST"])
def wallet_challenge():
    player = get_player()
    if not player:
        return error_response("Telegram verification failed", 401)
    data = request.get_json(silent=True) or {}
    address = data.get("address", "")
    try:
        canonical = tron_b58encode(tron_b58decode(address))
    except (ValueError, TypeError):
        return error_response("عنوان محفظة TRON غير صالح")
    now = int(time.time())
    nonce = secrets.token_urlsafe(24)
    message = ("MASTER COIN wallet ownership verification\n"
               f"Telegram user ID: {player['id']}\n"
               f"TRON wallet: {canonical}\n"
               f"Nonce: {nonce}\n"
               f"Issued at: {now}\n"
               "This signature only links this wallet to your MASTER COIN account. It does not authorize a transfer.")
    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("""UPDATE wallet_challenges SET used_at = %s
                           WHERE user_id = %s AND used_at IS NULL""", (now, player["id"]))
            cur.execute("""INSERT INTO wallet_challenges
                           (nonce, user_id, wallet_address, message, created_at, expires_at)
                           VALUES (%s, %s, %s, %s, %s, %s)""",
                        (nonce, player["id"], canonical, message, now, now + 300))
    return jsonify({"success": True, "nonce": nonce, "message": message,
                    "expires_in": 300, "wallet_address": canonical})


@app.route("/api/wallet/verify", methods=["POST"])
def wallet_verify():
    player = get_player()
    if not player:
        return error_response("Telegram verification failed", 401)
    data = request.get_json(silent=True) or {}
    nonce = data.get("nonce", "")
    signature = data.get("signature", "")
    if not isinstance(nonce, str) or not isinstance(signature, str) or not nonce or not signature:
        return error_response("بيانات التوقيع غير مكتملة")
    now = int(time.time())
    # Consume the challenge before checking the signature; failed attempts cannot replay it.
    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("""SELECT wallet_address, message, expires_at, used_at
                           FROM wallet_challenges WHERE nonce = %s AND user_id = %s FOR UPDATE""",
                        (nonce, player["id"]))
            challenge = cur.fetchone()
            if not challenge:
                return error_response("طلب التوقيع غير موجود أو لا يخص حسابك", 404)
            if challenge["used_at"] is not None:
                return error_response("انتهت صلاحية طلب التوقيع أو تم استخدامه")
            cur.execute("UPDATE wallet_challenges SET used_at = %s WHERE nonce = %s", (now, nonce))
            message = challenge["message"]
            expected_address = challenge["wallet_address"]
            expired = now > int(challenge["expires_at"])
    if expired:
        return error_response("انتهت مهلة التوقيع. ابدأ ربط المحفظة من جديد.")
    recovered = verify_tron_message_signature(message, signature)
    if not recovered or recovered != expected_address:
        return error_response("فشل التحقق من التوقيع. تأكد من استخدام المحفظة نفسها.", 401)

    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("SELECT wallet_address FROM players WHERE user_id = %s FOR UPDATE", (player["id"],))
            row = cur.fetchone()
            if not row:
                return error_response("Player not registered", 404)
            cur.execute("""SELECT user_id FROM players
                           WHERE LOWER(wallet_address) = LOWER(%s) AND user_id <> %s LIMIT 1""",
                        (recovered, player["id"]))
            other = cur.fetchone()
            if other:
                return error_response("هذه المحفظة مرتبطة بحساب MASTER COIN آخر")
            if row["wallet_address"] and row["wallet_address"] != recovered:
                return error_response("يوجد عنوان محفظة مرتبط بحسابك بالفعل. تواصل مع الإدارة لتغييره.")
            cur.execute("UPDATE players SET wallet_address = %s WHERE user_id = %s",
                        (recovered, player["id"]))
    return jsonify({"success": True, "wallet_verified": True,
                    "wallet_address": recovered,
                    "message": "تم التحقق من ملكية المحفظة وربطها بحسابك بنجاح."})


@app.route("/api/premium/status", methods=["GET"])
def premium_status():
    player = get_player()
    if not player:
        return error_response("Telegram verification failed", 401)

    now = int(time.time())
    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("SELECT * FROM players WHERE user_id = %s FOR UPDATE", (player["id"],))
            row = cur.fetchone()
            if not row:
                return error_response("Player not registered", 404)

            mined = apply_premium_mining(db, player["id"], now)
            cur.execute("SELECT * FROM players WHERE user_id = %s", (player["id"],))
            row = cur.fetchone()

            cur.execute("""
                SELECT txid, amount_usdt, confirmed_at
                FROM premium_payments WHERE user_id = %s
                ORDER BY confirmed_at DESC LIMIT 1
            """, (player["id"],))
            payment = cur.fetchone()

    return jsonify({
        "success": True,
        "is_premium": bool(row["premium_active"]),
        "premium_started_at": row["premium_started_at"],
        "mining_rate_per_minute": PREMIUM_MINING_RATE if row["premium_active"] else 0,
        "daily_mining_estimate": PREMIUM_MINING_RATE * 60 * 24 if row["premium_active"] else 0,
        "coins": int(row["coins"]),
        "total_earned": int(row["total_earned"]),
        "mined_now": int(mined),
        "payment_wallet": PAYMENT_WALLET,
        "wallet_address": row["wallet_address"],
        "wallet_verified": bool(row["wallet_address"]),
        "price_usdt": PREMIUM_PRICE_USDT,
        "is_admin": player["id"] in ADMIN_TELEGRAM_IDS,
        "test_mode_enabled": bool(PREMIUM_TEST_MODE),
        "payment": ({
            "txid": payment["txid"],
            "amount_usdt": float(payment["amount_usdt"]),
            "confirmed_at": int(payment["confirmed_at"])
        } if payment else None)
    })


@app.route("/api/premium/test-activate", methods=["POST"])
def premium_test_activate():
    """Simulate Premium only for an authorized admin while explicit test mode is enabled."""
    player = get_player()
    if not player:
        return error_response("Telegram verification failed", 401)
    if not PREMIUM_TEST_MODE:
        return error_response("وضع الاختبار غير مفعّل على الخادم", 403)
    if player["id"] not in ADMIN_TELEGRAM_IDS:
        return error_response("هذه الميزة متاحة للمدير فقط", 403)

    now = int(time.time())
    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("SELECT premium_active, premium_test_mode FROM players WHERE user_id = %s FOR UPDATE", (player["id"],))
            current = cur.fetchone()
            if not current:
                return error_response("Player not registered", 404)
            cur.execute("SELECT 1 FROM premium_payments WHERE user_id = %s LIMIT 1", (player["id"],))
            if cur.fetchone():
                return error_response("هذا الحساب لديه Premium مدفوع ولا يمكن استبداله باختبار")
            if current["premium_active"]:
                return error_response("Premium مفعل بالفعل لهذا الحساب التجريبي")
            cur.execute("""
                UPDATE players
                SET premium_active = TRUE, premium_test_mode = TRUE,
                    premium_test_mined_total = 0,
                    premium_started_at = %s, premium_last_mined_at = %s
                WHERE user_id = %s
            """, (now, now, player["id"]))

    return jsonify({
        "success": True,
        "test_mode": True,
        "is_premium": True,
        "message": "تم تفعيل Premium تجريبياً لحساب المدير فقط. لم يتم تسجيل أي دفعة أو تحويل أموال.",
        "mining_rate_per_minute": PREMIUM_MINING_RATE,
        "daily_mining_estimate": PREMIUM_MINING_RATE * 60 * 24
    })


@app.route("/api/premium/test-reset", methods=["POST"])
def premium_test_reset():
    """Remove the test activation from the admin account; never available to players."""
    player = get_player()
    if not player:
        return error_response("Telegram verification failed", 401)
    if not PREMIUM_TEST_MODE:
        return error_response("وضع الاختبار غير مفعّل على الخادم", 403)
    if player["id"] not in ADMIN_TELEGRAM_IDS:
        return error_response("هذه الميزة متاحة للمدير فقط", 403)

    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("""
                UPDATE players
                SET coins = GREATEST(0, coins - premium_test_mined_total),
                    total_earned = GREATEST(0, total_earned - premium_test_mined_total),
                    premium_active = FALSE, premium_test_mode = FALSE,
                    premium_test_mined_total = 0,
                    premium_started_at = NULL, premium_last_mined_at = NULL
                WHERE user_id = %s AND premium_test_mode = TRUE
                  AND NOT EXISTS (SELECT 1 FROM premium_payments WHERE user_id = %s)
                RETURNING user_id
            """, (player["id"], player["id"]))
            reset_row = cur.fetchone()
            if not reset_row:
                return error_response("لا يوجد تفعيل تجريبي قابل للإلغاء. لم يتم تغيير أي Premium مدفوع.")
    return jsonify({"success": True, "test_mode": True, "is_premium": False, "message": "تم إلغاء التفعيل التجريبي فقط."})


@app.route("/api/premium/verify", methods=["POST"])
def premium_verify_payment():
    player = get_player()
    if not player:
        return error_response("Telegram verification failed", 401)

    data = request.get_json(silent=True) or {}
    txid = data.get("txid", "")
    if not isinstance(txid, str) or len(txid.strip()) != 64:
        return error_response("أدخل Transaction ID صحيحاً مكوّناً من 64 خانة")
    txid = txid.strip().lower()
    if any(ch not in "0123456789abcdef" for ch in txid):
        return error_response("صيغة Transaction ID غير صحيحة")

    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("SELECT premium_active, wallet_address FROM players WHERE user_id = %s", (player["id"],))
            current = cur.fetchone()
            if not current:
                return error_response("Player not registered", 404)
            if current["premium_active"]:
                return error_response("حسابك Premium مفعل بالفعل")
            if not current["wallet_address"]:
                return error_response("اربط محفظة TRON وتحقق من ملكيتها أولاً")
            linked_wallet = current["wallet_address"]
            cur.execute("SELECT user_id FROM premium_payments WHERE txid = %s", (txid,))
            if cur.fetchone():
                return error_response("تم استخدام عملية التحويل هذه مسبقاً")

    try:
        verified = verify_premium_usdt_transfer(txid)
    except RuntimeError as exc:
        app.logger.warning("Premium payment verification unavailable: %s", exc)
        return error_response(str(exc), 503)

    if not verified:
        return error_response(
            "لم نعثر على تحويل USDT TRC20 مؤكّد بقيمة 10 USDT إلى محفظة المشروع. تأكد من الشبكة والمبلغ وTransaction ID ثم أعد المحاولة.",
            400
        )
    if verified["from_address"] != linked_wallet:
        return error_response("مرسل التحويل لا يطابق المحفظة الموثّقة المرتبطة بحسابك.", 403)

    now = int(time.time())
    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("SELECT premium_active FROM players WHERE user_id = %s FOR UPDATE", (player["id"],))
            current = cur.fetchone()
            if not current:
                return error_response("Player not registered", 404)
            if current["premium_active"]:
                return error_response("حسابك Premium مفعل بالفعل")

            cur.execute("""
                INSERT INTO premium_payments (
                    user_id, txid, amount_usdt, from_address, to_address, created_at, confirmed_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (txid) DO NOTHING
                RETURNING id
            """, (player["id"], verified["txid"], verified["amount_usdt"],
                  verified["from_address"], verified["to_address"], now, now))
            payment = cur.fetchone()
            if not payment:
                return error_response("تم استخدام عملية التحويل هذه من قبل")

            cur.execute("""
                UPDATE players
                SET premium_active = TRUE,
                    premium_test_mode = FALSE,
                    premium_started_at = %s,
                    premium_last_mined_at = %s
                WHERE user_id = %s
            """, (now, now, player["id"]))

    return jsonify({
        "success": True,
        "is_premium": True,
        "message": "تم تفعيل MASTER COIN PREMIUM مدى الحياة بنجاح",
        "mining_rate_per_minute": PREMIUM_MINING_RATE,
        "daily_mining_estimate": PREMIUM_MINING_RATE * 60 * 24
    })


# ==========================================
# REFERRAL DETAILS
# ==========================================

@app.route("/api/referrals", methods=["GET"])
def referrals_info():
    player = get_player()
    if not player:
        return error_response("Telegram verification failed", 401)

    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute(
                "SELECT user_id FROM players WHERE user_id = %s",
                (player["id"],)
            )
            if not cur.fetchone():
                return error_response("Player not registered", 404)

            data = referral_data(db, player["id"])

    return jsonify({"success": True, **data})


# ==========================================
# INVITED PLAYERS LIST
# ==========================================

@app.route("/api/referral-list", methods=["GET"])
def referral_list():
    player = get_player()
    if not player:
        return error_response("Telegram verification failed", 401)

    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("""
                SELECT username, created_at
                FROM players
                WHERE referred_by = %s
                ORDER BY created_at DESC
            """, (player["id"],))
            rows = cur.fetchall()

    invited = []
    for row in rows:
        invited.append({
            "username": (
                "@" + row["username"]
                if row["username"] else "مستخدم تيليجرام"
            ),
            "joined_at": time.strftime(
                "%Y-%m-%d %H:%M",
                time.localtime(int(row["created_at"]))
            ),
            "reward": REFERRAL_REWARD
        })

    return jsonify({
        "success": True,
        "total": len(invited),
        "players": invited
    })


# ==========================================
# DAILY TASKS - GET STATUS
# ==========================================

@app.route("/api/tasks", methods=["GET"])
def tasks_info():
    player = get_player()
    if not player:
        return error_response("Telegram verification failed", 401)

    now = int(time.time())
    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("""
                SELECT user_id FROM players
                WHERE user_id = %s FOR UPDATE
            """, (player["id"],))
            if not cur.fetchone():
                return error_response("Player not registered", 404)

        tasks = get_daily_tasks(db, player["id"], now)

    return jsonify({
        "success": True,
        "tasks": tasks,
        "date": str(get_jordan_date(now))
    })


# ==========================================
# DAILY TASKS - PLAY TIME PING
# ==========================================

@app.route("/api/tasks/ping", methods=["POST"])
def tasks_ping():
    player = get_player()
    if not player:
        return error_response("Telegram verification failed", 401)

    now = int(time.time())
    user_id = player["id"]
    task_date = get_jordan_date(now)

    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("""
                SELECT user_id FROM players
                WHERE user_id = %s FOR UPDATE
            """, (user_id,))
            if not cur.fetchone():
                return error_response("Player not registered", 404)

            ensure_daily_tasks(db, user_id, now)

            cur.execute("""
                SELECT progress, last_ping_at
                FROM daily_tasks
                WHERE user_id = %s
                  AND task_date = %s
                  AND task_key = 'play_5_minutes'
                FOR UPDATE
            """, (user_id, task_date))
            row = cur.fetchone()

            previous_ping = row["last_ping_at"]
            progress = int(row["progress"])

            added = 0 if previous_ping is None else min(
                30, max(0, now - int(previous_ping))
            )
            new_progress = min(300, progress + added)

            cur.execute("""
                UPDATE daily_tasks
                SET progress = %s, last_ping_at = %s
                WHERE user_id = %s
                  AND task_date = %s
                  AND task_key = 'play_5_minutes'
            """, (new_progress, now, user_id, task_date))

    return jsonify({"success": True, "progress": new_progress, "target": 300})


# ==========================================
# DAILY TASKS - CLAIM REWARD
# ==========================================

@app.route("/api/tasks/claim", methods=["POST"])
def claim_task():
    player = get_player()
    if not player:
        return error_response("Telegram verification failed", 401)

    data = request.get_json(silent=True) or {}
    task_key = data.get("task_key")
    if task_key not in DAILY_TASKS:
        return error_response("Invalid task")

    now = int(time.time())
    user_id = player["id"]
    task_date = get_jordan_date(now)
    config = DAILY_TASKS[task_key]

    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("""
                SELECT user_id, coins FROM players
                WHERE user_id = %s FOR UPDATE
            """, (user_id,))
            player_row = cur.fetchone()
            if not player_row:
                return error_response("Player not registered", 404)

            ensure_daily_tasks(db, user_id, now)

            cur.execute("""
                SELECT progress, claimed
                FROM daily_tasks
                WHERE user_id = %s
                  AND task_date = %s
                  AND task_key = %s
                FOR UPDATE
            """, (user_id, task_date, task_key))
            task = cur.fetchone()

            if task["claimed"]:
                return error_response("Reward already claimed")
            if int(task["progress"]) < config["target"]:
                return error_response(
                    "Task not completed",
                    progress=int(task["progress"]),
                    target=config["target"]
                )

            cur.execute("""
                UPDATE daily_tasks SET claimed = TRUE
                WHERE user_id = %s
                  AND task_date = %s
                  AND task_key = %s
                  AND claimed = FALSE
            """, (user_id, task_date, task_key))
            if cur.rowcount != 1:
                return error_response("Reward already claimed")

            reward = config["reward"]
            cur.execute("""
                UPDATE players
                SET coins = coins + %s,
                    total_earned = total_earned + %s
                WHERE user_id = %s
                RETURNING coins
            """, (reward, reward, user_id))
            new_coins = int(cur.fetchone()["coins"])

    return jsonify({
        "success": True,
        "task_key": task_key,
        "reward": reward,
        "coins": new_coins
    })


# ==========================================
# BATCH TAP MINING
# ==========================================

def process_tap_batch(user_id, requested_count):
    now = int(time.time())
    task_date = get_jordan_date(now)

    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("""
                SELECT * FROM players
                WHERE user_id = %s FOR UPDATE
            """, (user_id,))
            row = cur.fetchone()

            if not row:
                return {"error": "Player not registered"}, 404

            ensure_daily_tasks(db, user_id, now)
            energy, updated_at = regenerate_energy(row, now)

            if energy <= 0:
                cur.execute("""
                    UPDATE players
                    SET energy = %s, energy_updated_at = %s
                    WHERE user_id = %s
                """, (energy, updated_at, user_id))
                return {
                    "error": "No energy",
                    "energy": energy,
                    "accepted_taps": 0
                }, 400

            level = int(row["level"])
            if level not in UPGRADES:
                raise RuntimeError("Invalid player level")

            accepted_taps = min(requested_count, energy)
            reward = UPGRADES[level]["tap"]
            earned = accepted_taps * reward
            new_energy = energy - accepted_taps
            new_coins = int(row["coins"]) + earned
            new_total_taps = int(row["total_taps"]) + accepted_taps
            new_total_earned = int(row["total_earned"]) + earned

            cur.execute("""
                UPDATE players
                SET coins = %s,
                    energy = %s,
                    energy_updated_at = %s,
                    total_taps = total_taps + %s,
                    total_earned = total_earned + %s
                WHERE user_id = %s
            """, (
                new_coins, new_energy, updated_at,
                accepted_taps, earned, user_id
            ))

            cur.execute("""
                UPDATE daily_tasks
                SET progress = LEAST(progress + %s, 100)
                WHERE user_id = %s
                  AND task_date = %s
                  AND task_key = 'tap_100'
            """, (accepted_taps, user_id, task_date))

    return {
        "success": True,
        "accepted_taps": accepted_taps,
        "requested_taps": requested_count,
        "earned": earned,
        "coins": new_coins,
        "energy": new_energy,
        "level": level,
        "tap_reward": reward,
        "total_taps": new_total_taps,
        "total_earned": new_total_earned
    }, 200


@app.route("/api/tap-batch", methods=["POST"])
def tap_batch():
    player = get_player()
    if not player:
        return error_response("Telegram verification failed", 401)

    data = request.get_json(silent=True) or {}
    count = data.get("count", 1)

    if isinstance(count, bool) or not isinstance(count, int):
        return error_response("Invalid tap count")
    if count < 1 or count > MAX_TAP_BATCH:
        return error_response("Tap count must be between 1 and 25")

    result, status = process_tap_batch(player["id"], count)
    return jsonify(result), status


# ==========================================
# LEGACY TAP ROUTE - BACKWARD COMPATIBILITY
# ==========================================

@app.route("/api/tap", methods=["POST"])
def tap():
    player = get_player()
    if not player:
        return error_response("Telegram verification failed", 401)

    result, status = process_tap_batch(player["id"], 1)
    return jsonify(result), status


# ==========================================
# FREE UPGRADE
# ==========================================

@app.route("/api/upgrade", methods=["POST"])
def upgrade():
    player = get_player()
    if not player:
        return error_response("Telegram verification failed", 401)

    user_id = player["id"]

    with connect_db() as db:
        with db.cursor() as cur:
            cur.execute("""
                SELECT * FROM players
                WHERE user_id = %s FOR UPDATE
            """, (user_id,))
            row = cur.fetchone()

            if not row:
                return error_response("Player not registered", 404)

            current_level = int(row["level"])
            if current_level >= 5:
                return error_response("You already have the maximum level")

            next_level = current_level + 1
            cost = UPGRADES[next_level]["cost"]
            current_coins = int(row["coins"])

            if current_coins < cost:
                return error_response(
                    "Not enough coins",
                    required=cost,
                    coins=current_coins
                )

            new_coins = current_coins - cost
            cur.execute("""
                UPDATE players
                SET level = %s, coins = %s
                WHERE user_id = %s
            """, (next_level, new_coins, user_id))

    return jsonify({
        "success": True,
        "level": next_level,
        "coins": new_coins,
        "tap_reward": UPGRADES[next_level]["tap"]
    })


# ==========================================
# UPGRADE INFORMATION
# ==========================================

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


# ==========================================
# START SERVER
# ==========================================

with app.app_context():
    init_db()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
