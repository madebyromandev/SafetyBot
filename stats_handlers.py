"""Telegram integration for private, administrator-only aggregate reports."""
import asyncio
import io
import logging
import os
import re

from telegram.error import BadRequest
from telegram.ext import CallbackQueryHandler, CommandHandler
from analytics import Analytics, database_path, parse_period, report_csv, report_text

LOG = logging.getLogger(__name__)
MENU_COMMANDS = ('start', 'language', 'help', 'rights', 'protection', 'centers', 'contacts')
NOTICE = ('\n\n📊 Собираем статистику. Имя и @username доступны полиции только после добровольного согласия. '
          'Регистрация: /register. Удаление записи: /delete_registration. Подробнее: /privacy'
          '\n📊 Статистика жиналады. Атыңыз бен @username полицияға тек ерікті келісімнен кейін көрінеді. '
          'Тіркелу: /register. Жою: /delete_registration. Толығырақ: /privacy')


def admin_ids():
    value = os.environ.get('ADMIN_IDS', '').strip()
    if not value:
        return frozenset()
    parts = [v.strip() for v in value.split(',')]
    if any(not v.isdigit() or int(v) <= 0 for v in parts):
        raise ValueError('ADMIN_IDS: положительные числовые Telegram ID через запятую.')
    return frozenset(map(int, parts))


def classify_button(value, data, more):
    if value == 'language':
        return ('navigation', '')
    parts = value.split(':')
    if len(parts) < 2 or parts[1] not in data:
        return None
    kind, lang = parts[:2]
    if len(parts) == 2 and kind in ('lang','menu','staff_email'):
        return {'lang':('language',lang), 'menu':('navigation',''), 'staff_email':('contact','email')}[kind]
    if len(parts) >= 3 and parts[2] in data[lang]['sections']:
        section = parts[2]
        if len(parts) == 3 and kind == 'section':
            return ('section', section)
        if len(parts) == 4 and kind == 'detail':
            if any(item[0] == parts[3] for item in data[lang]['sections'][section]['items']):
                return ('detail', section)  # No individual question or per-person topic history.
        if len(parts) == 4 and kind == 'more' and tuple(parts[1:]) in more:
            return ('more', section)
    return None


