"""Real signed HTTP requests and isolated SQLite storage; no production users or messages."""
import asyncio
import base64
import hashlib
import hmac
import io
import json
import time
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock,patch
from urllib.parse import urlencode
from aiohttp import web
from aiohttp.test_utils import TestClient,TestServer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine,async_sessionmaker
from PIL import Image
from utils import tg_portal as api
from utils.tg_models import Account,Active,Conversation,Message,Profile,Queue,Report,Session,PortalBase,now

TOKEN='123456789:test-only-token'

class PortalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine=create_async_engine('sqlite+aiosqlite:///:memory:')
        self.factory=async_sessionmaker(self.engine,expire_on_commit=False)
        self.patches=[patch.object(api,'engine',self.engine),patch.object(api,'get_session',self.factory),
                      patch.object(api.config,'BOT_TOKEN',TOKEN),patch.object(api.config,'ADMIN_IDS',[900]),
                      patch.object(api,'_lock',asyncio.Lock())]
        for p in self.patches:p.start()
        api._rates.clear()
        app=web.Application();app['bot']=AsyncMock();api.install_routes(app)
        self.client=TestClient(TestServer(app));await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close();await self.engine.dispose()
        for p in reversed(self.patches):p.stop()

    def sign(self,uid,stamp=None,**extra):
        fields={'auth_date':str(int(time.time()) if stamp is None else stamp),
                'user':json.dumps({'id':uid,'first_name':'Private Telegram name '+str(uid),'username':'private_'+str(uid)},separators=(',',':')),**extra}
        secret=hmac.new(b'WebAppData',TOKEN.encode(),hashlib.sha256).digest()
        digest=hmac.new(secret,'\n'.join(k+'='+v for k,v in sorted(fields.items())).encode(),hashlib.sha256).hexdigest()
        return urlencode({**fields,'hash':digest})

    async def login(self,uid):
        r=await self.client.post('/api/tg/auth',json={'init_data':self.sign(uid)})
        self.assertEqual(r.status,200,await r.text());out=await r.json();self.client.session.cookie_jar.clear()
        return out['token']

    async def request(self,path,token=None,data=None,method=None):
        return await self.client.request(method or ('GET' if data is None else 'POST'),'/api/tg'+path,
            headers={'Authorization':'Bearer '+token} if token else {},json=data if data is not None else None)

    async def consent(self,token):
        self.assertEqual((await self.request('/consent',token,{'adult':True,'rules':True})).status,200)

    async def profile(self,token,**kw):
        data={'alias':'Public alias','age':29,'city':'Amsterdam','province':'nh','bio':'Cinema, coffee and cycling',
              'interests':'Coffee,Cinema','goal':'both','gender':'private','seeking':'any',**kw}
        r=await self.request('/profile',token,data);self.assertEqual(r.status,200,await r.text());return (await r.json())['profile']

    async def paired(self):
        a,b=await self.login(101),await self.login(102)
        for t in [a,b]:await self.consent(t)
        self.assertTrue((await (await self.request('/anonymous/join',a,{'topic':'talk'})).json())['waiting'])
        c=(await (await self.request('/anonymous/join',b,{'topic':'talk'})).json())['conversation']
        return a,b,c

    async def test_initdata_rejects_forgery_expiry_duplicates_and_future(self):
        for raw in [self.sign(11).replace('Private','Tampered'),self.sign(11,int(time.time())-3601),
                    self.sign(11,int(time.time())+90),self.sign(11)+'&auth_date=1','bad','']:
            r=await self.client.post('/api/tg/auth',json={'init_data':raw});self.assertEqual(r.status,401)
        # New signature field participates in the HMAC, not third-party validation rules.
        raw=self.sign(11,signature='base64-public-signature')
        self.assertEqual((await self.client.post('/api/tg/auth',json={'init_data':raw})).status,200)
        self.client.session.cookie_jar.clear()
        self.assertEqual((await self.request('/me')).status,401)

    async def test_account_reused_but_sessions_revoked_on_deletion(self):
        a=await self.login(101);b=await self.login(101)
        async with self.factory() as s:self.assertEqual(len((await s.scalars(select(Account))).all()),1)
        await self.consent(a);await self.profile(a)
        self.assertEqual((await self.request('/account',a,method='DELETE')).status,200)
        self.assertEqual((await self.request('/me',b)).status,401)
        self.assertEqual((await self.request('/people',a)).status,401)
        c=await self.login(101)
        self.assertFalse((await (await self.request('/me',c)).json())['me']['adult'])

    async def test_adult_consent_and_profile_validation(self):
        a=await self.login(1)
        self.assertEqual((await self.request('/anonymous/join',a,{'topic':'talk'})).status,403)
        self.assertEqual((await self.request('/consent',a,{'adult':True,'rules':False})).status,400)
        await self.consent(a)
        for bad in [{'age':17},{'age':True},{'province':{}},{'gender':'unknown'},{'min_age':40,'max_age':20}]:
            data={'alias':'Test','city':'Amsterdam','province':'nh','age':25,'goal':'both',**bad}
            self.assertEqual((await self.request('/profile',a,data)).status,400)
        self.assertEqual((await self.request('/people',a)).status,409)

    async def test_mutual_likes_filtering_and_only_public_fields(self):
        a,b=await self.login(1),await self.login(2)
        for t in [a,b]:await self.consent(t)
        pa=await self.profile(a,alias='Alpha');pb=await self.profile(b,alias='Beta')
        candidates=await (await self.request('/people',a)).json()
        p=candidates['profiles'][0];self.assertEqual(p['alias'],'Beta')
        self.assertFalse({'tg_id','account_id','name','username','seeking','gender'}&set(p))
        first=await (await self.request('/likes',a,{'profile':pb['id'],'liked':True})).json();self.assertIsNone(first['match'])
        c=await (await self.request('/likes',b,{'profile':pa['id'],'liked':True})).json();self.assertTrue(c['match'])
        self.assertEqual((await self.request('/conversations/'+c['match']+'/messages',a,{'text':'Hello','nonce':'testnonce1'})).status,200)
        retry=await (await self.request('/likes',b,{'profile':pa['id'],'liked':True})).json();self.assertEqual(retry['match'],c['match'])
        self.assertEqual((await (await self.request('/people',a)).json())['profiles'],[])

    async def test_preferences_must_match_both_directions_and_hidden_profiles(self):
        a,b=await self.login(1),await self.login(2)
        for t in [a,b]:await self.consent(t)
        await self.profile(a,min_age=40,max_age=60)
        pb=await self.profile(b,age=25)
        self.assertEqual((await (await self.request('/people',a)).json())['profiles'],[])
        self.assertEqual((await self.request('/likes',a,{'profile':pb['id'],'liked':True})).status,404)
        await self.profile(a);await self.profile(b,active=False)
        self.assertEqual((await (await self.request('/people',a)).json())['profiles'],[])

    async def test_anonymous_consent_private_dto_and_foreign_access(self):
        a,b,c=await self.paired();outsider=await self.login(999);await self.consent(outsider)
        self.assertEqual((await self.request('/conversations/'+c,outsider)).status,404)
        self.assertEqual((await self.request('/conversations/'+c+'/accept',outsider,{})).status,404)
        self.assertEqual((await self.request('/conversations/'+c+'/messages',a,{'text':'Hi','nonce':'testnonce1'})).status,409)
        await self.request('/conversations/'+c+'/accept',a,{})
        self.assertEqual((await self.request('/conversations/'+c+'/messages',a,{'text':'Hi','nonce':'testnonce1'})).status,409)
        await self.request('/conversations/'+c+'/accept',b,{})
        await self.request('/conversations/'+c+'/messages',a,{'text':'Hello','nonce':'testnonce1'})
        out=await (await self.request('/conversations/'+c,b)).json()
        self.assertEqual(out['messages'][0]['text'],'Hello');self.assertFalse(out['messages'][0]['mine'])
        raw=json.dumps(out)
        for field in ['tg_id','account_id','sender','username','Private Telegram','profile','photo','alias']:
            self.assertNotIn(field,raw)
        for path,data in [('/block',{'conversation':c}),('/report',{'conversation':c,'reason':'Abuse'})]:
            self.assertEqual((await self.request(path,outsider,data)).status,404)

    async def test_concurrent_queue_requests_never_double_match(self):
        a,b,c=await self.login(1),await self.login(2),await self.login(3)
        for t in [a,b,c]:await self.consent(t)
        responses=await asyncio.gather(*[self.request('/anonymous/join',t,{'topic':'talk'}) for t in [a,a,b,c,b]])
        for r in responses:self.assertEqual(r.status,200)
        async with self.factory() as s:
            pairs=(await s.scalars(select(Conversation))).all();self.assertEqual(len(pairs),1)
            self.assertNotEqual(pairs[0].a,pairs[0].b)
            active=(await s.scalars(select(Active))).all();self.assertEqual(len(active),2)

    async def test_queue_expiration_and_cancellation(self):
        a,b=await self.login(1),await self.login(2)
        for t in [a,b]:await self.consent(t)
        await self.request('/anonymous/join',a,{'topic':'talk'})
        async with self.factory() as s:
            q=(await s.scalars(select(Queue))).first();q.touched_at=now()-timedelta(seconds=100);await s.commit()
        self.assertTrue((await (await self.request('/anonymous/join',b,{'topic':'talk'})).json())['waiting'])
        await self.request('/anonymous/leave',b,{})
        async with self.factory() as s:self.assertEqual(len((await s.scalars(select(Queue))).all()),0)

    async def test_message_idempotency_and_close_blocks_sends(self):
        a,b,c=await self.paired()
        for t in [a,b]:await self.request('/conversations/'+c+'/accept',t,{})
        responses=await asyncio.gather(*[self.request('/conversations/'+c+'/messages',a,{'text':'Once','nonce':'repeatnonce'}) for _ in range(3)])
        ids={(await r.json())['id'] for r in responses};self.assertEqual(len(ids),1)
        self.assertEqual((await self.request('/conversations/'+c+'/messages',a,{'text':'Changed','nonce':'repeatnonce'})).status,409)
        await self.request('/conversations/'+c+'/end',b,{})
        self.assertEqual((await self.request('/conversations/'+c+'/messages',a,{'text':'Late','nonce':'newnonce123'})).status,409)

    async def test_cancel_race_closes_pending_pair_and_stale_pair_expires(self):
        a,b,c=await self.paired()
        await self.request('/anonymous/leave',a,{})
        out=await (await self.request('/conversations/'+c,b)).json()
        self.assertTrue(out['conversation']['closed'])
        await self.request('/anonymous/join',a,{'topic':'talk'})
        second=(await (await self.request('/anonymous/join',b,{'topic':'talk'})).json())['conversation']
        async with self.factory() as s:
            row=await s.get(Conversation,second);row.created_at=now()-timedelta(minutes=6);await s.commit()
        fresh=await self.request('/anonymous/join',a,{'topic':'friends'})
        self.assertEqual(fresh.status,200,await fresh.text())
        self.assertTrue((await fresh.json())['waiting'])
        async with self.factory() as s:self.assertEqual(len((await s.scalars(select(Active))).all()),0)

    async def test_report_blocks_rematching_and_moderation_bans(self):
        a,b,c=await self.paired()
        for t in [a,b]:await self.request('/conversations/'+c+'/accept',t,{})
        await self.request('/conversations/'+c+'/messages',b,{'text':'Reported content','nonce':'reportnonce'})
        await self.request('/report',a,{'conversation':c,'reason':'Threat'})
        self.assertTrue((await (await self.request('/anonymous/join',a,{'topic':'talk'})).json())['waiting'])
        self.assertTrue((await (await self.request('/anonymous/join',b,{'topic':'talk'})).json())['waiting'])
        self.assertEqual((await self.request('/admin/reports',a)).status,403)
        mod=await self.login(900);reports=(await (await self.request('/admin/reports',mod)).json())['reports']
        self.assertEqual(reports[0]['evidence'][0]['text'],'Reported content')
        self.assertEqual((await self.request('/admin/reports/'+str(reports[0]['id']),mod,{'ban_days':7})).status,200)
        self.assertEqual((await self.request('/me',b)).status,403)
        await self.request('/account',b,method='DELETE')
        self.assertEqual((await self.client.post('/api/tg/auth',json={'init_data':self.sign(102)})).status,403)

    async def test_photos_reencode_remove_metadata_and_require_auth(self):
        a,b=await self.login(1),await self.login(2)
        for t in [a,b]:await self.consent(t)
        im=Image.new('RGB',(20,20),'red');buf=io.BytesIO();im.save(buf,format='PNG')
        p=await self.profile(a,photo='data:image/png;base64,'+base64.b64encode(buf.getvalue()).decode())
        path='/profiles/'+p['id']+'/photo'
        self.assertEqual((await self.request(path)).status,401)
        r=await self.request(path,b);self.assertEqual(r.status,200);self.assertEqual(r.content_type,'image/jpeg')
        await self.request('/profile',a,method='DELETE')
        self.assertEqual((await self.request(path,b)).status,404)

    async def test_saved_ownership_and_unsafe_urls(self):
        a,b=await self.login(1),await self.login(2)
        await self.request('/saved',a,{'key':'place:test','title':'Saved','href':'https://example.com','on':True})
        self.assertEqual((await (await self.request('/saved',b)).json())['saved'],[])
        self.assertEqual((await self.request('/saved',a,{'key':'bad','title':'Bad','href':'javascript:alert(1)','on':True})).status,400)
        await self.request('/saved',a,{'key':'place:test','on':False})
        self.assertEqual((await (await self.request('/saved',a)).json())['saved'],[])

    async def test_live_assets_and_menu_configuration(self):
        for path in ['/tg/','/tg/assets/app.js','/tg/assets/places.json','/tg/assets/photos.json']:
            r=await self.client.get(path);self.assertEqual(r.status,200)
        bot=AsyncMock();bot.get_chat_menu_button.return_value=type('Menu',(),{'type':'web_app','web_app':type('Web',(),{'url':api.APP_URL})()})()
        await api.configure_menu(bot);bot.set_chat_menu_button.assert_awaited_once()

if __name__=='__main__':unittest.main()
