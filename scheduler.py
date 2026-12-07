"""
UKP Kickball Scheduler
Runs daily at 10am Eastern:
  Monday:    Post game event + announcement to GroupMe
  Tuesday:   Remind non-responders
  Wednesday: Remind non-responders again
  Thursday:  (Future: auto-build roster from schedule import)
"""
import sys
import sqlite3
import os
import time
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import groupme as gm
import teams
import requests as http_requests

# Force unbuffered stdout so print() output appears in Docker logs immediately
sys.stdout.reconfigure(line_buffering=True)
sys.stderr.reconfigure(line_buffering=True)

TZ = ZoneInfo('America/New_York')
TARGET_HOUR = 10  # 10am Eastern

if os.path.exists("/app"):
    DB_NAME = "/app/data/kickball_roster.db"
else:
    DB_NAME = "data/kickball_roster.db"


def get_db():
    conn = sqlite3.connect(DB_NAME, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def get_setting(key, default=None):
    conn = get_db()
    c = conn.cursor()
    c.execute('SELECT value FROM settings WHERE key = ?', (key,))
    row = c.fetchone()
    conn.close()
    return row['value'] if row else default


def set_setting(key, value):
    conn = get_db()
    c = conn.cursor()
    c.execute('INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)', (key, value))
    conn.commit()
    conn.close()


def ensure_next_game_exists(team_id):
    """Create this week's game for a team from its stored schedule if it doesn't exist yet."""
    schedule_json = teams.get_setting('schedule', None, team_id)
    team_name = teams.get_team(team_id)['name']
    if not schedule_json:
        return
    schedule = json.loads(schedule_json)
    today = datetime.now(TZ)
    week_end = (today + timedelta(days=7)).strftime('%Y-%m-%d')
    today_str = today.strftime('%Y-%m-%d')
    conn = get_db()
    c = conn.cursor()
    for entry in schedule:
        game_date = entry['date']
        if game_date < today_str or game_date > week_end:
            continue
        # Check if this game already exists
        c.execute('SELECT id FROM games WHERE game_date = ? AND team_id = ?', (game_date, team_id))
        if c.fetchone():
            continue
        # Create it
        c.execute('INSERT INTO games (game_date, team_name, opponent_name, game_time, team_id) VALUES (?, ?, ?, ?, ?)',
                  (game_date, team_name, entry.get('opponent'), entry.get('time'), team_id))
        conn.commit()
        print(f'[{team_name}] Created game: {game_date} vs {entry.get("opponent")} at {entry.get("time")}')
        break
    conn.close()


def find_next_game(team_id):
    """Find this week's game that hasn't been posted to GroupMe yet.
    Only looks at games within the next 7 days to avoid posting early.
    """
    conn = get_db()
    c = conn.cursor()
    today = datetime.now(TZ).strftime('%Y-%m-%d')
    week_end = (datetime.now(TZ) + timedelta(days=7)).strftime('%Y-%m-%d')
    c.execute('''
        SELECT g.id, g.game_date, g.opponent_name, g.game_time 
        FROM games g
        WHERE g.game_date >= ? AND g.game_date <= ? AND g.team_id = ?
        AND g.id NOT IN (SELECT game_id FROM groupme_events WHERE event_type = 'event')
        ORDER BY g.game_date ASC
        LIMIT 1
    ''', (today, week_end, team_id))
    game = c.fetchone()
    conn.close()
    return game


def find_current_week_game(team_id):
    """Find the game for this week that has already been posted."""
    conn = get_db()
    c = conn.cursor()
    today = datetime.now(TZ)
    # Look for games within the next 7 days that have been posted
    week_end = (today + timedelta(days=7)).strftime('%Y-%m-%d')
    today_str = today.strftime('%Y-%m-%d')
    c.execute('''
        SELECT ge.game_id, ge.groupme_event_id, g.game_date, g.opponent_name
        FROM groupme_events ge
        JOIN games g ON g.id = ge.game_id
        WHERE ge.event_type = 'event'
        AND g.game_date >= ? AND g.game_date <= ? AND g.team_id = ?
        ORDER BY g.game_date ASC
        LIMIT 1
    ''', (today_str, week_end, team_id))
    row = c.fetchone()
    conn.close()
    return row


def already_reminded_today(game_id):
    """Check if we already sent a reminder for this game today."""
    conn = get_db()
    c = conn.cursor()
    today_str = datetime.now(TZ).strftime('%Y-%m-%d')
    c.execute('''
        SELECT id FROM groupme_events 
        WHERE game_id = ? AND event_type = 'reminder' AND date(posted_at) = ?
    ''', (game_id, today_str))
    exists = c.fetchone() is not None
    conn.close()
    return exists


def get_players_in(game_id):
    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT player_name FROM game_player_status WHERE game_id = ? AND status = 'IN'", (game_id,))
    players = [row['player_name'] for row in c.fetchall()]
    conn.close()
    return players


def get_game_day_forecast(game_date, game_time=None):
    """Fetch weather forecast for game day. Returns a one-line string or None."""
    weather_key = get_setting('weather_api_key')
    if not weather_key:
        return None
    try:
        resp = http_requests.get('https://api.openweathermap.org/data/2.5/forecast', params={
            'q': 'Sandy Springs,GA,US',
            'appid': weather_key,
            'units': 'imperial',
        }, timeout=5)
        resp.raise_for_status()
        forecasts = resp.json().get('list', [])
        # Target game time (default 7pm)
        gd = datetime.strptime(game_date, '%Y-%m-%d')
        target_hour = 19
        if game_time and 'PM' in game_time.upper():
            h = int(game_time.split(':')[0])
            if h != 12:
                target_hour = h + 12
        target = gd.replace(hour=target_hour)
        best = None
        for fc in forecasts:
            fc_dt = datetime.strptime(fc['dt_txt'], '%Y-%m-%d %H:%M:%S')
            if best is None or abs((fc_dt - target).total_seconds()) < abs((best[0] - target).total_seconds()):
                best = (fc_dt, fc)
        if best:
            fc = best[1]
            temp = round(fc['main']['temp'])
            desc = fc['weather'][0]['description']
            pop = round(fc.get('pop', 0) * 100)
            return f'Forecast: {temp}F, {desc}, {pop}% chance of rain'
    except Exception as e:
        print(f'Weather fetch failed: {e}')
    return None


def monday_post(team_id):
    """Post game event + announcement for a team's next unposted game."""
    # Ensure the next game exists in the DB from the stored schedule
    ensure_next_game_exists(team_id)

    token = get_setting('groupme_access_token')
    main = teams.main_group(team_id)
    group_id = main and main['groupId']
    if not token or not group_id:
        print('GroupMe not configured, skipping')
        return

    game = find_next_game(team_id)
    if not game:
        print('No unposted upcoming games')
        return

    game_id = game['id']
    game_date = game['game_date']
    opponent = game['opponent_name']
    game_time = game['game_time']
    main_roster = teams.roster_names(team_id)
    gm_map = teams.gm_map(team_id)
    weather = get_game_day_forecast(game_date, game_time)

    results = {}
    gm_event_id = None

    # Create calendar event
    try:
        import re as _re
        hour, minute = 19, 0
        if game_time:
            m = _re.match(r'(\d+):(\d+)\s*(AM|PM)', game_time, _re.IGNORECASE)
            if m:
                hour = int(m.group(1))
                minute = int(m.group(2))
                if m.group(3).upper() == 'PM' and hour != 12:
                    hour += 12
        start_at = f'{game_date}T{hour:02d}:{minute:02d}:00-04:00'
        end_at = f'{game_date}T{hour+1:02d}:{minute:02d}:00-04:00'

        # Game number from schedule
        schedule_json = teams.get_setting('schedule', None, team_id)
        game_num = ''
        if schedule_json:
            schedule = json.loads(schedule_json)
            for i, entry in enumerate(schedule):
                if entry['date'] == game_date:
                    game_num = f'Game {i+1} - '
                    break

        event_name = f'{game_num}{opponent}' if opponent else 'Kickball Game'
        event_resp = gm.create_event(token, group_id, event_name, start_at=start_at, end_at=end_at)
        resp_data = event_resp.get('response', {})
        if isinstance(resp_data, dict):
            gm_event_id = resp_data.get('event', {}).get('event_id') or resp_data.get('event_id')
        results['event'] = 'created'
    except Exception as e:
        results['event'] = f'failed: {e}'

    # Post message with @mentions
    try:
        text, mentions = gm.build_game_message(game_date, opponent, main_roster, gm_map, game_time=game_time, weather_line=weather)
        gm.post_message(token, group_id, text, mentions)
        results['message'] = 'sent'
    except Exception as e:
        results['message'] = f'failed: {e}'

    # Track it
    conn = get_db()
    c = conn.cursor()
    c.execute('INSERT INTO groupme_events (game_id, event_type, groupme_event_id, groupme_response) VALUES (?, ?, ?, ?)',
              (game_id, 'event', gm_event_id, json.dumps(results)))
    conn.commit()
    conn.close()

    print(f'Monday post for game {game_id} ({game_date}): {results}')

    # Auto-resume reminders for the new week
    if teams.get_setting('reminders_paused', None, team_id) == '1':
        teams.set_setting('reminders_paused', '0', team_id)
        print('Auto-resumed reminders for new game week')


def reminder_post(team_id):
    """Tag a team's members who haven't responded to the current week's event."""
    if teams.get_setting('reminders_paused', None, team_id) == '1':
        print('Reminders are paused, skipping')
        return

    token = get_setting('groupme_access_token')
    main = teams.main_group(team_id)
    group_id = main and main['groupId']
    if not token or not group_id:
        print('GroupMe not configured, skipping')
        return

    game_row = find_current_week_game(team_id)
    if not game_row:
        print('No posted game this week to remind about')
        return

    game_id = game_row['game_id']
    gm_event_id = game_row['groupme_event_id']

    if already_reminded_today(game_id):
        print(f'Already reminded today for game {game_id}')
        return

    # Team roster only (no subs — they aren't in the group and can't respond)
    roster_rows = teams.roster(team_id, groupme_only=True, reminders_only=True)
    id_to_player = {str(row['groupme_user_id']): row['player_name'] for row in roster_rows}
    gm_map = {row['player_name']: str(row['groupme_user_id']) for row in roster_rows}

    # Get categorized responses
    responses = None
    if gm_event_id:
        responses = gm.get_event_respondents(token, group_id, gm_event_id)

    if responses is None:
        print(f'ERROR: Could not fetch event responses for game {game_id}, skipping reminder to avoid tagging everyone')
        return

    # Definitive = going or not_going. Tag everyone else (maybe + no response).
    definitive = responses['going'] | responses['not_going']
    non_responders = [name for uid, name in id_to_player.items() if uid not in definitive]

    if not non_responders:
        print('Everyone has responded!')
        return

    # Post reminder
    try:
        # Build event link
        event_url = None
        if gm_event_id:
            share_token = teams.get_setting('groupme_share_token', '', team_id)
            if share_token:
                event_url = f'https://groupme.com/join_event/{group_id}/{gm_event_id}/{share_token}'
        text, mentions = gm.build_reminder_message(non_responders, gm_map, event_url=event_url)
        gm.post_message(token, group_id, text, mentions)
        print(f'Reminder sent, tagged {len(non_responders)} non-responders')
    except Exception as e:
        print(f'Reminder failed: {e}')

    # Track it
    conn = get_db()
    c = conn.cursor()
    c.execute('INSERT INTO groupme_events (game_id, event_type, groupme_response) VALUES (?, ?, ?)',
              (game_id, 'reminder', json.dumps({'tagged': non_responders})))
    conn.commit()
    conn.close()


def seconds_until_next_10am():
    """Calculate seconds until the next 10am Eastern."""
    now = datetime.now(TZ)
    target = now.replace(hour=TARGET_HOUR, minute=0, second=0, microsecond=0)
    if now >= target:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def run_day(day, now=None):
    """Run the day's job for every team, isolating failures per team."""
    now = now or datetime.now(TZ)
    if day == 3:  # Thursday
        print('Thursday: roster auto-build not yet implemented (waiting on schedule import)')
        return
    if day not in (0, 1, 2):
        print(f'{now.strftime("%A")}: no scheduled action')
        return
    for team in teams.list_teams():
        print(f'--- {team["name"]} ---')
        try:
            if day == 0:  # Monday
                monday_post(team['id'])
            else:  # Tuesday, Wednesday
                reminder_post(team['id'])
        except Exception as e:
            print(f'Scheduler error for {team["name"]}: {e}')


def main():
    teams.migrate()
    print('UKP Scheduler started')
    while True:
        wait = seconds_until_next_10am()
        print(f'Sleeping {wait/3600:.1f} hours until next 10am Eastern...')
        time.sleep(wait)

        now = datetime.now(TZ)
        day = now.weekday()  # 0=Mon, 1=Tue, 2=Wed, 3=Thu
        print(f'Woke up: {now.strftime("%A %Y-%m-%d %H:%M %Z")}')

        run_day(day, now)

        # Sleep 1 hour to avoid re-triggering at 10am
        time.sleep(3600)


if __name__ == '__main__':
    main()
