"""Optional, explicit profile sharing. No identity is stored before consent."""
import asyncio
import hashlib
import hmac
import logging
import secrets
from datetime import datetime

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import CallbackQueryHandler, CommandHandler
from analytics import TZ

LOG = logging.getLogger(__name__)
CONSENT_VERSION = 'profile-sharing-v1'
CONSENT_TEXT = (
    '👤 Добровольная регистрация / Ерікті тіркелу\n\n'
    'Хотите войти в список пользователей бота, доступный администраторам — сотрудникам полиции СКО? '
    'Цель: учёт добровольно зарегистрированных пользователей для оценки востребованности бота.\n\n'
    'Только если нажмёте «Согласен», мы сохраним имя из профиля Telegram, @username (если есть), '
    'дату регистрации и отметку о согласии. Эти сведения будут видны администраторам полиции. '
    'Для удаления своей записи используется технический код аккаунта. Телефон, переписка и выбранные темы '
    'в этот список не попадают. Данные хранятся на сервере до отзыва согласия или удаления владельцем.\n\n'
    'Регистрация не обязательна. «Продолжить без регистрации» открывает тот же справочник. '
    'Отозвать согласие и удалить запись: /delete_registration. Уже просмотренные или отдельно сохранённые '
    'администратором сведения эта команда вернуть не может; резервные копии сервера автоматически не очищаются. Подробнее: /privacy.\n\n'
    'СҚО полиция қызметкерлері — бот әкімшілері көретін пайдаланушылар тізіміне ерікті түрде тіркелгіңіз келе ме? '
    'Мақсаты: ботқа сұранысты бағалау үшін ерікті тіркелген пайдаланушыларды есепке алу.\n\n'
    '«Келісемін» басқанда ғана Telegram профилінің аты, @username (бар болса), тіркелу күні және келісім белгісі '
    'сақталады және полиция әкімшілеріне көрінеді. Жазбаны жою үшін аккаунттың техникалық коды қолданылады. '
    'Телефон, хаттар және таңдаған тақырыптар тізімге енгізілмейді. Деректер келісімді қайтарып алғанға '
    'немесе иесі жойғанға дейін серверде сақталады.\n\n'
    'Тіркелу міндетті емес: «Тіркелмей жалғастыру» сол анықтамалықты ашады. '
    'Келісімді қайтарып, жазбаны жою: /delete_registration. Әкімші бұрын көрген немесе бөлек сақтаған '
    'мәліметтерді бұл команда жоя алмайды; сервердің резервтік көшірмелері автоматты түрде тазаланбайды. /privacy'
)


def clean_profile(value, limit):
    # Plain text only; strip controls and bidi overrides from user-provided names.
    import unicodedata
    return ''.join(c for c in (value or '') if unicodedata.category(c)[0] != 'C')[:limit]


