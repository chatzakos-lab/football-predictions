import json
import os
from datetime import datetime, timedelta
from pathlib import Path

from bot_utils import ATHENS, api_get, safe_text, send_telegram

FINISHED = {"FT", "AET", "PEN"}
IN_PLAY = {"1H", "HT", "2H", "ET", "BT", "P"}
STATUS_LABELS = {
    "NS": "Δεν έχει ξεκινήσει",
    "PST": "Αναβλήθηκε",
    "CANC": "Ακυρώθηκε",
    "SUSP": "Διακόπηκε",
    "INT": "Προσωρινή διακοπή",
    "ABD": "Διακόπηκε οριστικά",
    "AWD": "Κατακυρώθηκε",
    "WO": "Άνευ αγώνα",
}


def actual_result(home, away):
    return "1" if home > away else "2" if away > home else "X"


def evaluate(match, result):
    score = result.get("score") or {}
    fulltime = score.get("fulltime") or {}
    home, away = fulltime.get("home"), fulltime.get("away")
    if home is None or away is None:
        return match
    home, away = int(home), int(away)
    actual = actual_result(home, away)
    market = match.get("market")
    selection = match.get("selection")
    if market == "Over 1.5 Goals":
        correct = (home + away) >= 2
    elif market == "Double Chance":
        correct = actual in (selection or "")
    else:
        return match
    match.update({
        "status": "Finished",
        "home_goals": home,
        "away_goals": away,
        "actual_1x2": actual,
        "correct_pick": bool(correct),
        "graded_at": datetime.now(ATHENS).isoformat(),
    })
    match.pop("live_status", None)
    match.pop("live_elapsed", None)
    match.pop("live_score", None)
    return match


def history_key(item):
    return (
        str(item.get("fixture_id")),
        str(item.get("market") or item.get("prediction_1x2") or ""),
        str(item.get("selection") or item.get("short_tip") or ""),
    )


