"""Telegram Mini App: verified sessions, explicit profiles, consent-based and anonymous chats."""
from __future__ import annotations
import asyncio
import base64
import hashlib
import hmac
import io
import json
import logging
import re
import secrets
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import timedelta
from functools import wraps
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import aiohttp
from aiohttp import web
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MenuButtonWebApp, WebAppInfo
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import delete, func, or_, select, text
from sqlalchemy.orm import undefer
import config
from database.db import engine, get_session
from utils.tg_models import (Account, Active, Ban, Block, Choice, Conversation, Message, PortalBase,
                             Profile, Queue, Report, Saved, Session, ChatContext, ReadReceipt, Meetup, MeetupRequest, EventInterest, now)

log = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[1]
PREFIX = '/api/tg'
APP_URL = config.TELEGRAM_APP_URL
PROVINCES = {'gr','fr','dr','ov','fl','ge','ut','nh','zh','ze','nb','li'}
TOPICS = {'life','friends','dating','talk'}
GENDERS = {'woman','man','other','private'}
_lock = asyncio.Lock()
_rates = defaultdict(deque)
_content_cache = {'at': 0, 'data': {}}
_menu_ready = False
router = Router(name='telegram_portal')


class Error(Exception):
    def __init__(self, message, status=400):
        self.message, self.status = message, status


def endpoint(fn):
    @wraps(fn)
    async def wrapped(request):
        try:
            response = await fn(request)
        except Error as exc:
            response = web.json_response({'ok':False,'error':exc.message}, status=exc.status)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response
    return wrapped


async def body(request):
    data = bytearray()
    async for chunk in request.content.iter_chunked(8192):
        data.extend(chunk)
        if len(data)>400000:
            raise Error('Слишком большой запрос.',413)
    try:
        obj=json.loads(data)
        if not isinstance(obj,dict): raise ValueError()
        return obj
    except (ValueError, UnicodeError):
        raise Error('Проверьте данные запроса.')


def rate(key, limit, seconds=60):
    clock=time.monotonic()
    if len(_rates)>10000:
        for k in list(_rates):
            if not _rates[k] or _rates[k][-1]<clock-3600: _rates.pop(k,None)
    q=_rates[key]
    while q and q[0]<clock-seconds: q.popleft()
    if len(q)>=limit: raise Error('Слишком часто. Подождите немного.',429)
    q.append(clock)


@asynccontextmanager
async def mutation():
    # One database-wide transaction lock also protects multiple workers/restarts.
    async with _lock:
        async with get_session() as session:
            if session.bind.dialect.name=='postgresql':
                await session.execute(text('SELECT pg_advisory_xact_lock(85015420)'))
            yield session
            await session.commit()


def validate_init_data(raw, token, clock=None):
    if not token or not isinstance(raw,str) or not 1<=len(raw)<=16000: raise Error('Откройте приложение из Telegram.',401)
    try:
        pairs=parse_qsl(raw,keep_blank_values=True,strict_parsing=True)
        fields=dict(pairs)
        if len(fields)!=len(pairs): raise ValueError()
        digest=fields.pop('hash')
        if not re.fullmatch('[a-fA-F0-9]{64}',digest): raise ValueError()
        secret=hmac.new(b'WebAppData',token.encode(),hashlib.sha256).digest()
        check='\n'.join(f'{k}={v}' for k,v in sorted(fields.items()))
        expected=hmac.new(secret,check.encode(),hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected,digest.lower()): raise ValueError()
        stamp=int(fields['auth_date']); clock=time.time() if clock is None else clock
        if not -30<=clock-stamp<=3600: raise ValueError()
        user=json.loads(fields['user'])
        if not isinstance(user,dict) or type(user.get('id')) is not int or not 0<user['id']<2**53 or user.get('is_bot'): raise ValueError()
        return user
    except (KeyError,ValueError,TypeError,UnicodeError):
        raise Error('Вход устарел. Закройте и снова откройте приложение из бота.',401)


def ban_digest(tg_id):
    return hmac.new(config.BOT_TOKEN.encode(),f'tgportal-ban:{tg_id}'.encode(),hashlib.sha256).hexdigest()


