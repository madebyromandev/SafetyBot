"""Persistent aggregate analytics. No names, message text or raw Telegram IDs."""
import csv
import hashlib
import hmac
import io
import os
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo('Asia/Almaty')


def parse_period(args, today=None):
    today = today or datetime.now(TZ).date()
    if len(args) <= 1:
        days = int(args[0]) if args else 14
        if not 1 <= days <= 366:
            raise ValueError('Допустимо от 1 до 366 дней.')
        return today - timedelta(days=days - 1), today
    if len(args) == 2:
        start, end = map(date.fromisoformat, args)
        if start > end or end > today or (end - start).days >= 366:
            raise ValueError('Проверьте даты: до сегодня, не более 366 дней.')
        return start, end
    raise ValueError('Используйте число дней или две даты ГГГГ-ММ-ДД.')


def database_path():
    mount = os.environ.get('RAILWAY_VOLUME_MOUNT_PATH', '').strip()
    explicit = os.environ.get('STATS_DB_PATH', '').strip()
    path = Path(explicit or (str(Path(mount) / 'stats.sqlite3') if mount else 'data/stats.sqlite3')).resolve()
    if os.environ.get('RAILWAY_ENVIRONMENT_ID'):
        if not mount or not Path(mount).is_dir() or not path.is_relative_to(Path(mount).resolve()):
            raise RuntimeError('Для статистики подключите Railway Volume /data; STATS_DB_PATH=/data/stats.sqlite3.')
    return path


