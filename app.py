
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
