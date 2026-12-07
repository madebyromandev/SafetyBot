import asyncio
import csv
import io
import os
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from analytics import Analytics, database_path, parse_period, report_csv
from stats_handlers import admin_ids, classify_button, setup_analytics
import bot


class AnalyticsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)/'stats.sqlite3'
        self.db = Analytics(self.path)
    def tearDown(self):
        self.temp.cleanup()
    def event(self, update, user, day, kind='start', source='direct'):
        self.db.record(update,user,kind,source=source,now=datetime(2026,12,day,12,tzinfo=timezone.utc))
    def test_unique_returning_and_duplicate_updates(self):
        self.event(1,10,1)
        self.event(2,10,7,source='listovki_tc')
        self.event(3,20,7,source='listovki_tc')
        self.event(4,20,7,source='listovki_tc')
        self.event(4,20,7,source='listovki_tc')
        self.event(5,20,8,kind='section')
        r=self.db.report(date(2026,12,7),date(2026,12,8))
        self.assertEqual((r['total'],r['unique'],r['new'],r['returning'],r['starters'],r['starts'],r['actions']),(2,2,1,2,2,3,4))
        self.assertEqual(r['sources'],[('listovki_tc',2,3)])
    def test_persistence_after_restart_and_no_raw_id(self):
        self.event(1,123456789,7)
        restarted=Analytics(self.path)
        restarted.record(2,123456789,'start',now=datetime(2026,12,8,tzinfo=timezone.utc))
        r=restarted.report(date(2026,12,7),date(2026,12,8))
        self.assertEqual(r['unique'],1)
        with sqlite3.connect(self.path) as db:
            dump='\n'.join(db.iterdump())
        self.assertNotIn('123456789',dump)
        self.assertEqual(self.db.salt,restarted.salt)
    def test_kazakhstan_midnight(self):
        self.db.record(1,1,'start',now=datetime(2026,12,6,19,0,tzinfo=timezone.utc))
        self.assertEqual(self.db.report(date(2026,12,7),date(2026,12,7))['unique'],1)
        self.assertEqual(self.db.report(date(2026,12,6),date(2026,12,6))['unique'],0)
    def test_empty_and_csv_zero_days(self):
        r=self.db.report(date(2026,12,7),date(2026,12,20))
        self.assertEqual(r['unique'],0)
        self.assertEqual(len(r['daily']),14)
        rows=list(csv.reader(io.StringIO(report_csv(r,{}).decode('utf-8-sig')),delimiter=';'))
        self.assertIn(['2026-12-07','0','0','0','0'],rows)
    def test_periods(self):
        today=date(2026,12,20)
        self.assertEqual(parse_period([],today),(date(2026,12,7),today))
        self.assertEqual(parse_period(['2026-12-07','2026-12-20'],today),(date(2026,12,7),today))
        for args in [['0'],['367'],['-1'],['x'],['2026-12-20','2026-12-07'],['2026-12-21','2026-12-22'],['1','2','3']]:
            with self.assertRaises(ValueError):parse_period(args,today)
    def test_mount_required_in_railway(self):
        with patch.dict(os.environ, {'RAILWAY_ENVIRONMENT_ID':'prod'},clear=True):
            with self.assertRaises(RuntimeError):database_path()
        with patch.dict(os.environ,{'RAILWAY_ENVIRONMENT_ID':'prod','RAILWAY_VOLUME_MOUNT_PATH':self.temp.name},clear=True):
            self.assertEqual(database_path(),self.path)
            with patch.dict(os.environ,{'STATS_DB_PATH':'/tmp/ephemeral.sqlite3'}):
                with self.assertRaises(RuntimeError):database_path()
    def test_admin_config_closed_by_default(self):
        with patch.dict(os.environ,{},clear=True):self.assertEqual(admin_ids(),frozenset())
        with patch.dict(os.environ,{'ADMIN_IDS':'123, 456'},clear=True):self.assertEqual(admin_ids(),{123,456})
        with patch.dict(os.environ,{'ADMIN_IDS':'@someone'},clear=True):
            with self.assertRaises(ValueError):admin_ids()
    def test_validated_callbacks(self):
        self.assertEqual(classify_button('section:ru:help',bot.DATA,bot.MORE),('section','help'))
        self.assertEqual(classify_button('lang:kk',bot.DATA,bot.MORE),('language','kk'))
        for value in ['section:ru:fake','detail:ru:help:fake','section:zz:help','malicious']:
            self.assertIsNone(classify_button(value,bot.DATA,bot.MORE))


class HandlerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.handlers=[]
        self.app=SimpleNamespace(bot_data={},add_handler=lambda h,group=0:self.handlers.append((group,h)),add_error_handler=lambda h:None)
        with patch.dict(os.environ,{'ADMIN_IDS':'99','STATS_DB_PATH':str(Path(self.temp.name)/'stats.sqlite3')},clear=True):
            setup_analytics(self.app,bot.DATA,bot.MORE)
    async def asyncTearDown(self):self.temp.cleanup()
    def handler(self,name,group=0):
        return next(h.callback for g,h in self.handlers if g==group and name in getattr(h,'commands',()))
    def update(self,user=1,chat='private',text='/start',update_id=1):
        return SimpleNamespace(update_id=update_id,effective_user=SimpleNamespace(id=user,is_bot=False),effective_chat=SimpleNamespace(type=chat),effective_message=SimpleNamespace(text=text,reply_text=AsyncMock(),reply_document=AsyncMock()),callback_query=None)
    def ctx(self,args=None):return SimpleNamespace(args=args or [],bot_data=self.app.bot_data)
    async def test_no_admin_or_group_tracking(self):
        track=self.handler('start',-1)
        await track(self.update(user=99),self.ctx())
        await track(self.update(chat='group',update_id=2),self.ctx())
        r=self.app.bot_data['analytics'].report(date(2020,1,1),date(2030,1,1))
        self.assertEqual(r['total'],0)
    async def test_source_whitelist_and_stats_authorization(self):
        await self.handler('start',-1)(self.update(),self.ctx(['listovki_tc']))
        await self.handler('start',-1)(self.update(update_id=2),self.ctx(['private_untrusted_string']))
        r=self.app.bot_data['analytics'].report(date(2020,1,1),date(2030,1,1))
        self.assertEqual({s[0] for s in r['sources']},{'listovki_tc','other'})
        for user,chat in [(1,'private'),(99,'group')]:
            update=self.update(user=user,chat=chat,text='/stats_csv')
            await self.handler('stats_csv')(update,self.ctx())
            update.effective_message.reply_document.assert_not_awaited()
            self.assertIn('только администраторам',update.effective_message.reply_text.call_args.args[0])
    async def test_admin_csv_and_invalid_date(self):
        update=self.update(user=99,text='/stats_csv')
        await self.handler('stats_csv')(update,self.ctx())
        update.effective_message.reply_document.assert_awaited_once()
        update=self.update(user=99,text='/stats')
        await self.handler('stats')(update,self.ctx(['wrong']))
        self.assertIn('Пример',update.effective_message.reply_text.call_args.args[0])
    async def test_storage_failure_keeps_bot_operable_and_warns(self):
        with patch.object(self.app.bot_data['analytics'],'record',side_effect=sqlite3.OperationalError('disk full')):
            await self.handler('start',-1)(self.update(),self.ctx())
        self.assertTrue(self.app.bot_data['stats_write_failed'])
        update=self.update(user=99,text='/stats')
        await self.handler('stats')(update,self.ctx())
        self.assertEqual(update.effective_message.reply_text.await_count,2)

if __name__=='__main__':unittest.main()

