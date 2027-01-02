import json
import os
import shutil
from datetime import datetime
from pathlib import Path

from bot_utils import (
    ATHENS, api_get, estimate_expected_goals, form_strength, get_best_odds,
    poisson_over_15, probability, safe_text, send_telegram,
)

MIN_PROBABILITY = 0.62
MIN_ODDS = 1.15
MAX_ODDS = 2.50
MAX_FIXTURES_TO_ANALYZE = 20



# Competition tiers are intentionally based on fixture metadata already returned
# by the daily fixtures request. No extra API calls or hard-coded league IDs.
TOP_COMPETITIONS = (
    "uefa champions league", "uefa europa league", "uefa conference league",
    "premier league", "la liga", "laliga", "serie a", "bundesliga", "ligue 1",
    "eredivisie", "primeira liga",
)
SECOND_TIER_COMPETITIONS = (
    "championship", "segunda division", "2. bundesliga", "serie b",
    "ligue 2", "segunda liga", "super league 1", "scottish premiership",
    "super lig", "pro league",
)


def competition_priority(fixture):
    """Return a modest competition-priority tier from API fixture metadata."""
    league = fixture.get("league") or {}
    name = str(league.get("name") or "").strip().lower()
    country = str(league.get("country") or "").strip().lower()
    if any(token in name for token in TOP_COMPETITIONS):
        return 3
    if any(token in name for token in SECOND_TIER_COMPETITIONS):
        return 2
    # Other first divisions from well-covered European football countries
    # receive a middle tier, while all remaining competitions stay eligible.
    if country in {
        "england", "spain", "italy", "germany", "france", "netherlands",
        "portugal", "greece", "scotland", "turkey", "belgium", "austria",
        "switzerland", "denmark", "sweden", "norway",
    }:
        return 2
    return 1


def _fixture_datetime(fixture):
    value = (fixture.get("fixture") or {}).get("date") or ""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=ATHENS)
    except (TypeError, ValueError):
        return datetime.max.replace(tzinfo=ATHENS)


def select_fixtures(fixtures, limit=MAX_FIXTURES_TO_ANALYZE):
    """Choose a balanced daily shortlist using only fields in the fixtures response.

    The greedy ranking favours stronger competitions, then rewards league and
    kickoff-window diversity. It initially limits each league to three matches;
    if that would leave the shortlist short, it fills from the remaining pool.
    """
    if limit <= 0 or not fixtures:
        return []

    remaining = list(fixtures)
    selected = []
    league_counts = {}
    window_counts = {}
    league_cap = 3

    def league_key(fixture):
        league = fixture.get("league") or {}
        return (
            str(league.get("country") or "Unknown").strip().lower(),
            str(league.get("name") or "Unknown").strip().lower(),
        )

    def window_key(fixture):
        hour = _fixture_datetime(fixture).astimezone(ATHENS).hour
        return hour // 4  # six four-hour kick-off windows

    def rank(fixture):
        key = league_key(fixture)
        window = window_key(fixture)
        tier = competition_priority(fixture)
        # Diversity bonuses prevent a single busy league or kick-off period
        # from crowding out the rest of the day's schedule.
        league_bonus = 3.0 if league_counts.get(key, 0) == 0 else -1.5 * league_counts.get(key, 0)
        window_bonus = 2.0 if window_counts.get(window, 0) == 0 else -0.5 * window_counts.get(window, 0)
        kickoff = _fixture_datetime(fixture)
        fixture_id = (fixture.get("fixture") or {}).get("id") or 0
        return (tier * 10 + league_bonus + window_bonus, -kickoff.timestamp() if kickoff != datetime.max.replace(tzinfo=ATHENS) else 0, -int(fixture_id))

    # First pass: cap each competition at three to encourage variety.
    while remaining and len(selected) < limit:
        eligible = [f for f in remaining if league_counts.get(league_key(f), 0) < league_cap]
        if not eligible:
            break
        chosen = max(eligible, key=rank)
        remaining.remove(chosen)
        selected.append(chosen)
        key = league_key(chosen)
        window = window_key(chosen)
        league_counts[key] = league_counts.get(key, 0) + 1
        window_counts[window] = window_counts.get(window, 0) + 1

    # Second pass: if the slate is concentrated in fewer leagues, still use
    # the full analysis capacity rather than silently analysing fewer matches.
    while remaining and len(selected) < limit:
        chosen = max(remaining, key=rank)
        remaining.remove(chosen)
        selected.append(chosen)
        key = league_key(chosen)
        window = window_key(chosen)
        league_counts[key] = league_counts.get(key, 0) + 1
        window_counts[window] = window_counts.get(window, 0) + 1

    return sorted(selected, key=_fixture_datetime)