async def identity(session, request, adult=False, allow_banned=False):
    auth=request.headers.get('Authorization','')
    token=auth[7:] if auth.startswith('Bearer ') else request.cookies.get('tgportal_session','')
    if not token or len(token)>100: raise Error('Откройте приложение через кнопку в боте.',401)
    login=await session.get(Session,hashlib.sha256(token.encode()).hexdigest())
    if not login or login.expires_at<=now(): raise Error('Войдите заново через Telegram.',401)
    account=await session.get(Account,login.account_id)
    if not account: raise Error('Войдите заново.',401)
    if not allow_banned and account.banned_until and account.banned_until>now(): raise Error('Доступ к общению ограничен модератором.',403)
    if adult and not account.adult_at: raise Error('Подтвердите возраст 18+ и правила общения.',403)
    return account


def profile_json(p, own=False):
    if not p: return None
    data={'id':p.slug,'alias':p.alias,'age':p.age,'city':p.city,'province':p.province,'bio':p.bio,
          'interests':p.interests,'goal':p.goal,'photo':bool(p.has_photo)}
    if own: data.update(active=p.active,gender=p.gender,seeking=p.seeking,min_age=p.min_age,max_age=p.max_age)
    return data


async def me_data(session, account):
    p=await session.get(Profile,account.id)
    return {'name':account.name,'adult':bool(account.adult_at),'profile':profile_json(p,True),
            'admin':account.tg_id in config.ADMIN_IDS}


@endpoint
async def auth(request):
    rate(('auth',request.remote),30,3600)
    data=await body(request)
    user=validate_init_data(data.get('init_data'),config.BOT_TOKEN)
    async with mutation() as s:
        ban=await s.get(Ban,ban_digest(user['id']))
        if ban and ban.until>now(): raise Error('Доступ ограничен модератором.',403)
        a=(await s.scalars(select(Account).where(Account.tg_id==user['id']))).first()
        if not a:
            a=Account(tg_id=user['id'],name=str(user.get('first_name') or 'Участник')[:80]);s.add(a);await s.flush()
        if a.banned_until and a.banned_until>now(): raise Error('Доступ ограничен модератором.',403)
        token=secrets.token_urlsafe(32)
        s.add(Session(digest=hashlib.sha256(token.encode()).hexdigest(),account_id=a.id,expires_at=now()+timedelta(days=7)))
        await s.execute(delete(Session).where(Session.expires_at<now()))
        out={'ok':True,'token':token,'me':await me_data(s,a)}
    r=web.json_response(out)
    r.set_cookie('tgportal_session',token,secure=request.url.scheme=='https' or request.headers.get('X-Forwarded-Proto')=='https',
                 httponly=True,samesite='Lax',path='/api/tg',max_age=604800)
    return r


@endpoint
async def me(request):
    async with get_session() as s:
        a=await identity(s,request)
        return web.json_response({'ok':True,'me':await me_data(s,a)})


async def load_content():
    if time.monotonic()-_content_cache['at']>600:
        site=(config.WP_URL or config.SITE_URL or 'https://www.podslushano.nl').rstrip('/')
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as client:
                async with client.get(site+'/wp-json/pn/v1/app') as response:
                    response.raise_for_status()
                    raw=await response.json()
            if not isinstance(raw,dict):raise ValueError()
            fields={'news':['id','h','lead','date','link','img','cat'], 'events':['key','h','s','date','time','end','venue','addr','city','province','price','url','img'],
                    'jobs':['id','title','company','city','url']}
            data={kind:[{k:str(row.get(k) or '')[:3000] for k in keys} for row in (raw.get(kind) or [])[:200] if isinstance(row,dict)] for kind,keys in fields.items()}
            _content_cache.update(at=time.monotonic(),data=data)
        except Exception:
            log.warning('Telegram portal content source unavailable')
    from utils.tg_catalog import approved
    data = dict(_content_cache['data'])
    own = approved()['community_events']
    keys = {e['key'] for e in own}
    data['events'] = own + [e for e in data.get('events', []) if e.get('key') not in keys]
    return data


@endpoint
async def content(request):
    return web.json_response({'ok':True,**await load_content()})


@endpoint
async def consent(request):
    data=await body(request)
    if data.get('adult') is not True or data.get('rules') is not True: raise Error('Подтвердите возраст и правила.')
    async with mutation() as s:
        a=await identity(s,request);a.adult_at=now()
    return web.json_response({'ok':True})


def clean(value, maximum, required=False):
    if not isinstance(value,str) or len(value)>maximum or '\x00' in value: raise Error('Проверьте длину и формат полей.')
    value=value.strip()
    if required and not value: raise Error('Заполните обязательные поля.')
    return value