class Analytics:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS users (
                    uid TEXT PRIMARY KEY, first_day TEXT NOT NULL, last_day TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS daily_users (
                    day TEXT NOT NULL, uid TEXT NOT NULL, starts INTEGER NOT NULL DEFAULT 0,
                    actions INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(day, uid));
                CREATE TABLE IF NOT EXISTS counts (
                    day TEXT NOT NULL, kind TEXT NOT NULL, label TEXT NOT NULL,
                    n INTEGER NOT NULL, PRIMARY KEY(day, kind, label));
                CREATE TABLE IF NOT EXISTS sources (
                    day TEXT NOT NULL, uid TEXT NOT NULL, source TEXT NOT NULL,
                    n INTEGER NOT NULL, PRIMARY KEY(day, uid, source));
                CREATE TABLE IF NOT EXISTS processed (update_id INTEGER PRIMARY KEY);
                CREATE INDEX IF NOT EXISTS users_first ON users(first_day);
            ''')
            db.execute('INSERT OR IGNORE INTO meta VALUES (?, ?)', ('salt', secrets.token_hex(32)))
            db.execute('INSERT OR IGNORE INTO meta VALUES (?, ?)', ('started_at', datetime.now(TZ).isoformat(timespec='seconds')))
            self.salt = bytes.fromhex(db.execute("SELECT value FROM meta WHERE key='salt'").fetchone()[0])
        os.chmod(self.path, 0o600)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    def record(self, update_id, user_id, kind, label='', source=None, now=None):
        day = (now or datetime.now(TZ)).astimezone(TZ).date().isoformat()
        uid = hmac.new(self.salt, str(user_id).encode(), hashlib.sha256).hexdigest()
        start = int(kind == 'start')
        with self.connect() as db:
            if not db.execute('INSERT OR IGNORE INTO processed VALUES (?)', (update_id,)).rowcount:
                return False
            db.execute('''INSERT INTO users VALUES (?, ?, ?) ON CONFLICT(uid) DO UPDATE SET
                first_day=min(first_day, excluded.first_day), last_day=max(last_day, excluded.last_day)''', (uid, day, day))
            db.execute('''INSERT INTO daily_users VALUES (?, ?, ?, 1) ON CONFLICT(day, uid)
                DO UPDATE SET starts=starts+excluded.starts, actions=actions+1''', (day, uid, start))
            db.execute('''INSERT INTO counts VALUES (?, ?, ?, 1) ON CONFLICT(day, kind, label)
                DO UPDATE SET n=n+1''', (day, kind, label))
            if start:
                db.execute('''INSERT INTO sources VALUES (?, ?, ?, 1) ON CONFLICT(day, uid, source)
                    DO UPDATE SET n=n+1''', (day, uid, source or 'direct'))
        return True

    def report(self, start, end):
        bounds = (start.isoformat(), end.isoformat())
        with self.connect() as db:
            # All queries share one read snapshot, including exports during incoming updates.
            db.execute('BEGIN')
            scalar = lambda sql, args=bounds: db.execute(sql, args).fetchone()[0] or 0
            result = {
                'start': bounds[0], 'end': bounds[1],
                'started_at': scalar("SELECT value FROM meta WHERE key='started_at'", ()),
                'total': scalar('SELECT count(*) FROM users', ()),
                'unique': scalar('SELECT count(DISTINCT uid) FROM daily_users WHERE day BETWEEN ? AND ?'),
                'new': scalar('SELECT count(*) FROM users WHERE first_day BETWEEN ? AND ?'),
                'returning': scalar('''SELECT count(DISTINCT d.uid) FROM daily_users d JOIN users u USING(uid)
                    WHERE d.day BETWEEN ? AND ? AND d.day > u.first_day'''),
                'starts': scalar('SELECT sum(starts) FROM daily_users WHERE day BETWEEN ? AND ?'),
                'starters': scalar('SELECT count(DISTINCT uid) FROM daily_users WHERE day BETWEEN ? AND ? AND starts>0'),
                'actions': scalar('SELECT sum(actions) FROM daily_users WHERE day BETWEEN ? AND ?'),
                'counts': db.execute('SELECT kind,label,sum(n) FROM counts WHERE day BETWEEN ? AND ? GROUP BY kind,label ORDER BY sum(n) DESC, label', bounds).fetchall(),
                'sources': db.execute('SELECT source,count(DISTINCT uid),sum(n) FROM sources WHERE day BETWEEN ? AND ? GROUP BY source ORDER BY count(DISTINCT uid) DESC,source', bounds).fetchall(),
            }
            daily = {r[0]: r[1:] for r in db.execute('SELECT day,count(*),sum(starts),sum(actions) FROM daily_users WHERE day BETWEEN ? AND ? GROUP BY day', bounds)}
            new_daily = dict(db.execute('SELECT first_day,count(*) FROM users WHERE first_day BETWEEN ? AND ? GROUP BY first_day', bounds))
            result['daily'] = []
            day = start
            while day <= end:
                key = day.isoformat()
                unique, starts, actions = daily.get(key, (0, 0, 0))
                result['daily'].append((key, unique, new_daily.get(key, 0), starts, actions))
                day += timedelta(days=1)
            return result


def report_text(r, labels):
    lines = [f"📊 Статистика: {r['start']} — {r['end']}",
             'Дни по времени Казахстана (UTC+5), включая обе даты.',
             f"Учёт включён: {r['started_at'][:19].replace('T', ' ')}",
             f"Всего пользователей с начала учёта: {r['total']}", '',
             f"За период — уникальных пользователей: {r['unique']}",
             f"Впервые замечены: {r['new']}",
             f"Вернулись в другой день: {r['returning']}",
             f"Нажали Старт: {r['starters']} чел. / {r['starts']} запусков",
             f"Учтено действий: {r['actions']}", '', 'Источники запуска (люди / запуски):']
    lines += [f"• {source}: {users} / {starts}" for source, users, starts in r['sources'][:15]] or ['Пока нет.']
    lines += ['', 'Открытия разделов (нажатия, не люди):']
    lines += [f"• {labels.get(label, label)}: {n}" for kind,label,n in r['counts'] if kind=='section'] or ['Пока нет.']
    languages = {label:n for kind,label,n in r['counts'] if kind=='language'}
    lines += ['', f"Выбор языка: русский — {languages.get('ru',0)}, қазақша — {languages.get('kk',0)}",
              '', 'Администраторы исключены. Повторы /start не увеличивают число уникальных.',
              'Новые и вернувшиеся могут пересекаться. Источники также могут пересекаться.',
              'Сканирования QR, звонки и отправка сообщений в WhatsApp не отслеживаются.',
              'Данные по дням и все счётчики: /stats_csv с тем же периодом.']
    return '\n'.join(lines)


def report_csv(r, labels):
    out = io.StringIO(newline='')
    writer = csv.writer(out, delimiter=';')
    writer.writerow(['Период', r['start'], r['end'], 'UTC+5'])
    writer.writerow(['Учёт включён', r['started_at']])
    for key,title in [('total','Всего за всё время'),('unique','Уникальные за период'),('new','Новые за период'),('returning','Вернулись в другой день'),('starters','Пользователи со Старт'),('starts','Запуски Старт'),('actions','Действия')]:
        writer.writerow([title, r[key]])
    writer.writerow([])
    writer.writerow(['Дата','Уникальные за день','Новые','Запуски Старт','Действия'])
    writer.writerows(r['daily'])
    writer.writerow([])
    writer.writerow(['Источник','Уникальные за период','Запуски'])
    writer.writerows(r['sources'])
    writer.writerow([])
    writer.writerow(['Событие','Раздел / язык','Количество нажатий'])
    writer.writerows((kind,labels.get(label,label),n) for kind,label,n in r['counts'])
    writer.writerow([])
    writer.writerow(['Примечание','Сумма уникальных по дням/источникам не равна уникальным за период. Новые и вернувшиеся могут пересекаться. Администраторы исключены.'])
    return out.getvalue().encode('utf-8-sig')