def candidate_score(prob, odd, form_signal):
    implied = 1 / odd
    edge = prob - implied
    confidence = 0.85 * prob + 0.15 * form_signal
    ranking = confidence + max(-0.10, min(0.10, edge)) * 0.35
    return confidence, edge, ranking


def make_candidates(fixture, pred_data, odds_data, diagnostics=None):
    """Build qualifying picks and optionally record why market candidates fail."""
    if diagnostics is None:
        diagnostics = {}

    def count(reason):
        diagnostics[reason] = diagnostics.get(reason, 0) + 1
    predictions = pred_data.get("predictions") or {}
    percent = predictions.get("percent") or {}
    home_p = probability(percent.get("home"))
    draw_p = probability(percent.get("draw"))
    away_p = probability(percent.get("away"))

    home_form, home_form_text = form_strength(pred_data, "home")
    away_form, away_form_text = form_strength(pred_data, "away")
    combined_form = (home_form + away_form) / 2

    home_name = fixture["teams"]["home"]["name"]
    away_name = fixture["teams"]["away"]["name"]
    fixture_id = fixture["fixture"]["id"]
    kickoff = fixture["fixture"]["date"]
    league = fixture["league"]["name"]
    candidates = []

    # Use last-five goals scored/conceded averages. The API's goals.home/away
    # prediction fields are goal-line strings, not expected-goal means.
    expected = estimate_expected_goals(pred_data)
    over_odds = get_best_odds(odds_data, "over15")
    if not expected:
        count("over15_missing_expected_goals")
    if not over_odds:
        count("over15_missing_odds")
    if expected and over_odds:
        over_probability = poisson_over_15(expected["home"], expected["away"])
        if over_probability is None:
            count("over15_probability_unavailable")
        elif over_probability < MIN_PROBABILITY:
            count("over15_below_probability_threshold")
        elif not MIN_ODDS <= over_odds["odd"] <= MAX_ODDS:
            count("over15_odds_out_of_range")
        else:
            count("over15_qualified")
            confidence, edge, ranking = candidate_score(
                over_probability, over_odds["odd"], combined_form
            )
            candidates.append({
                    "fixture_id": fixture_id, "date": kickoff, "league": league,
                    "home_team": home_name, "away_team": away_name,
                    "market": "Over 1.5 Goals", "selection": "Over 1.5",
                    "odd": over_odds["odd"], "bookmaker": over_odds["bookmaker"],
                    "estimated_probability": round(over_probability, 4),
                    "implied_probability": round(1 / over_odds["odd"], 4),
                    "value_edge": round(edge, 4), "confidence_score": round(confidence, 4),
                    "_ranking": ranking, "expected_goals": expected,
                    "form": {"home": home_form_text, "away": away_form_text},
                    "status": "Pending",
                    "probability_method": "Poisson estimate from API-Football last-five goals for/against averages",
                })

    # Score each of the three Double Chance selections independently.
    if None in (home_p, draw_p, away_p):
        count("double_chance_missing_1x2_probabilities")
    else:
        dc_probabilities = {
            "1X": home_p + draw_p,
            "X2": draw_p + away_p,
            "12": home_p + away_p,
        }
        dc_odds = get_best_odds(odds_data, "double_chance")
        if not dc_odds:
            count("double_chance_missing_odds")
        for selection, odd_data in dc_odds.items():
            dc_probability = min(1.0, dc_probabilities[selection])
            confidence, edge, ranking = candidate_score(
                dc_probability, odd_data["odd"], combined_form
            )
            if dc_probability < MIN_PROBABILITY:
                count("double_chance_below_probability_threshold")
                continue
            if not MIN_ODDS <= odd_data["odd"] <= MAX_ODDS:
                count("double_chance_odds_out_of_range")
                continue
            count("double_chance_qualified")
            candidates.append({
                    "fixture_id": fixture_id, "date": kickoff, "league": league,
                    "home_team": home_name, "away_team": away_name,
                    "market": "Double Chance", "selection": selection,
                    "odd": odd_data["odd"], "bookmaker": odd_data["bookmaker"],
                    "estimated_probability": round(dc_probability, 4),
                    "implied_probability": round(1 / odd_data["odd"], 4),
                    "value_edge": round(edge, 4), "confidence_score": round(confidence, 4),
                    "_ranking": ranking,
                    "probabilities_1x2": {"home": home_p, "draw": draw_p, "away": away_p},
                    "form": {"home": home_form_text, "away": away_form_text},
                    "status": "Pending",
                    "probability_method": "API-Football 1X2 percentages summed for Double Chance",
                })
    return candidates