def integer(value, low, high):
    if type(value) is not int or not low<=value<=high: raise Error('Проверьте числовые поля.')
    return value


def photo_bytes(raw):
    if raw is None: return None
    if not isinstance(raw,str) or len(raw)>350000: raise Error('Слишком большое фото.')
    try:
        if not re.match(r'^data:image/(?:jpeg|png|webp);base64,',raw): raise ValueError()
        content=base64.b64decode(raw.split(',',1)[1],validate=True)
        with Image.open(io.BytesIO(content)) as image:
            if image.width*image.height>16000000: raise ValueError()
            image=ImageOps.exif_transpose(image).convert('RGB');image.thumbnail((900,900))
            out=io.BytesIO();image.save(out,format='JPEG',quality=82)
            if out.tell()>250000: raise ValueError()
            return out.getvalue()
    except (ValueError,OSError,UnidentifiedImageError,Image.DecompressionBombError):
        raise Error('Выберите другое фото: JPG, PNG или WebP до 250 КБ.')


@endpoint
async def profile(request):
    data=await body(request)
    alias=clean(data.get('alias'),40,True);city=clean(data.get('city'),80,True)
    bio=clean(data.get('bio',''),500);interests=clean(data.get('interests',''),300)
    age=integer(data.get('age'),18,99);low=integer(data.get('min_age',18),18,99);high=integer(data.get('max_age',99),low,99)
    province=data.get('province');goal=data.get('goal');gender=data.get('gender','private');seeking=data.get('seeking','any')
    if not all(isinstance(x,str) for x in (province,goal,gender,seeking)) or province not in PROVINCES or goal not in {'friends','dating','both'} or gender not in GENDERS or seeking not in GENDERS|{'any'}: raise Error('Проверьте предпочтения и город.')
    if type(data.get('active',True)) is not bool: raise Error('Проверьте видимость анкеты.')
    photo=photo_bytes(data.get('photo')) if 'photo' in data else None
    async with mutation() as s:
        a=await identity(s,request,True)
        rate(('profile',a.id),10)
        p=await s.get(Profile,a.id)
        if not p: p=Profile(account_id=a.id,slug=secrets.token_hex(12));s.add(p)
        for k,v in {'alias':alias,'city':city,'province':province,'age':age,'bio':bio,'interests':interests,
                    'goal':goal,'gender':gender,'seeking':seeking,'min_age':low,'max_age':high,'active':data.get('active',True),'updated_at':now()}.items(): setattr(p,k,v)
        if 'photo' in data:p.photo=photo;p.has_photo=bool(photo)
        await s.flush();out=profile_json(p,True)
        if not p.active:await s.execute(delete(Queue).where(Queue.account_id==a.id))
    return web.json_response({'ok':True,'profile':out})


async def blocked(s, a, b):
    return (await s.scalars(select(Block).where(or_((Block.src==a)&(Block.dst==b),(Block.src==b)&(Block.dst==a))))).first() is not None


def compatible(a,b):
    return (a.min_age<=b.age<=a.max_age and b.min_age<=a.age<=b.max_age
            and (a.seeking=='any' or a.seeking==b.gender) and (b.seeking=='any' or b.seeking==a.gender)
            and (a.goal=='both' or b.goal=='both' or a.goal==b.goal))


@endpoint
async def people(request):
    async with get_session() as s:
        a=await identity(s,request,True);mine=await s.get(Profile,a.id)
        if not mine or not mine.active:raise Error('Создайте и включите анкету для подбора.',409)
        query=select(Profile).join(Account,Account.id==Profile.account_id).where(Profile.active.is_(True),Profile.account_id!=a.id,
            or_(Account.banned_until.is_(None),Account.banned_until<=now())).order_by(Profile.updated_at.desc())
        province=request.query.get('province','')
        if province:
            if province not in PROVINCES:raise Error('Проверьте провинцию.')
            query=query.where(Profile.province==province)
        goal=request.query.get('goal','')
        if goal:
            if goal not in {'friends','dating'}:raise Error('Проверьте формат.')
            query=query.where(Profile.goal.in_([goal,'both']))
        choices=set((await s.scalars(select(Choice.dst).where(Choice.src==a.id))).all())
        block_rows=(await s.scalars(select(Block).where(or_(Block.src==a.id,Block.dst==a.id)))).all()
        hidden={b.dst if b.src==a.id else b.src for b in block_rows}|choices
        candidates=(await s.scalars(query.limit(300))).all()
        out=[profile_json(p) for p in candidates if p.account_id not in hidden and compatible(mine,p)][:30]
    return web.json_response({'ok':True,'profiles':out})


