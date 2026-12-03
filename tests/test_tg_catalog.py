"""Catalog and registration regressions; network and Telegram delivery are mocked."""
import asyncio
import hashlib
import hmac
import json
import time
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from utils import tg_portal as portal, tg_catalog as catalog
from utils.tg_models import PortalBase


class CatalogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine=create_async_engine('sqlite+aiosqlite:///:memory:')
        self.factory=async_sessionmaker(self.engine,expire_on_commit=False)
        self.patches=[patch.object(portal,'engine',self.engine),patch.object(portal,'get_session',self.factory),
            patch.object(portal.config,'BOT_TOKEN','test-catalog-token'),patch.object(portal.config,'ADMIN_IDS',[900]),
            patch.object(portal,'_lock',asyncio.Lock()),patch.object(catalog,'today',lambda:'2026-12-03'),
            patch.object(catalog,'translate_pending',AsyncMock())]
        for p in self.patches:p.start()
        portal._rates.clear()
        app=web.Application();self.bot=AsyncMock();app['bot']=self.bot;portal.install_routes(app)
        self.client=TestClient(TestServer(app));await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close();await self.engine.dispose()
        for p in reversed(self.patches):p.stop()

    async def login(self,uid):
        fields={'auth_date':str(int(time.time())),'user':json.dumps({'id':uid,'first_name':'Test user'})}
        secret=hmac.new(b'WebAppData',portal.config.BOT_TOKEN.encode(),hashlib.sha256).digest()
        digest=hmac.new(secret,'\n'.join(k+'='+v for k,v in sorted(fields.items())).encode(),hashlib.sha256).hexdigest()
        r=await self.client.post('/api/tg/auth',json={'init_data':urlencode({**fields,'hash':digest})})
        self.assertEqual(r.status,200);d=await r.json();self.client.session.cookie_jar.clear();return d['token']

    async def request(self,path,token=None,data=None,method=None):
        return await self.client.request(method or ('GET' if data is None else 'POST'),'/api/tg'+path,
            headers={'Authorization':'Bearer '+token} if token else {},json=data if data is not None else None)

    def payload(self,**more):
        return {'event_key':'pnl-kino-2026-12-12','name':'Guest','note':'One place, please','contact_consent':True,**more}

    async def test_registration_needs_login_and_explicit_contact_consent(self):
        self.assertEqual((await self.request('/event-interests',data=self.payload())).status,401)
        t=await self.login(101)
        self.assertEqual((await self.request('/event-interests',t,self.payload(contact_consent=False))).status,400)
        self.assertEqual((await self.request('/event-interests',t,self.payload(event_key='invented'))).status,409)
        self.assertEqual((await self.request('/event-interests',t,self.payload(name=''))).status,400)
        self.bot.send_message.assert_not_called()

    async def test_registration_is_private_idempotent_and_not_a_paid_booking(self):
        t=await self.login(101)
        for _ in range(2):
            r=await self.request('/event-interests',t,self.payload());self.assertEqual(r.status,200);self.assertEqual((await r.json())['state'],'pending')
        self.bot.send_message.assert_awaited_once()
        other=await self.login(102)
        self.assertEqual((await (await self.request('/event-interests',other)).json())['interests'],[])
        self.assertEqual((await self.request('/admin/event-interests',t)).status,403)
        admin=await self.login(900)
        rows=(await (await self.request('/admin/event-interests',admin)).json())['interests']
        self.assertEqual(len(rows),1);self.assertEqual(rows[0]['tg_id'],'101')
        self.assertNotIn('tg_id',(await (await self.request('/event-interests',t)).json())['interests'][0])

    async def test_failed_notification_does_not_lose_request_and_deletion_removes_it(self):
        t=await self.login(101);self.bot.send_message.side_effect=RuntimeError('offline')
        self.assertEqual((await self.request('/event-interests',t,self.payload())).status,200)
        self.assertEqual(len((await (await self.request('/event-interests',t)).json())['interests']),1)
        self.assertEqual((await self.request('/account',t,method='DELETE')).status,200)
        admin=await self.login(900)
        self.assertEqual((await (await self.request('/admin/event-interests',admin)).json())['interests'],[])

    async def test_localized_catalog_preserves_authoritative_source_fields(self):
        seed=catalog.approved()['translations'];key=next(iter(seed));row=seed[key]
        event={'key':key,'h':row['original_h'],'s':row['original_s'],'date':'2026-12-05','city':'Groningen','province':'gr','url':'https://example.com/source','price':'€8'}
        own=catalog.approved()['community_events']
        with patch.object(portal,'load_content',AsyncMock(return_value={'events':own,'news':[],'jobs':[]})),patch('utils.auto_events.load',return_value=[event]):
            data=await catalog.catalog_data()
        translated=next(e for e in data['events'] if e['key']==key)
        self.assertEqual(translated['date'],event['date']);self.assertEqual(translated['price'],'€8');self.assertEqual(translated['url'],event['url'])
        self.assertEqual(translated['h'],row['h']);self.assertEqual(len([e for e in data['events'] if e.get('community')]),2)
        self.assertIsNone(catalog.localize({**event,'s':'Completely changed English description'}))

    async def test_full_gazetteer_and_private_meeting_address(self):
        data=json.loads((portal.ROOT/'static/tg-portal/towns.json').read_text())
        self.assertEqual(data['total'],len(data['towns']));self.assertGreater(data['total'],2400)
        self.assertEqual(len({t['id'] for t in data['towns']}),data['total'])
        self.assertIn('Oss',{t['name'] for t in data['towns']})
        evening=next(e for e in catalog.approved()['community_events'] if e['city']=='Boxtel')
        self.assertIn('лично',evening['addr']);self.assertNotRegex(evening['addr'],r'\d{4}\s?[A-Z]{2}')

    async def test_article_parser_never_returns_executable_markup(self):
        self.assertEqual(catalog.plain('<script>steal()</script><p>Текст &amp; смысл</p>'),'Текст & смысл')
        self.assertIsNone(catalog.localize({'key':'bad','h':'Political conference Russia','s':'Описание на русском'}))


if __name__=='__main__':unittest.main()