def format_message(date_str, picks):
    lines = [f"⚽ <b>FOOTBALL DAILY TIPS — {safe_text(date_str)}</b>",
             "<i>Top επιλογές από Over 1.5 και Double Chance</i>", ""]
    total = 1.0
    for index, pick in enumerate(picks, 1):
        total *= pick["odd"]
        kickoff = datetime.fromisoformat(
            pick["date"].replace("Z", "+00:00")
        ).astimezone(ATHENS).strftime("%H:%M")
        lines.extend([
            f"<b>{index}. {safe_text(pick['home_team'])} – {safe_text(pick['away_team'])}</b>",
            f"🏆 {safe_text(pick['league'])} | 🕒 {kickoff}",
            f"🎯 {safe_text(pick['market'])}: <b>{safe_text(pick['selection'])}</b> @ {pick['odd']:.2f}",
            f"📊 Εκτίμηση: {pick['estimated_probability'] * 100:.1f}% | Απόδοση: {safe_text(pick['bookmaker'])}",
            f"📈 Διαφορά από implied probability: {pick['value_edge'] * 100:+.1f}%",
            f"🧠 Φόρμα: {safe_text(pick['form']['home'])} / {safe_text(pick['form']['away'])}",
            "",
        ])
    lines.extend([
        f"🔢 <b>Συνολική απόδοση {len(picks)} επιλογών: {total:.2f}</b>",
        "<i>Οι πιθανότητες είναι εκτιμήσεις μοντέλου, όχι εγγυήσεις. Οι αποδόσεις αφορούν μόνο τους bookmakers που επιστρέφει το API και μπορεί να αλλάξουν.</i>",
    ])
    return "\n".join(lines)