@endpoint
async def photo(request):
    async with get_session() as s:
        a=await identity(s,request,True)
        p=(await s.scalars(select(Profile).options(undefer(Profile.photo)).where(Profile.slug==request.match_info['slug']))).first()
        if not p or not p.active or not p.photo or (p.account_id!=a.id and await blocked(s,a.id,p.account_id)):raise Error('Фото недоступно.',404)
        target=await s.get(Account,p.account_id)
        if not target or target.banned_until and target.banned_until>now():raise Error('Фото недоступно.',404)
        return web.Response(body=p.photo,content_type='image/jpeg')


async def close_conversation(s,c):
    c.closed=True;c.closed_at=now()
    await s.execute(delete(Active).where(Active.conversation_id==c.id))


async def conversation(s,request,a):
    c=await s.get(Conversation,request.match_info.get('cid',''))
    if not c or a.id not in (c.a,c.b):raise Error('Диалог недоступен.',404)
    return c


def other(c,me):return c.b if c.a==me else c.a


async def chat_json(s,c,uid):
    data={'id':c.id,'kind':c.kind,'topic':c.topic,'closed':c.closed,
          'accepted':c.accepted_a if uid==c.a else c.accepted_b,
          'peer_accepted':c.accepted_b if uid==c.a else c.accepted_a,
          'title':'Анонимный собеседник'}
    if c.kind in ('dating','company'):
        p=await s.get(Profile,other(c,uid));data['title']=p.alias if p else 'Анкета удалена'
    context=await s.get(ChatContext,c.id) if c.kind=='company' else None
    if context:data['context']={'meetup_id':context.meetup_id,'title':context.title,'url':context.url}
    # No peer account id, Telegram id, avatar or profile in anonymous DTOs.
    return data


@endpoint
async def like(request):
    data=await body(request)
    clean(data.get('profile'),32,True)
    if type(data.get('liked')) is not bool:raise Error('Проверьте действие.')
    async with mutation() as s:
        a=await identity(s,request,True);rate(('like',a.id),60)
        mine=await s.get(Profile,a.id)
        p=(await s.scalars(select(Profile).where(Profile.slug==data.get('profile')))).first()
        if not mine or not mine.active or not p or not p.active or p.account_id==a.id or not compatible(mine,p) or await blocked(s,a.id,p.account_id):raise Error('Анкета недоступна.',404)
        target=await s.get(Account,p.account_id)
        if not target or target.banned_until and target.banned_until>now():raise Error('Анкета недоступна.',404)
        choice=await s.get(Choice,(a.id,p.account_id))
        if not choice:choice=Choice(src=a.id,dst=p.account_id,liked=data['liked']);s.add(choice)
        else:choice.liked=data['liked']
        reverse=await s.get(Choice,(p.account_id,a.id));match=None
        if choice.liked and reverse and reverse.liked:
            key='dating:'+':'.join(str(x) for x in sorted([a.id,p.account_id]))
            c=(await s.scalars(select(Conversation).where(Conversation.pair_key==key))).first()
            if not c:
                c=Conversation(id=secrets.token_hex(16),a=a.id,b=p.account_id,kind='dating',pair_key=key,accepted_a=True,accepted_b=True)
                s.add(c);await s.flush()
            if not c.closed:match=c.id
    return web.json_response({'ok':True,'match':match})


@endpoint
async def chats(request):
    async with get_session() as s:
        a=await identity(s,request,True)
        rows=(await s.scalars(select(Conversation).where(or_(Conversation.a==a.id,Conversation.b==a.id)).order_by(Conversation.created_at.desc()).limit(50))).all()
        out=[]
        for c in rows:
            item=await chat_json(s,c,a.id)
            last=(await s.scalars(select(Message).where(Message.conversation_id==c.id).order_by(Message.id.desc()).limit(1))).first()
            receipt=await s.get(ReadReceipt,(c.id,a.id))
            unread=await s.scalar(select(func.count()).select_from(Message).where(Message.conversation_id==c.id,Message.sender!=a.id,Message.id>(receipt.last_id if receipt else 0)))
            item.update(preview=last.text[:100] if last else '',last_at=last.created_at.isoformat()+'Z' if last else c.created_at.isoformat()+'Z',unread=unread)
            out.append(item)
        out.sort(key=lambda x:x['last_at'],reverse=True)
    return web.json_response({'ok':True,'conversations':out})