def main():
    if not os.getenv("API_FOOTBALL_KEY"):
        raise RuntimeError("Missing API_FOOTBALL_KEY GitHub Secret.")

    now = datetime.now(ATHENS)
    # GitHub cron is UTC. Two daily UTC triggers cover both Greece winter and
    # summer time; only the trigger that lands around 23:30 Athens proceeds.
    if os.getenv("GITHUB_EVENT_NAME") == "schedule":
        if now.hour != 23 or not 15 <= now.minute <= 55:
            print(f"Skipping non-matching DST schedule trigger at {now.isoformat()}.")
            return

    data_dir = Path(__file__).resolve().parent.parent / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    today = now.date()
    files = sorted(data_dir.glob("predictions_????-??-??.json"))

    history_file = data_dir / "history.json"
    if history_file.exists():
        try:
            history = json.loads(history_file.read_text(encoding="utf-8"))
            if not isinstance(history, dict):
                history = {}
        except (json.JSONDecodeError, OSError):
            history = {}
    else:
        history = {}
    history.setdefault("history_log", [])
    if not isinstance(history["history_log"], list):
        history["history_log"] = []

    # Preserve all legacy records. Never truncate the historical log.
    known = {history_key(item) for item in history["history_log"] if isinstance(item, dict)}

    # Revisit the last three calendar days so delayed final scores can be graded.
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        try:
            match_date = datetime.strptime(data.get("date", path.stem[-10:]), "%Y-%m-%d").date()
        except (TypeError, ValueError):
            continue
        if match_date < today - timedelta(days=3) or match_date > today:
            continue

        changed = False
        for match in data.get("matches", []):
            if match.get("status") == "Finished":
                continue
            fixture_id = match.get("fixture_id")
            if not fixture_id:
                continue

            result_rows = api_get("fixtures", {"id": fixture_id})
            if not result_rows:
                if match_date == today:
                    match["live_status"] = "Μη διαθέσιμη ενημέρωση"
                    changed = True
                continue

            fixture_result = result_rows[0]
            fixture = fixture_result.get("fixture") or {}
            status_data = fixture.get("status") or {}
            status = status_data.get("short") or "UNKNOWN"

            if status in FINISHED:
                graded = evaluate(match, fixture_result)
                if graded.get("status") == "Finished":
                    changed = True
                    key = history_key(graded)
                    if key not in known:
                        history["history_log"].append(graded.copy())
                        known.add(key)
            elif match_date == today:
                score = fixture_result.get("goals") or {}
                match["live_status"] = status
                match["live_elapsed"] = status_data.get("elapsed")
                match["live_score"] = {
                    "home": score.get("home"),
                    "away": score.get("away"),
                }
                changed = True

        if changed:
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    graded_items = [
        item for item in history["history_log"]
        if isinstance(item, dict)
        and item.get("market") in ("Over 1.5 Goals", "Double Chance")
        and "correct_pick" in item
    ]
    history["total_picks"] = len(graded_items)
    history["correct_picks"] = sum(1 for item in graded_items if item.get("correct_pick"))
    history["accuracy_percent"] = (
        round(100 * history["correct_picks"] / history["total_picks"], 2)
        if history["total_picks"] else 0
    )
    history["market_stats"] = {}
    for market in ("Over 1.5 Goals", "Double Chance"):
        items = [item for item in graded_items if item.get("market") == market]
        correct = sum(1 for item in items if item.get("correct_pick"))
        history["market_stats"][market] = {
            "total": len(items),
            "correct": correct,
            "accuracy_percent": round(100 * correct / len(items), 2) if items else 0,
        }
    history_file.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")

    # Send the complete daily scorecard at 23:30 Athens, even if some matches
    # have not kicked off or are still live.
    today_file = data_dir / f"predictions_{today.isoformat()}.json"
    if not today_file.exists():
        print(f"No predictions file found for {today.isoformat()}.")
        return
    try:
        today_data = json.loads(today_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        print(f"Could not read today's predictions: {exc}")
        return

    picks = today_data.get("matches") or []
    if not picks:
        send_telegram(
            f"📊 <b>FOOTBALL RESULTS — {today.isoformat()}</b>\n"
            "Δεν υπήρχαν επιλέξιμες προτάσεις σήμερα."
        )
        return

    total_odd = 1.0
    finished = []
    lines = [
        f"📊 <b>FOOTBALL RESULTS — {today.isoformat()}</b>",
        "🕦 <i>Ημερήσιος απολογισμός 23:30 ώρα Ελλάδας</i>",
        "",
    ]
    for index, match in enumerate(picks, 1):
        odd = match.get("odd")
        if isinstance(odd, (int, float)) and odd > 0:
            total_odd *= odd

        home = safe_text(match.get("home_team"))
        away = safe_text(match.get("away_team"))
        market = safe_text(match.get("market"))
        selection = safe_text(match.get("selection"))
        if match.get("status") == "Finished" and "correct_pick" in match:
            correct = bool(match["correct_pick"])
            mark = "✅" if correct else "❌"
            status_text = (
                f"{match.get('home_goals')}-{match.get('away_goals')} "
                f"| {'ΣΩΣΤΗ' if correct else 'ΛΑΘΟΣ'}"
            )
            finished.append(match)
        else:
            live_status = match.get("live_status") or "UNKNOWN"
            live_score = match.get("live_score") or {}
            score_text = ""
            if live_score.get("home") is not None and live_score.get("away") is not None:
                score_text = f" {live_score['home']}-{live_score['away']}"
            elapsed = match.get("live_elapsed")
            if live_status in IN_PLAY:
                minute = f" {elapsed}'" if elapsed is not None else ""
                status_text = f"🔴 Σε εξέλιξη{minute}{score_text}"
            elif live_status == "NS":
                status_text = "⏳ Δεν έχει ξεκινήσει"
            elif live_status in STATUS_LABELS:
                status_text = STATUS_LABELS[live_status]
            elif live_status == "Μη διαθέσιμη ενημέρωση":
                status_text = "ℹ️ Δεν ήταν διαθέσιμη ενημέρωση"
            else:
                status_text = f"ℹ️ {safe_text(live_status)}{score_text}"
            mark = "⏳"

        lines.extend([
            f"{mark} <b>{index}. {home} – {away}</b>",
            f"🎯 {market}: {selection} @ {odd:.2f}" if isinstance(odd, (int, float)) else f"🎯 {market}: {selection}",
            f"📌 {status_text}",
            "",
        ])

    wins = sum(1 for item in finished if item.get("correct_pick"))
    losses = len(finished) - wins
    lines.extend([
        f"📋 Ολοκληρωμένες: {len(finished)}/{len(picks)} | Σωστές: {wins} | Λάθος: {losses}",
        f"🔢 <b>Συνολική απόδοση δελτίου: {total_odd:.2f}</b>",
        f"📈 Ιστορική επιτυχία: {history['accuracy_percent']:.1f}% "
        f"({history['correct_picks']}/{history['total_picks']})",
    ])
    sent = send_telegram("\n".join(lines))
    print(
        f"Daily scorecard sent: {sent}; finished={len(finished)}/{len(picks)}; "
        f"correct={wins}; incorrect={losses}."
    )


if __name__ == "__main__":
    main()