def main():
    if not os.getenv("API_FOOTBALL_KEY"):
        raise RuntimeError("Missing API_FOOTBALL_KEY GitHub Secret.")
    now = datetime.now(ATHENS)
    date_str = now.strftime("%Y-%m-%d")
    fixtures = api_get("fixtures", {"date": date_str, "timezone": "Europe/Athens"})
    # API status can occasionally be stale. Require both NS status and a kickoff
    # strictly later than the current Athens time before considering a fixture.
    future_fixtures = []
    for fixture in fixtures:
        if fixture.get("fixture", {}).get("status", {}).get("short") != "NS":
            continue
        kickoff_text = fixture.get("fixture", {}).get("date")
        try:
            kickoff = datetime.fromisoformat(kickoff_text.replace("Z", "+00:00"))
            if kickoff.tzinfo is None:
                kickoff = kickoff.replace(tzinfo=ATHENS)
        except (TypeError, ValueError):
            continue
        if kickoff > now:
            future_fixtures.append(fixture)
    fixtures = select_fixtures(future_fixtures, MAX_FIXTURES_TO_ANALYZE)
    print(
        "Fixture shortlist: "
        + ", ".join(
            f"{(f.get('league') or {}).get('name', 'Unknown')} — "
            f"{(f.get('teams') or {}).get('home', {}).get('name', '?')} vs "
            f"{(f.get('teams') or {}).get('away', {}).get('name', '?')}"
            for f in fixtures
        )
    )

    all_candidates = []
    analyzed = 0
    diagnostics = {}
    for fixture in fixtures:
        fixture_id = fixture.get("fixture", {}).get("id")
        if not fixture_id:
            continue
        pred = api_get("predictions", {"fixture": fixture_id})
        odds = api_get("odds", {"fixture": fixture_id})
        analyzed += 1
        if not pred:
            diagnostics["fixtures_missing_prediction_data"] = diagnostics.get("fixtures_missing_prediction_data", 0) + 1
        if not odds:
            diagnostics["fixtures_missing_odds_data"] = diagnostics.get("fixtures_missing_odds_data", 0) + 1
        if not pred or not odds:
            continue
        all_candidates.extend(make_candidates(fixture, pred[0], odds, diagnostics))

    # One selection per match; no forced quota between the two markets.
    best_per_fixture = {}
    for item in all_candidates:
        key = item["fixture_id"]
        if key not in best_per_fixture or item["_ranking"] > best_per_fixture[key]["_ranking"]:
            best_per_fixture[key] = item
    picks = sorted(best_per_fixture.values(), key=lambda x: x["_ranking"], reverse=True)[:5]
    for pick in picks:
        pick.pop("_ranking", None)

    data = {
        "date": date_str,
        "generated_at": now.isoformat(),
        "analysis_method": (
            "Over 1.5: Poisson estimate from API-Football last-five goals for/against; "
            "Double Chance: API-Football 1X2 percentages; recent form as a modest ranking signal"
        ),
        "analyzed_fixtures": analyzed,
        "shortlisted_fixtures": len(fixtures),
        "available_future_fixtures": len(future_fixtures),
        "selection_diagnostics": diagnostics,
        "matches": picks,
    }
    data_dir = Path(__file__).resolve().parent.parent / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    daily_file = data_dir / f"predictions_{date_str}.json"
    daily_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    shutil.copyfile(daily_file, data_dir / "predictions_today.json")
    shutil.copyfile(daily_file, data_dir / "predictions.json")

    # Dry-run mode is used for controlled live-data tests. It never contacts Telegram.
    if os.getenv("BOT_DRY_RUN", "").lower() in ("1", "true", "yes"):
        print("DRY RUN: Telegram sending is disabled.")
        print(f"Analyzed fixtures: {analyzed}")
        print(f"Qualifying picks: {len(picks)}")
        print(f"Selection diagnostics: {json.dumps(diagnostics, ensure_ascii=False, sort_keys=True)}")
        if picks:
            print(format_message(date_str, picks))
        else:
            print("No qualifying picks; no artificial selections were added.")
    elif picks:
        sent = send_telegram(format_message(date_str, picks))
        print(f"Saved {len(picks)} picks from {analyzed} analyzed fixtures. Diagnostics: {json.dumps(diagnostics, ensure_ascii=False, sort_keys=True)}. Telegram sent: {sent}")
    else:
        sent = send_telegram(
            f"⚽ <b>FOOTBALL DAILY TIPS — {safe_text(date_str)}</b>\n"
            f"Δεν βρέθηκαν κατάλληλες επιλογές από {analyzed} αναλυμένους αγώνες. "
            "Δεν συμπληρώνουμε τεχνητά την πεντάδα."
        )
        print(f"No qualifying picks. Analyzed {analyzed} fixtures. Diagnostics: {json.dumps(diagnostics, ensure_ascii=False, sort_keys=True)}. Telegram sent: {sent}")


if __name__ == "__main__":
    main()