@endpoint
async def chat(request):
    try:after=max(0,int(request.query.get('after','0')))
    except ValueError:raise Error('Проверьте номер сообщения.')
    async with get_session() as s:
        a=await identity(s,request,True);c=await conversation(s,request,a)
        rows=(await s.scalars(select(Message).where(Message.conversation_id==c.id,Message.id>after).order_by(Message.id).limit(100))).all()
        out={'ok':True,'conversation':await chat_json(s,c,a.id),'messages':[
            {'id':m.id,'mine':m.sender==a.id,'text':m.text,'at':m.created_at.isoformat()+'Z'} for m in rows]}
    return web.json_response(out)


@endpoint
async def accept(request):
    async with mutation() as s:
        a=await identity(s,request,True);c=await conversation(s,request,a)
        if c.closed or await blocked(s,a.id,other(c,a.id)):raise Error('Диалог завершён.',409)
        if a.id==c.a:c.accepted_a=True
        else:c.accepted_b=True
    return web.json_response({'ok':True})


@endpoint
async def send(request):
    data=await body(request);message=clean(data.get('text'),1500,True);nonce=clean(data.get('nonce'),64,True)
    if not re.fullmatch(r'[a-zA-Z0-9_-]{8,64}',nonce):raise Error('Проверьте идентификатор сообщения.')
    async with mutation() as s:
        a=await identity(s,request,True);c=await conversation(s,request,a)
        if c.closed or not c.accepted_a or not c.accepted_b or await blocked(s,a.id,other(c,a.id)):raise Error('Оба участника должны согласиться на диалог.',409)
        old=(await s.scalars(select(Message).where(Message.conversation_id==c.id,Message.sender==a.id,Message.nonce==nonce))).first()
        if old:
            if old.text!=message:raise Error('Этот запрос уже использован.',409)
            return web.json_response({'ok':True,'id':old.id})
        rate(('send',a.id),30)
        m=Message(conversation_id=c.id,sender=a.id,nonce=nonce,text=message);s.add(m);await s.flush();mid=m.id
    return web.json_response({'ok':True,'id':mid})


@endpoint
async def end(request):
    async with mutation() as s:
        a=await identity(s,request,True);c=await conversation(s,request,a);await close_conversation(s,c)
    return web.json_response({'ok':True})


@endpoint
async def join(request):
    data=await body(request);topic=data.get('topic');province=data.get('province','')
    if not isinstance(topic,str) or not isinstance(province,str) or topic not in TOPICS or province not in PROVINCES|{''}:raise Error('Выберите тему и регион.')
    async with mutation() as s:
        a=await identity(s,request,True);rate(('queue',a.id),30)
        active=await s.get(Active,a.id)
        if active:
            c=await s.get(Conversation,active.conversation_id)
            if c and not c.closed and not (c.accepted_a and c.accepted_b) and c.created_at<now()-timedelta(minutes=5):
                await close_conversation(s,c)
            if c and not c.closed:return web.json_response({'ok':True,'conversation':c.id,'waiting':False})
            if active in s:await s.delete(active)
            await s.flush()
        await s.execute(delete(Queue).where(Queue.touched_at<now()-timedelta(seconds=90)))
        own=await s.get(Queue,a.id)
        if not own:own=Queue(account_id=a.id,topic=topic,province=province);s.add(own)
        own.topic=topic;own.province=province;own.touched_at=now()
        candidates=(await s.scalars(select(Queue).where(Queue.account_id!=a.id,Queue.topic==topic,
            or_(Queue.province=='',Queue.province==province) if province else text('1=1')).order_by(Queue.touched_at).limit(100))).all()
        match=None
        for q in candidates:
            peer=await s.get(Account,q.account_id)
            if not peer or not peer.adult_at or peer.banned_until and peer.banned_until>now() or await s.get(Active,q.account_id) or await blocked(s,a.id,q.account_id):continue
            c=Conversation(id=secrets.token_hex(16),a=q.account_id,b=a.id,kind='anonymous',topic=topic)
            s.add(c);await s.flush()
            s.add_all([Active(account_id=a.id,conversation_id=c.id),Active(account_id=q.account_id,conversation_id=c.id)])
            await s.flush();await s.execute(delete(Queue).where(Queue.account_id.in_([a.id,q.account_id])))
            match=c.id;break
    return web.json_response({'ok':True,'waiting':not bool(match),'conversation':match})


