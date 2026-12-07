"""
UKP Kickball - multi-team support.

Shared by app.py, chatbot.py and scheduler.py:
  - teams / groupme_groups / team_groups / team_roster tables + one-time migration
  - team-scoped settings (stored as 'team:<id>:<key>' in the settings table)
  - team roster, GroupMe main/sub group lookups
"""
import fcntl
import os
import shutil
import sqlite3
from datetime import datetime

if os.path.exists("/app"):
    DB_NAME = "/app/data/kickball_roster.db"
else:
    DB_NAME = "data/kickball_roster.db"

PRIMARY_TEAM_NAME = 'Unsolicited Kick Pics'

# Settings that belong to a team. Everything else (access token, weather key) is global.
TEAM_SETTING_KEYS = {
    'schedule', 'reminders_paused', 'chatbot_enabled', 'default_game_time',
    'park_name', 'park_address', 'groupme_share_token',
}

# Legacy global keys copied into the primary team during migration
LEGACY_TEAM_KEYS = {
    'fall_26_schedule': 'schedule',
    'reminders_paused': 'reminders_paused',
    'chatbot_enabled': 'chatbot_enabled',
    'default_game_time': 'default_game_time',
    'park_name': 'park_name',
    'park_address': 'park_address',
    'groupme_share_token': 'groupme_share_token',
}


