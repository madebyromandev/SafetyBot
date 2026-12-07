import tempfile
import unittest
import sqlite3
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
from datetime import date

from analytics import Analytics
from registration import RegistrationStore, setup_registration, offer_registration, CONSENT_TEXT, clean_profile
import bot


class StoreTests(unittest.TestCase):
    def test_migration_and_restart_preserve_existing_statistics(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'stats.sqlite3'
            db=Analytics(path)
            db.record(111,555,'start')
            before=db.report(date(2026,1,1),date(2030,1,1))
            store=RegistrationStore(db)
            store.grant(555,'Имя теста','example')
            store.grant(555,'Не должно замениться','changed')
            after=db.report(date(2026,1,1),date(2030,1,1))
            self.assertEqual(before,after)
            restored=RegistrationStore(Analytics(path))
            self.assertTrue(restored.exists(555))
            total,rows=restored.page(1)
            self.assertEqual(total,1)
            self.assertEqual(rows[0][:2],('Имя теста','example'))
            self.assertTrue(restored.revoke(555))
            self.assertFalse(restored.revoke(555))
            self.assertEqual(restored.page(1),(0,[]))
            self.assertEqual(before,db.report(date(2026,1,1),date(2030,1,1)))
    def test_pages_no_raw_ids_and_plain_text_cleaning(self):
        with tempfile.TemporaryDirectory() as tmp:
            db=Analytics(Path(tmp)/'stats.sqlite3');store=RegistrationStore(db)
            for i in range(23):store.grant(123456789+i,'<b>Имя</b>\n\u202e','username')
            self.assertEqual([len(store.page(p)[1]) for p in [1,2,3,4]],[10,10,3,0])
            with db.connect() as c:
                dump='\n'.join(c.iterdump())
            self.assertNotIn('123456789',dump)
            self.assertEqual(clean_profile('A\n\u202eB',128),'AB')


class ConsentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.handlers=[]
        self.app=NS(bot_data={'analytics':Analytics(Path(self.tmp.name)/'stats.sqlite3'),'stats_admins':frozenset({99})},
                    add_handler=lambda h:self.handlers.append(h))
        self.menu=AsyncMock()
        setup_registration(self.app,self.menu)
        self.store=self.app.bot_data['registration_store']
    async def asyncTearDown(self):self.tmp.cleanup()
    def command(self,name):return next(h.callback for h in self.handlers if name in getattr(h,'commands',()))
    def context(self,args=None):return NS(bot_data=self.app.bot_data,user_data={},args=args or [])
    def update(self,user=1,chat='private',callback=None):
        message=NS(text='/start',reply_text=AsyncMock(),reply_document=AsyncMock())
        query=NS(data=callback,answer=AsyncMock(),edit_message_text=AsyncMock()) if callback else None
        return NS(effective_user=NS(id=user,is_bot=False,full_name='Тестовый <профиль>',username=None),
                  effective_chat=NS(id=user if chat=='private' else -1,type=chat),effective_message=message,callback_query=query)
    async def offer(self,u,c):
        await self.command('register')(u,c)
        return c.user_data['registration_offer']
    async def click(self,u,c,action,nonce):
        u.callback_query=NS(data=f'reg:{action}:{nonce}',answer=AsyncMock(),edit_message_text=AsyncMock())
        h=next(h for h in self.handlers if hasattr(h,'pattern'))
        await h.callback(u,c)
    async def test_no_consent_no_identity_and_decline_opens_menu(self):
        u=self.update();c=self.context();nonce=await self.offer(u,c)
        self.assertEqual(self.store.page(1),(0,[]))
        self.assertIn('полиции',u.effective_message.reply_text.call_args.args[0])
        await self.click(u,c,'no',nonce)
        self.menu.assert_awaited_once()
        self.assertEqual(self.store.page(1),(0,[]))
        self.assertNotIn('registration_offer',c.user_data)
    async def test_yes_then_revoke_and_old_button_cannot_restore(self):
        u=self.update();c=self.context();nonce=await self.offer(u,c)
        await self.click(u,c,'yes',nonce)
        self.assertTrue(self.store.exists(1))
        self.assertEqual(self.store.page(1)[1][0][:2],('Тестовый <профиль>',''))
        self.menu.assert_awaited_once()
        await self.command('delete_registration')(u,c)
        self.assertFalse(self.store.exists(1))
        await self.click(u,c,'yes',nonce)
        self.assertFalse(self.store.exists(1))
        self.assertTrue(u.callback_query.answer.call_args.kwargs['show_alert'])
        fresh=await self.offer(u,c)
        await self.click(u,c,'yes',fresh)
        self.assertTrue(self.store.exists(1))
    async def test_foreign_or_expired_offer_is_rejected(self):
        u=self.update();c=self.context();nonce=await self.offer(u,c)
        other=self.update(user=2);other_ctx=self.context()
        await self.click(other,other_ctx,'yes',nonce)
        self.assertEqual(self.store.page(1)[0],0)
        c.user_data.clear()  # process restart
        await self.click(u,c,'yes',nonce)
        self.assertEqual(self.store.page(1)[0],0)
    async def test_latest_offer_only_and_duplicate_yes(self):
        u=self.update();c=self.context();old=await self.offer(u,c);new=await self.offer(u,c)
        await self.click(u,c,'yes',old)
        self.assertFalse(self.store.exists(1))
        await self.click(u,c,'yes',new)
        await self.click(u,c,'yes',new)
        self.assertEqual(self.store.page(1)[0],1)
    async def test_access_control_and_pagination(self):
        self.store.grant(1,'<b>Name</b>',None)
        for user,chat in [(1,'private'),(99,'group')]:
            u=self.update(user,chat)
            await self.command('users')(u,self.context())
            self.assertIn('только администраторам',u.effective_message.reply_text.call_args.args[0])
        u=self.update(99)
        await self.command('users')(u,self.context())
        kw=u.effective_message.reply_text.call_args.kwargs
        self.assertTrue(kw['protect_content']);self.assertIsNone(kw['parse_mode'])
        self.assertIn('@username не указан',u.effective_message.reply_text.call_args.args[0])
        for args in [['0'],['bad'],['1','2']]:
            await self.command('users')(u,self.context(args))
            self.assertIn('Пример',u.effective_message.reply_text.call_args.args[0])
    async def test_revocation_only_own_record(self):
        self.store.grant(1,'A',None);self.store.grant(2,'B',None)
        await self.command('delete_registration')(self.update(1),self.context(['2']))
        self.assertFalse(self.store.exists(1));self.assertTrue(self.store.exists(2))
    async def test_db_errors_do_not_claim_success_or_block_reference(self):
        u=self.update();c=self.context();nonce=await self.offer(u,c)
        with patch.object(self.store,'grant',side_effect=sqlite3.OperationalError()):
            await self.click(u,c,'yes',nonce)
        self.assertIn('Не удалось',u.callback_query.edit_message_text.call_args.args[0])
        self.assertFalse(self.store.exists(1));self.menu.assert_awaited_once()
        with patch.object(self.store,'revoke',side_effect=sqlite3.OperationalError()):
            await self.command('delete_registration')(u,c)
        self.assertIn('Не удалось',u.effective_message.reply_text.call_args.args[0])
    async def test_start_shows_consent_and_ordinary_commands_still_work(self):
        u=self.update();c=self.context()
        await bot.start(u,c)
        self.assertIn('Добровольная регистрация',u.effective_message.reply_text.call_args.args[0])
        u.effective_message.text='/help'
        await bot.start(u,c)
        self.assertIn('Выберите язык',u.effective_message.reply_text.call_args.args[0])
    async def test_texts_within_telegram_limit(self):
        self.assertLessEqual(len(CONSENT_TEXT.encode('utf-16-le'))//2,4096)
        import stats_handlers
        handlers=[]
        app=NS(bot_data={},add_handler=lambda h,group=0:handlers.append(h),add_error_handler=lambda h:None)
        with patch('stats_handlers.database_path',return_value=Path(self.tmp.name)/'privacy.sqlite3'):
            stats_handlers.setup_analytics(app,bot.DATA,bot.MORE)
        h=next(h for h in handlers if 'privacy' in getattr(h,'commands',()))
        u=self.update();await h.callback(u,self.context())
        self.assertLessEqual(len(u.effective_message.reply_text.call_args.args[0].encode('utf-16-le'))//2,4096)
        for i in range(10):self.store.grant(i,'😀'*128,'x'*64)
        u=self.update(99);await self.command('users')(u,self.context())
        self.assertLessEqual(len(u.effective_message.reply_text.call_args.args[0].encode('utf-16-le'))//2,4096)

if __name__=='__main__':unittest.main()
