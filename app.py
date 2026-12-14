import os
import sqlite3
import time
from flask import Flask, request, jsonify, send_from_directory

app = Flask(__name__)
DB = "master_coin.db"

def connect():
    return sqlite3.connect(DB)

def setup():
    with connect() as db:
        db.execute("""
        CREATE TABLE IF NOT EXISTS players (
            user_id INTEGER PRIMARY KEY,
            username TEXT DEFAULT '',
            coins INTEGER DEFAULT 0,
            energy INTEGER DEFAULT 1000,
            last_seen INTEGER DEFAULT 0
        )
        """)

setup()

@app.route("/")
def home():
    return send_from_directory("static", "index.html")

@app.route("/health")
def health():
    return jsonify({"status": "MASTER COIN ONLINE"})

@app.route("/api/player", methods=["POST"])
def player():
    data = request.get_json(silent=True) or {}
    user_id = data.get("user_id")

    if not user_id:
        return jsonify({"error": "Missing user_id"}), 400

    with connect() as db:
        db.execute(
            "INSERT OR IGNORE INTO players(user_id, username) VALUES (?, ?)",
            (int(user_id), str(data.get("username", "")))
        )
        row = db.execute(
            "SELECT user_id, username, coins, energy FROM players WHERE user_id=?",
            (int(user_id),)
        ).fetchone()

    return jsonify({
        "user_id": row[0],
        "username": row[1],
        "coins": row[2],
        "energy": row[3]
    })

@app.route("/api/tap", methods=["POST"])
def tap():
    data = request.get_json(silent=True) or {}
    user_id = data.get("user_id")

    if not user_id:
        return jsonify({"error": "Missing user_id"}), 400

    with connect() as db:
        row = db.execute(
            "SELECT coins, energy FROM players WHERE user_id=?",
            (int(user_id),)
        ).fetchone()

        if not row:
            return jsonify({"error": "Player not found"}), 404

        coins, energy = row

        if energy <= 0:
            return jsonify({"error": "No energy"}), 400

        coins += 1
        energy -= 1

        db.execute(
            "UPDATE players SET coins=?, energy=?, last_seen=? WHERE user_id=?",
            (coins, energy, int(time.time()), int(user_id))
        )

    return jsonify({"coins": coins, "energy": energy})

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