@endpoint
async def leave(request):
    async with mutation() as s:
        a=await identity(s,request,True);await s.execute(delete(Queue).where(Queue.account_id==a.id))
        active=await s.get(Active,a.id)
        if active:
            c=await s.get(Conversation,active.conversation_id)
            if c and not c.closed and not (c.accepted_a and c.accepted_b):await close_conversation(s,c)
    return web.json_response({'ok':True})


async def block_pair(s,a,b):
    if not await s.get(Block,(a,b)):s.add(Block(src=a,dst=b))
    requests=(await s.scalars(select(MeetupRequest).join(Meetup,Meetup.id==MeetupRequest.meetup_id).where(or_((Meetup.host==a)&(MeetupRequest.account_id==b),(Meetup.host==b)&(MeetupRequest.account_id==a))))).all()
    for request in requests:request.state='blocked'
    rows=(await s.scalars(select(Conversation).where(or_((Conversation.a==a)&(Conversation.b==b),(Conversation.a==b)&(Conversation.b==a)),Conversation.closed.is_(False)))).all()
    for c in rows:await close_conversation(s,c)


@endpoint
async def report(request):
    data=await body(request);reason=clean(data.get('reason',''),500,True)
    clean(data.get('conversation') or data.get('profile'),32,True)
    async with mutation() as s:
        a=await identity(s,request,True);rate(('report',a.id),5,3600)
        evidence=[]
        if data.get('conversation'):
            c=await s.get(Conversation,data['conversation'])
            if not c or a.id not in (c.a,c.b):raise Error('Диалог недоступен.',404)
            target=other(c,a.id)
            rows=(await s.scalars(select(Message).where(Message.conversation_id==c.id).order_by(Message.id.desc()).limit(20))).all()
            evidence=[{'text':m.text,'reported':m.sender==target,'at':m.created_at.isoformat()} for m in reversed(rows)]
        else:
            p=(await s.scalars(select(Profile).where(Profile.slug==data.get('profile')))).first()
            if not p or p.account_id==a.id:raise Error('Анкета недоступна.',404)
            target=p.account_id;evidence=[{'profile':profile_json(p)}]
        s.add(Report(reporter=a.id,target=target,reason=reason,evidence=json.dumps(evidence,ensure_ascii=False)))
        await block_pair(s,a.id,target)
    return web.json_response({'ok':True})


@endpoint
async def block(request):
    data=await body(request)
    clean(data.get('conversation'),32,True)
    async with mutation() as s:
        a=await identity(s,request,True)
        c=await s.get(Conversation,data.get('conversation',''))
        if not c or a.id not in (c.a,c.b):raise Error('Диалог недоступен.',404)
        await block_pair(s,a.id,other(c,a.id))
    return web.json_response({'ok':True})


@endpoint
async def saved(request):
    data=await body(request) if request.method=='POST' else None
    async with mutation() as s:
        a=await identity(s,request)
        if data is not None:
            rate(('saved',a.id),60)
            key=clean(data.get('key'),160,True);row=await s.get(Saved,(a.id,key))
            if type(data.get('on')) is not bool:raise Error('Проверьте действие.')
            if not data['on']:
                if row:await s.delete(row)
            else:
                title=clean(data.get('title'),150,True);href=clean(data.get('href',''),2000)
                if href and urlsplit(href).scheme not in ('https','http'):raise Error('Недопустимая ссылка.')
                payload=json.dumps({'key':key,'title':title,'href':href},ensure_ascii=False)
                if row:row.payload=payload
                else:
                    count=await s.scalar(select(func.count()).select_from(Saved).where(Saved.account_id==a.id))
                    if count>=200:raise Error('В избранном уже 200 записей. Удалите ненужные.',409)
                    s.add(Saved(account_id=a.id,key=key,payload=payload))
        await s.flush()
        rows=(await s.scalars(select(Saved).where(Saved.account_id==a.id).limit(200))).all()
        out=[json.loads(r.payload) for r in rows]
    return web.json_response({'ok':True,'saved':out})