def setup_analytics(app, data, more):
    admins = admin_ids()
    sources = set(filter(None, (s.strip() for s in os.environ.get('CAMPAIGN_SOURCES','listovki_tc').split(','))))
    if len(sources) > 30 or any(not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', s) for s in sources):
        raise ValueError('CAMPAIGN_SOURCES: до 30 меток, буквы/цифры/_/-, длина до 64.')
    db = Analytics(database_path())
    app.bot_data.update(analytics=db, stats_admins=admins, stats_write_failed=False)
    labels = {key:value['label'] for key,value in data['ru']['sections'].items()}
    if not admins:
        LOG.warning('ADMIN_IDS пуст: отчёты закрыты. Узнайте свой ID командой /myid и задайте ADMIN_IDS.')

    async def track(update, context):
        user, chat = update.effective_user, update.effective_chat
        if not user or user.is_bot or not chat or chat.type != 'private' or user.id in admins:
            return
        source = None
        if update.callback_query:
            event = classify_button(update.callback_query.data or '', data, more)
            if not event:
                return
        else:
            command = (update.effective_message.text or '').split()[0].split('@')[0].lower()
            if command == '/start':
                event = ('start', '')
                args = context.args or []
                source = args[0] if len(args) == 1 and args[0] in sources else ('other' if args else 'direct')
            else:
                event = ('navigation', '')
        try:
            await asyncio.to_thread(db.record, update.update_id, user.id, *event, source=source)
        except Exception as error:
            context.bot_data['stats_write_failed'] = True
            LOG.error('Не удалось записать статистику (%s). Проверьте Volume и свободное место.', type(error).__name__)

    async def myid(update, context):
        if update.effective_chat.type == 'private':
            await update.effective_message.reply_text(f'Ваш Telegram ID: {update.effective_user.id}')

    async def privacy(update, context):
        await update.effective_message.reply_text(
            '📊 Статистика бота\n\n'
            'Для подсчёта уникальных пользователей сохраняются код, полученный из Telegram ID с секретным ключом, '
            'даты активности, число запусков и метка ссылки. Это псевдонимизация, а не полная анонимность. '
            'Имена, телефоны, @имена и тексты сообщений не записываются в базу статистики. '
            'Нажатия на разделы хранятся только общими счётчиками, без привязки к пользователю. '
            'Администраторы видят сводные числа. Данные хранятся на сервере бота до удаления владельцем. '
            'Отдельно, только с вашим согласием, сохраняем имя профиля, @username (если есть), дату регистрации и версию согласия. Список видят администраторы — сотрудники полиции СКО для оценки востребованности бота. Технический код аккаунта позволяет удалить запись. Текст согласия: /register. Отзыв и удаление: /delete_registration. Доступ к справочнику не зависит от согласия. При удалении текущей записи сводная статистика и ранее созданные копии/резервные копии не удаляются. Данные регистрации хранятся до отзыва или удаления владельцем. Бот не принимает заявления и не передаёт сигнал в полицию.\n\n'
            '📊 Бот статистикасы\n\n'
            'Бірегей пайдаланушыларды санау үшін Telegram ID-ден құпия кілт арқылы алынған код, '
            'белсенділік күндері, іске қосу саны және сілтеме белгісі сақталады. Бұл толық анонимдік емес. '
            'Аты-жөн, телефон, @аты және хабарлама мәтіндері статистика базасына жазылмайды. '
            'Бөлім батырмаларының басылуы пайдаланушыға байланыстырылмай, жалпы санмен сақталады. '
            'Әкімшілер жиынтық сандарды көреді. Деректер иесі жойғанға дейін бот серверінде сақталады. '
            'Бөлек, тек келісіміңізбен профиль аты, @username (бар болса), тіркелу күні және келісім нұсқасы сақталады. СҚО полиция қызметкерлері — әкімшілер бұл тізімді ботқа сұранысты бағалау үшін көреді. Аккаунттың техникалық коды жазбаны жоюға мүмкіндік береді. Келісім мәтіні: /register. Келісімді қайтару және жою: /delete_registration. Анықтамалық келісімсіз де қолжетімді. Жазбаны жою жиынтық статистиканы және бұрын жасалған есеп/резервтік көшірмелерді жоймайды. Тіркелу деректері келісім қайтарылғанға немесе иесі жойғанға дейін сақталады. Бот өтініш қабылдамайды және полицияға дабыл жібермейді.')

    async def stats(update, context):
        if update.effective_chat.type != 'private' or update.effective_user.id not in admins:
            await update.effective_message.reply_text('Отчёт доступен только администраторам в личном чате.')
            return
        try:
            start, end = parse_period(context.args)
        except (ValueError, OverflowError):
            await update.effective_message.reply_text('Пример: /stats 14 или /stats 2026-12-07 2026-12-20. От 1 до 366 дней, не в будущем. Аналогично /stats_csv.')
            return
        try:
            report = await asyncio.to_thread(db.report, start, end)
        except Exception as error:
            LOG.error('Ошибка чтения статистики (%s).', type(error).__name__)
            await update.effective_message.reply_text('Не удалось прочитать статистику. Проверьте диск и логи Railway.')
            return
        if context.bot_data['stats_write_failed']:
            await update.effective_message.reply_text('⚠️ В этом запуске были ошибки записи статистики: данные могут быть неполными. Проверьте логи Railway.')
        command = update.effective_message.text.split()[0].split('@')[0].lower()
        if command == '/stats_csv':
            content = io.BytesIO(report_csv(report, labels))
            await update.effective_message.reply_document(content, filename=f'statistics_{start}_{end}.csv', caption='Сводные данные. CSV открывается в Excel. Даты: UTC+5.')
        else:
            await update.effective_message.reply_text(report_text(report, labels))

    async def on_error(update, context):
        if isinstance(context.error, BadRequest) and 'message is not modified' in str(context.error).lower():
            return
        # Do not log Update, message contents or token-bearing URLs.
        LOG.error('Ошибка обработки Telegram (%s).', type(context.error).__name__)

    app.add_handler(CommandHandler(MENU_COMMANDS, track), group=-1)
    app.add_handler(CallbackQueryHandler(track), group=-1)
    app.add_handler(CommandHandler('myid', myid))
    app.add_handler(CommandHandler('privacy', privacy))
    app.add_handler(CommandHandler(['stats', 'stats_csv'], stats))
    app.add_error_handler(on_error)