def get_db():
    conn = sqlite3.connect(DB_NAME, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


# ========== Settings ==========
def _key(key, team_id):
    if team_id is not None and key in TEAM_SETTING_KEYS:
        return f'team:{team_id}:{key}'
    return key


def get_setting(key, default=None, team_id=None):
    conn = get_db()
    row = conn.execute('SELECT value FROM settings WHERE key = ?', (_key(key, team_id),)).fetchone()
    conn.close()
    return row['value'] if row else default


def set_setting(key, value, team_id=None):
    conn = get_db()
    conn.execute('INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)', (_key(key, team_id), value))
    conn.commit()
    conn.close()


# ========== Schema / migration ==========
def _columns(c, table):
    c.execute(f"PRAGMA table_info({table})")
    return [row[1] for row in c.fetchall()]


def migrate():
    """Create multi-team tables and move single-team data into the primary team. Idempotent.
    Serialized with a file lock: gunicorn workers and the scheduler all call this at startup."""
    with open(f'{DB_NAME}.migrate.lock', 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
        except OSError:
            pass  # some bind mounts don't support locks; migration is still idempotent
        _migrate()


def _migrate():
    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='teams'")
    first_run = c.fetchone() is None
    conn.close()

    if first_run and os.path.exists(DB_NAME) and os.path.getsize(DB_NAME) > 0:
        backup = f"{DB_NAME}.bak.premultiteam.{datetime.now().strftime('%Y%m%d%H%M%S')}"
        shutil.copy2(DB_NAME, backup)
        print(f'Multi-team migration: backed up database to {backup}')

    conn = get_db()
    c = conn.cursor()
    c.execute('''
        CREATE TABLE IF NOT EXISTS teams (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            is_primary BOOLEAN DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    # Saved GroupMe groups, reusable across teams
    c.execute('''
        CREATE TABLE IF NOT EXISTS groupme_groups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id TEXT UNIQUE NOT NULL,
            name TEXT,
            bot_id TEXT,
            bot_name TEXT
        )
    ''')
    # role: 'main' (one per team: announcements, reminders, chatbot) or 'sub' (sub requests)
    c.execute('''
        CREATE TABLE IF NOT EXISTS team_groups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            team_id INTEGER NOT NULL,
            group_ref INTEGER NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('main', 'sub')),
            FOREIGN KEY (team_id) REFERENCES teams(id),
            FOREIGN KEY (group_ref) REFERENCES groupme_groups(id),
            UNIQUE(team_id, group_ref, role)
        )
    ''')
    # Team membership. main_roster stays the player registry (name, gender, GroupMe id).
    c.execute('''
        CREATE TABLE IF NOT EXISTS team_roster (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            team_id INTEGER NOT NULL,
            player_name TEXT NOT NULL,
            exclude_reminders BOOLEAN DEFAULT 0,
            FOREIGN KEY (team_id) REFERENCES teams(id),
            UNIQUE(team_id, player_name)
        )
    ''')
    if 'team_id' not in _columns(c, 'games'):
        c.execute('ALTER TABLE games ADD COLUMN team_id INTEGER')
    conn.commit()

    c.execute('SELECT id FROM teams WHERE is_primary = 1')
    row = c.fetchone()
    if row:
        primary_id = row['id']
    else:
        c.execute('INSERT INTO teams (name, is_primary) VALUES (?, 1)', (PRIMARY_TEAM_NAME,))
        primary_id = c.lastrowid
        print(f'Multi-team migration: created primary team {PRIMARY_TEAM_NAME} (id {primary_id})')

    c.execute('UPDATE games SET team_id = ? WHERE team_id IS NULL', (primary_id,))

    c.execute('SELECT COUNT(*) FROM team_roster')
    if c.fetchone()[0] == 0:
        cols = _columns(c, 'main_roster')
        excl = 'COALESCE(exclude_reminders, 0)' if 'exclude_reminders' in cols else '0'
        c.execute(f'''INSERT OR IGNORE INTO team_roster (team_id, player_name, exclude_reminders)
                      SELECT ?, player_name, {excl} FROM main_roster''', (primary_id,))

    c.execute("SELECT value FROM settings WHERE key = 'multi_team_settings_migrated'")
    if not c.fetchone():
        for old, new in LEGACY_TEAM_KEYS.items():
            c.execute('SELECT value FROM settings WHERE key = ?', (old,))
            r = c.fetchone()
            if r is not None:
                c.execute('INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)',
                          (f'team:{primary_id}:{new}', r['value']))

        def setting(k):
            c.execute('SELECT value FROM settings WHERE key = ?', (k,))
            r = c.fetchone()
            return (r['value'] or '').strip() if r else ''

        main_gid, main_bot = setting('groupme_group_id'), setting('groupme_bot_id')
        if main_gid:
            ref = _upsert_group(c, main_gid, f'{PRIMARY_TEAM_NAME} (main)', main_bot or None,
                                setting('groupme_bot_name') or None)
            c.execute("INSERT OR IGNORE INTO team_groups (team_id, group_ref, role) VALUES (?, ?, 'main')",
                      (primary_id, ref))
        sub_gid = setting('groupme_sub_group_id')
        if sub_gid:
            ref = _upsert_group(c, sub_gid, 'Sub group', None, None)
            c.execute("INSERT OR IGNORE INTO team_groups (team_id, group_ref, role) VALUES (?, ?, 'sub')",
                      (primary_id, ref))
        # Second team for the winter league (no bot yet -- create one from Settings)
        c.execute('INSERT OR IGNORE INTO teams (name, is_primary) VALUES (?, 0)', ('RIPPER!',))
        c.execute('SELECT id FROM teams WHERE name = ?', ('RIPPER!',))
        ripper_id = c.fetchone()['id']
        ref = _upsert_group(c, '104645550', 'RIPPER (Winter Thur Blackburn)', None, None)
        c.execute("INSERT OR IGNORE INTO team_groups (team_id, group_ref, role) VALUES (?, ?, 'main')",
                  (ripper_id, ref))
        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('multi_team_settings_migrated', '1')")

    conn.commit()
    conn.close()


def _upsert_group(c, group_id, name, bot_id, bot_name):
    c.execute('SELECT id FROM groupme_groups WHERE group_id = ?', (str(group_id),))
    row = c.fetchone()
    if row:
        if bot_id:
            c.execute('UPDATE groupme_groups SET bot_id = ? WHERE id = ?', (bot_id, row['id']))
        return row['id']
    c.execute('INSERT INTO groupme_groups (group_id, name, bot_id, bot_name) VALUES (?, ?, ?, ?)',
              (str(group_id), name, bot_id, bot_name))
    return c.lastrowid


# ========== Teams ==========
def list_teams():
    conn = get_db()
    rows = conn.execute('SELECT id, name, is_primary FROM teams ORDER BY is_primary DESC, name').fetchall()
    conn.close()
    return [{'id': r['id'], 'name': r['name'], 'isPrimary': bool(r['is_primary'])} for r in rows]


def get_team(team_id):
    conn = get_db()
    row = conn.execute('SELECT id, name, is_primary FROM teams WHERE id = ?', (team_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def primary_team_id():
    conn = get_db()
    row = conn.execute('SELECT id FROM teams ORDER BY is_primary DESC, id LIMIT 1').fetchone()
    conn.close()
    return row['id'] if row else None


def team_for_game(game_id):
    conn = get_db()
    row = conn.execute('SELECT team_id FROM games WHERE id = ?', (game_id,)).fetchone()
    conn.close()
    return row['team_id'] if row and row['team_id'] else primary_team_id()


# ========== Roster ==========
def roster(team_id, groupme_only=False, reminders_only=False):
    """Team roster rows: player_name, is_female, groupme_user_id, exclude_reminders."""
    sql = '''SELECT m.player_name, m.is_female, m.groupme_user_id, COALESCE(t.exclude_reminders, 0) AS exclude_reminders
             FROM team_roster t JOIN main_roster m ON m.player_name = t.player_name
             WHERE t.team_id = ?'''
    if groupme_only:
        sql += ' AND m.groupme_user_id IS NOT NULL'
    if reminders_only:
        sql += ' AND COALESCE(t.exclude_reminders, 0) = 0'
    sql += ' ORDER BY m.player_name'
    conn = get_db()
    rows = conn.execute(sql, (team_id,)).fetchall()
    conn.close()
    return rows


def roster_names(team_id):
    return [r['player_name'] for r in roster(team_id)]


def gm_map(team_id):
    """player_name -> groupme_user_id for the team roster plus all (shared) subs."""
    result = {r['player_name']: r['groupme_user_id'] for r in roster(team_id, groupme_only=True)}
    conn = get_db()
    for r in conn.execute('SELECT player_name, groupme_user_id FROM substitutes WHERE groupme_user_id IS NOT NULL'):
        result[r['player_name']] = r['groupme_user_id']
    conn.close()
    return result


def genders(team_id=None):
    """player_name -> is_female for all known players (registry + subs)."""
    conn = get_db()
    result = {r['player_name']: bool(r['is_female']) for r in conn.execute('SELECT player_name, is_female FROM main_roster')}
    for r in conn.execute('SELECT player_name, is_female FROM substitutes'):
        result.setdefault(r['player_name'], bool(r['is_female']))
    conn.close()
    return result


# ========== GroupMe groups ==========
def _group_dict(r):
    return {'id': r['id'], 'groupId': r['group_id'], 'name': r['name'],
            'botId': r['bot_id'], 'botName': r['bot_name']}


def list_groups():
    conn = get_db()
    rows = conn.execute('SELECT * FROM groupme_groups ORDER BY name').fetchall()
    conn.close()
    return [_group_dict(r) for r in rows]


def team_groups(team_id, role):
    conn = get_db()
    rows = conn.execute('''SELECT g.* FROM team_groups tg JOIN groupme_groups g ON g.id = tg.group_ref
                           WHERE tg.team_id = ? AND tg.role = ? ORDER BY g.name''', (team_id, role)).fetchall()
    conn.close()
    return [_group_dict(r) for r in rows]


def main_group(team_id):
    groups = team_groups(team_id, 'main')
    return groups[0] if groups else None


def team_for_group(group_id):
    """Team whose MAIN group is this GroupMe group id, or None."""
    conn = get_db()
    row = conn.execute('''SELECT tg.team_id FROM team_groups tg JOIN groupme_groups g ON g.id = tg.group_ref
                          WHERE g.group_id = ? AND tg.role = 'main' LIMIT 1''', (str(group_id),)).fetchone()
    conn.close()
    return row['team_id'] if row else None