@endpoint
async def delete_profile(request):
    async with mutation() as s:
        a=await identity(s,request,allow_banned=True)
        await s.execute(delete(Profile).where(Profile.account_id==a.id))
        await s.execute(delete(MeetupRequest).where(MeetupRequest.account_id==a.id))
        for m in (await s.scalars(select(Meetup).where(Meetup.host==a.id))).all():m.closed=True
        await s.execute(delete(Choice).where(or_(Choice.src==a.id,Choice.dst==a.id)))
        rows=(await s.scalars(select(Conversation).where(or_(Conversation.a==a.id,Conversation.b==a.id),Conversation.kind.in_(['dating','company']),Conversation.closed.is_(False)))).all()
        for c in rows:await close_conversation(s,c)
    return web.json_response({'ok':True})


@endpoint
async def delete_account(request):
    async with mutation() as s:
        a=await identity(s,request,allow_banned=True)
        rows=(await s.scalars(select(Conversation).where(or_(Conversation.a==a.id,Conversation.b==a.id)))).all()
        for c in rows:
            await close_conversation(s,c)
            await s.execute(delete(Message).where(Message.conversation_id==c.id))
        for cls,expr in [(Profile,Profile.account_id==a.id),(Saved,Saved.account_id==a.id),(Session,Session.account_id==a.id),
                         (EventInterest,EventInterest.account_id==a.id),(Queue,Queue.account_id==a.id),(ReadReceipt,ReadReceipt.account_id==a.id),(MeetupRequest,MeetupRequest.account_id==a.id),(Choice,or_(Choice.src==a.id,Choice.dst==a.id))]:await s.execute(delete(cls).where(expr))
        # Reports retain only the already disclosed moderation evidence for 30 days.
        # Ban's keyed digest prevents account deletion from bypassing a moderator ban.
        for m in (await s.scalars(select(Meetup).where(Meetup.host==a.id))).all():m.closed=True
        a.name='';a.tg_id=-a.id;a.adult_at=None
    r=web.json_response({'ok':True});r.del_cookie('tgportal_session',path='/api/tg');return r


async def admin(s,request):
    a=await identity(s,request)
    if a.tg_id not in config.ADMIN_IDS:raise Error('Раздел доступен модератору.',403)
    return a


@endpoint
async def reports(request):
    async with get_session() as s:
        await admin(s,request)
        rows=(await s.scalars(select(Report).where(Report.state=='open').order_by(Report.created_at).limit(50))).all()
        out=[{'id':r.id,'reason':r.reason,'evidence':json.loads(r.evidence),'at':r.created_at.isoformat()} for r in rows]
    return web.json_response({'ok':True,'reports':out})


@endpoint
async def moderate(request):
    data=await body(request);days=data.get('ban_days',0)
    integer(days,0,3650)
    try:rid=int(request.match_info['rid'])
    except ValueError:raise Error('Проверьте жалобу.')
    async with mutation() as s:
        await admin(s,request);r=await s.get(Report,rid)
        if not r:raise Error('Жалоба не найдена.',404)
        if days:
            a=await s.get(Account,r.target)
            if a:
                a.banned_until=now()+timedelta(days=days)
                digest=ban_digest(a.tg_id);b=await s.get(Ban,digest)
                if b:b.until=a.banned_until
                else:s.add(Ban(digest=digest,until=a.banned_until))
                p=await s.get(Profile,a.id)
                if p:p.active=False
                await s.execute(delete(Queue).where(Queue.account_id==a.id))
                rows=(await s.scalars(select(Conversation).where(or_(Conversation.a==a.id,Conversation.b==a.id),Conversation.closed.is_(False)))).all()
                for c in rows:await close_conversation(s,c)
        r.state='banned' if days else 'reviewed'
    return web.json_response({'ok':True})


async def cleanup_data(app):
    while True:
        try:
            async with mutation() as s:
                abandoned=(await s.scalars(select(Conversation).where(Conversation.kind=='anonymous',Conversation.closed.is_(False),
                    or_(Conversation.accepted_a.is_(False),Conversation.accepted_b.is_(False)),Conversation.created_at<now()-timedelta(minutes=5)))).all()
                for c in abandoned:await close_conversation(s,c)
                await s.execute(delete(Queue).where(Queue.touched_at<now()-timedelta(seconds=90)))
                await s.execute(delete(Session).where(Session.expires_at<now()))
                await s.execute(delete(EventInterest).where(EventInterest.created_at<now()-timedelta(days=30)))
                await s.execute(delete(Ban).where(Ban.until<now()))
                expired=select(Conversation.id).where(Conversation.closed_at<now()-timedelta(hours=24),Conversation.kind=='anonymous')
                await s.execute(delete(Message).where(Message.conversation_id.in_(expired)))
                await s.execute(delete(Message).where(Message.created_at<now()-timedelta(days=30)))
                await s.execute(delete(Report).where(Report.created_at<now()-timedelta(days=30)))
        except Exception:log.exception('Telegram portal retention failed')
        await asyncio.sleep(60)