class RegistrationStore:
    def __init__(self, analytics):
        self.db = analytics
        with self.db.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS registrations (
                account_key TEXT PRIMARY KEY, display_name TEXT NOT NULL,
                username TEXT NOT NULL, registered_at TEXT NOT NULL,
                consent_version TEXT NOT NULL)''')

    def key(self, user_id):
        # Different pseudonym from analytics: the public list has no activity history.
        return hmac.new(self.db.salt, f'registration:{user_id}'.encode(), hashlib.sha256).hexdigest()

    def exists(self, user_id):
        with self.db.connect() as db:
            return db.execute('SELECT 1 FROM registrations WHERE account_key=?', (self.key(user_id),)).fetchone() is not None

    def grant(self, user_id, name, username):
        with self.db.connect() as db:
            db.execute('''INSERT OR IGNORE INTO registrations VALUES (?, ?, ?, ?, ?)''',
                       (self.key(user_id), clean_profile(name,128), clean_profile(username,64),
                        datetime.now(TZ).isoformat(timespec='seconds'), CONSENT_VERSION))

    def revoke(self, user_id):
        with self.db.connect() as db:
            db.execute('PRAGMA secure_delete=ON')
            return bool(db.execute('DELETE FROM registrations WHERE account_key=?', (self.key(user_id),)).rowcount)

    def page(self, page, size=10):
        with self.db.connect() as db:
            db.execute('BEGIN')
            total = db.execute('SELECT count(*) FROM registrations').fetchone()[0]
            rows = db.execute('''SELECT display_name, username, registered_at FROM registrations
                ORDER BY registered_at DESC, account_key LIMIT ? OFFSET ?''', (size, (page-1)*size)).fetchall()
            return total, rows


def private_user(update):
    user, chat = update.effective_user, update.effective_chat
    return bool(user and not user.is_bot and chat and chat.type == 'private' and chat.id == user.id)


async def offer_registration(update, context, show_menu):
    """Returns True if it has handled the screen; no profiles stored here."""
    if not private_user(update):
        return False
    store = context.bot_data['registration_store']
    try:
        registered = await asyncio.to_thread(store.exists, update.effective_user.id)
    except Exception as error:
        LOG.error('Ошибка проверки регистрации (%s).', type(error).__name__)
        await update.effective_message.reply_text('Регистрация временно недоступна. Справочник доступен без неё.\nТіркелу уақытша қолжетімсіз. Анықтамалықты тіркелмей пайдалануға болады.')
        return False
    if registered:
        context.user_data.pop('registration_offer', None)
        await update.effective_message.reply_text('Вы зарегистрированы добровольно. Удалить запись: /delete_registration.\nСіз ерікті түрде тіркелдіңіз. Жазбаны жою: /delete_registration.')
        return False
    nonce = secrets.token_hex(12)
    # Memory-only, one-use offer. A restart requires a fresh consent screen.
    context.user_data['registration_offer'] = nonce
    buttons = InlineKeyboardMarkup([
        [InlineKeyboardButton('Согласен / Келісемін', callback_data=f'reg:yes:{nonce}')],
        [InlineKeyboardButton('Без регистрации / Тіркелмей жалғастыру', callback_data=f'reg:no:{nonce}')],
    ])
    await update.effective_message.reply_text(CONSENT_TEXT, reply_markup=buttons)
    return True


def setup_registration(app, show_menu):
    app.bot_data['registration_store'] = RegistrationStore(app.bot_data['analytics'])
    store = app.bot_data['registration_store']

    async def register(update, context):
        if not private_user(update):
            await update.effective_message.reply_text('Регистрация доступна только в личном чате с ботом.\nТіркелу тек ботпен жеке чатта қолжетімді.')
            return
        if not await offer_registration(update, context, show_menu):
            await show_menu(update, context)

    async def consent(update, context):
        query = update.callback_query
        if not private_user(update):
            await query.answer('Только в личном чате / Тек жеке чатта', show_alert=True)
            return
        parts = (query.data or '').split(':')
        expected = context.user_data.get('registration_offer')
        if len(parts) != 3 or parts[1] not in ('yes','no') or not expected or not secrets.compare_digest(parts[2], expected):
            await query.answer('Кнопка устарела. /register — начать снова.\nБатырма ескірді. /register', show_alert=True)
            return
        await query.answer()
        # Pop BEFORE writes. Old buttons cannot re-register after revocation.
        context.user_data.pop('registration_offer', None)
        if parts[1] == 'yes':
            user = update.effective_user
            try:
                await asyncio.to_thread(store.grant, user.id, user.full_name, user.username)
            except Exception as error:
                LOG.error('Ошибка сохранения регистрации (%s).', type(error).__name__)
                await query.edit_message_text('Не удалось подтвердить сохранение. Проверьте статус: /register; удалить запись: /delete_registration. Справочник доступен.\nСақтауды растау мүмкін болмады. Күйі: /register; жою: /delete_registration. Анықтамалық қолжетімді.')
            else:
                await query.edit_message_text('Вы добровольно зарегистрированы. Имя профиля и @username (если есть) доступны администраторам полиции. Удалить запись: /delete_registration.\nЕрікті тіркелу аяқталды. Профиль аты мен @username (бар болса) полиция әкімшілеріне көрінеді. Жою: /delete_registration.')
        else:
            await query.edit_message_text('Продолжаем без регистрации. Позже можно зарегистрироваться: /register.\nТіркелмей жалғастырамыз. Кейін тіркелуге болады: /register.')
        await show_menu(update, context)

    async def delete_registration(update, context):
        if not private_user(update):
            await update.effective_message.reply_text('Удаление доступно только в личном чате.\nЖою тек жеке чатта қолжетімді.')
            return
        context.user_data.pop('registration_offer', None)
        try:
            removed = await asyncio.to_thread(store.revoke, update.effective_user.id)
        except Exception as error:
            LOG.error('Ошибка удаления регистрации (%s).', type(error).__name__)
            await update.effective_message.reply_text('Не удалось подтвердить удаление. Попробуйте /delete_registration ещё раз.\nЖоюды растау мүмкін болмады. /delete_registration қайта көріңіз.')
            return
        message = ('Согласие отозвано, ваша запись удалена из текущего списка.' if removed else 'Вашей записи в текущем списке нет.')
        await update.effective_message.reply_text(message + '\nСводная статистика сохраняется. Ранее сделанные копии отчётов и резервные копии сервера автоматически не удаляются.\n'
            'Ағымдағы тізімде жазбаңыз жоқ. Жиынтық статистика сақталады. Бұрынғы есеп көшірмелері мен сервердің резервтік көшірмелері автоматты түрде жойылмайды.')
        await show_menu(update, context)

    async def users(update, context):
        if not private_user(update) or update.effective_user.id not in context.bot_data['stats_admins']:
            await update.effective_message.reply_text('Список доступен только администраторам в личном чате.')
            return
        try:
            if len(context.args) > 1:
                raise ValueError()
            page = int(context.args[0]) if context.args else 1
            if not 1 <= page <= 1000000:
                raise ValueError()
        except ValueError:
            await update.effective_message.reply_text('Пример: /users или /users 2. По 10 записей на странице.')
            return
        try:
            total, rows = await asyncio.to_thread(store.page, page)
        except Exception as error:
            LOG.error('Ошибка списка регистраций (%s).', type(error).__name__)
            await update.effective_message.reply_text('Список временно недоступен. Попробуйте позже.')
            return
        pages = max(1,(total+9)//10)
        lines = [f'👤 Добровольная регистрация: {total}', f'Страница {page} из {pages}. Даты: UTC+5.',
                 'Только согласившиеся; это не список всех нажавших /start. Имя профиля не является проверенным ФИО.', '']
        for index,(name,username,created) in enumerate(rows,(page-1)*10+1):
            lines.extend([f'{index}. {name or "Без имени"}', '@'+username if username else '@username не указан', 'Регистрация: '+created[:19].replace('T',' '), ''])
        if not rows:
            lines.append('На этой странице записей нет.')
        if page < pages:
            lines.append(f'Следующая страница: /users {page+1}')
        if page > 1:
            lines.append(f'Первая страница: /users')
        await update.effective_message.reply_text('\n'.join(lines), protect_content=True, parse_mode=None)

    app.add_handler(CommandHandler('register', register))
    app.add_handler(CommandHandler('delete_registration', delete_registration))
    app.add_handler(CommandHandler('users', users))
    app.add_handler(CallbackQueryHandler(consent, pattern=r'^reg:'))