async def initialize(app):
    async with engine.begin() as conn:await conn.run_sync(PortalBase.metadata.create_all)


async def lifecycle(app):
    await initialize(app)
    task=asyncio.create_task(cleanup_data(app))
    yield
    task.cancel()
    try:await task
    except asyncio.CancelledError:pass


async def configure_menu(bot):
    global _menu_ready
    button=MenuButtonWebApp(text='Открыть приложение',web_app=WebAppInfo(url=APP_URL))
    await bot.set_chat_menu_button(menu_button=button)
    check=await bot.get_chat_menu_button()
    if check.type!='web_app' or check.web_app.url!=APP_URL:raise RuntimeError('Mini App menu not acknowledged')
    _menu_ready = True
    log.info('Telegram portal menu configured')


@router.message(F.chat.type=='private',F.text.regexp(r'^/start(?:@\w+)?\s+(?:portal(?:_(?:city|people|chats|me))?|plan_[a-f0-9]{32})$'))
@router.message(F.chat.type=='private',Command('app'))
async def launch(message):
    payload=message.text.split(maxsplit=1)[1] if ' ' in message.text else 'portal'
    url=APP_URL+('?plan='+payload[5:] if payload.startswith('plan_') else '?view='+payload[7:] if payload.startswith('portal_') else '')
    await message.answer('<b>podslushano.nl — ваше приложение в Нидерландах</b>\n\nВыберите город, найдите событие и компанию. Знакомства, ваши планы и переписка — внутри приложения.\n\nНажмите кнопку ниже. В следующий раз приложение можно открыть через кнопку рядом с полем сообщения или команду /app.',
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='Открыть приложение',web_app=WebAppInfo(url=url))]]))


@endpoint
async def health(request):
    async with engine.connect() as conn:await conn.execute(select(Account.id).limit(1))
    return web.json_response({'ok':True,'version':'2.2.0','telegram_auth':True,'portal':True,'profiles':True,'anonymous_chat':True,'menu_ready':_menu_ready})


async def deer_asset(request):
    return web.FileResponse(ROOT/'brand/logo/legacy/logo-deer.webp')


async def page(request):
    return web.FileResponse(ROOT/'static/tg-portal/index.html',headers={
        'Cache-Control':'no-cache','Referrer-Policy':'strict-origin-when-cross-origin',
        'Content-Security-Policy':"default-src 'self'; script-src 'self' https://telegram.org 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https: http:; font-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'self' https://web.telegram.org https://*.telegram.org"})


def install_routes(app):
    from utils.tg_plans import install_routes as install_plans
    from utils.tg_catalog import install_routes as install_catalog
    install_plans(app)
    install_catalog(app)
    app.cleanup_ctx.append(lifecycle)
    app.router.add_get('/tg',page);app.router.add_get('/tg/',page)
    app.router.add_static('/tg/assets/',ROOT/'static/tg-portal')
    app.router.add_static('/tg/fonts/',ROOT/'brand/fonts')
    app.router.add_get('/tg/brand/deer.webp', deer_asset)
    routes=[('GET','/status',health),('GET','/content',content),('POST','/auth',auth),('GET','/me',me),('POST','/consent',consent),
            ('POST','/profile',profile),('DELETE','/profile',delete_profile),('DELETE','/account',delete_account),
            ('GET','/people',people),('GET','/profiles/{slug}/photo',photo),('POST','/likes',like),
            ('GET','/conversations',chats),('GET','/conversations/{cid}',chat),('POST','/conversations/{cid}/accept',accept),
            ('POST','/conversations/{cid}/messages',send),('POST','/conversations/{cid}/end',end),
            ('POST','/anonymous/join',join),('POST','/anonymous/leave',leave),('POST','/report',report),('POST','/block',block),
            ('GET','/saved',saved),('POST','/saved',saved),('GET','/admin/reports',reports),('POST','/admin/reports/{rid}',moderate)]
    for method,path,handler in routes:app.router.add_route(method,PREFIX+path,handler)
