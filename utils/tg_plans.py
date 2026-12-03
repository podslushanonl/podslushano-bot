"""A real event-to-company-to-chat flow. New additive tables, no public contact disclosure."""
import secrets
from datetime import datetime
from zoneinfo import ZoneInfo
from aiohttp import web
from sqlalchemy import delete, func, or_, select
from utils import tg_portal as portal
from utils.tg_models import (Account, ChatContext, Conversation, Meetup, MeetupRequest, Message,
                            Profile, ReadReceipt, now)


def today():
    return datetime.now(ZoneInfo('Europe/Amsterdam')).date().isoformat()


def expired(m):
    if m.ends<today():return True
    return bool(m.when and datetime.fromisoformat(m.when).replace(tzinfo=ZoneInfo('Europe/Amsterdam'))<=datetime.now(ZoneInfo('Europe/Amsterdam')))


async def catalog_event(key):
    from utils.auto_events import load, province_of
    cached=await portal.load_content()
    items=[*cached.get('events',[]),*load()]
    for e in items:
        if e.get('key')==key:
            starts=str(e.get('date') or '')[:10];ends=str(e.get('end') or starts)[:10]
            try:datetime.fromisoformat(starts);datetime.fromisoformat(ends)
            except ValueError:raise portal.Error('Дата события недоступна.',409)
            if ends<today():raise portal.Error('Это событие уже завершилось.',409)
            province=e.get('province') or province_of(city=e.get('city',''))
            if province not in portal.PROVINCES:raise portal.Error('Регион события ещё не определён.',409)
            return {'event_key':key,'title':str(e.get('h') or '')[:180],'url':str(e.get('url') or '')[:2000],
                    'city':str(e.get('city') or '')[:80],'province':province,'starts':starts,'ends':ends}
    raise portal.Error('Событие не найдено. Обновите афишу.',404)


async def ready_profile(s, uid):
    p=await s.get(Profile,uid)
    if not p or not p.active:raise portal.Error('Для участия нужна видимая анкета с именем и возрастом.',409)
    return p


async def dto(s, m, uid):
    p=await s.get(Profile,m.host)
    accepted=await s.scalar(select(func.count()).select_from(MeetupRequest).where(MeetupRequest.meetup_id==m.id,MeetupRequest.state=='accepted'))
    own=await s.get(MeetupRequest,(m.id,uid)) if uid else None
    out={'id':m.id,'title':m.title,'event_key':m.event_key,'url':m.url,'city':m.city,'province':m.province,
         'starts':m.starts,'ends':m.ends,'when':m.when,'meeting':m.meeting,'note':m.note,'capacity':m.capacity,'joined':1+accepted,
         'closed':m.closed or expired(m) or not await eligible_host(s,m),'host':{'alias':p.alias,'id':p.slug,'photo':bool(p.has_photo)} if p else None,'mine':m.host==uid,
         'request':own.state if own else None,'conversation':own.conversation_id if own else None}
    if m.host==uid:
        rows=(await s.scalars(select(MeetupRequest).where(MeetupRequest.meetup_id==m.id,MeetupRequest.state.in_(['pending','accepted'])))).all()
        out['requests']=[]
        for r in rows:
            profile=await s.get(Profile,r.account_id)
            if profile and profile.active and not await portal.blocked(s,uid,r.account_id):
                out['requests'].append({'profile':portal.profile_json(profile),'state':r.state,'conversation':r.conversation_id})
    return out


async def eligible_host(s,m):
    host=await s.get(Account,m.host);profile=await s.get(Profile,m.host)
    return bool(host and host.adult_at and (not host.banned_until or host.banned_until<=now()) and profile and profile.active)


@portal.endpoint
async def listings(request):
    async with portal.get_session() as s:
        uid=0
        try:uid=(await portal.identity(s,request)).id
        except portal.Error as e:
            if e.status!=401:raise
        q=select(Meetup).where(Meetup.closed.is_(False),Meetup.ends>=today()).order_by(Meetup.created_at.desc())
        event=request.query.get('event');province=request.query.get('province')
        if event:q=q.where(Meetup.event_key==event)
        if province:
            if province not in portal.PROVINCES:raise portal.Error('Проверьте регион.')
            q=q.where(Meetup.province==province)
        rows=(await s.scalars(q.limit(60))).all()
        out=[]
        for m in rows:
            if expired(m) or not await eligible_host(s,m) or uid and await portal.blocked(s,uid,m.host):continue
            out.append(await dto(s,m,uid))
    return web.json_response({'ok':True,'meetups':out})


@portal.endpoint
async def detail(request):
    async with portal.get_session() as s:
        uid=0
        try:uid=(await portal.identity(s,request)).id
        except portal.Error as e:
            if e.status!=401:raise
        m=await s.get(Meetup,request.match_info['mid'])
        if not m or not await eligible_host(s,m) or uid and await portal.blocked(s,uid,m.host):raise portal.Error('План недоступен.',404)
        return web.json_response({'ok':True,'meetup':await dto(s,m,uid)})


@portal.endpoint
async def create(request):
    data=await portal.body(request);key=portal.clean(data.get('event_key'),120,True)
    note=portal.clean(data.get('note',''),500);capacity=portal.integer(data.get('capacity',4),2,12)
    event=await catalog_event(key)
    when=portal.clean(data.get('when',''),20,True)
    meeting=portal.clean(data.get('meeting',''),140)
    try:moment=datetime.strptime(when,'%Y-%m-%dT%H:%M').replace(tzinfo=ZoneInfo('Europe/Amsterdam'))
    except ValueError:raise portal.Error('Выберите дату и время встречи.')
    if not event['starts']<=when[:10]<=event['ends'] or moment<=datetime.now(ZoneInfo('Europe/Amsterdam')):raise portal.Error('Выберите будущее время в даты проведения события.')
    event.update(starts=when[:10],ends=when[:10])
    async with portal.mutation() as s:
        a=await portal.identity(s,request,True);await ready_profile(s,a.id);portal.rate(('meetup',a.id),5,3600)
        old=(await s.scalars(select(Meetup).where(Meetup.host==a.id,Meetup.event_key==key,Meetup.when==when,Meetup.closed.is_(False)))).first()
        if old:return web.json_response({'ok':True,'meetup':await dto(s,old,a.id)})
        m=Meetup(id=secrets.token_hex(16),host=a.id,note=note,capacity=capacity,when=when,meeting=meeting,**event);s.add(m);await s.flush()
        out=await dto(s,m,a.id)
    return web.json_response({'ok':True,'meetup':out})


@portal.endpoint
async def mine(request):
    async with portal.get_session() as s:
        a=await portal.identity(s,request,True)
        joined=select(MeetupRequest.meetup_id).where(MeetupRequest.account_id==a.id,MeetupRequest.state.in_(['pending','accepted']))
        rows=(await s.scalars(select(Meetup).where(or_(Meetup.host==a.id,Meetup.id.in_(joined))).order_by(Meetup.created_at.desc()).limit(60))).all()
        out=[await dto(s,m,a.id) for m in rows]
    return web.json_response({'ok':True,'meetups':out})


@portal.endpoint
async def ask(request):
    async with portal.mutation() as s:
        a=await portal.identity(s,request,True);await ready_profile(s,a.id);portal.rate(('meetup-ask',a.id),20)
        m=await s.get(Meetup,request.match_info['mid'])
        if not m or m.closed or expired(m) or m.host==a.id or not await eligible_host(s,m) or await portal.blocked(s,a.id,m.host):raise portal.Error('Набор в эту компанию недоступен.',409)
        r=await s.get(MeetupRequest,(m.id,a.id))
        count=await s.scalar(select(func.count()).select_from(MeetupRequest).where(MeetupRequest.meetup_id==m.id,MeetupRequest.state=='accepted'))
        if count+1>=m.capacity and (not r or r.state!='accepted'):raise portal.Error('В компании уже нет свободных мест.',409)
        if r and r.state=='declined':raise portal.Error('Организатор отклонил эту заявку.',409)
        if not r:r=MeetupRequest(meetup_id=m.id,account_id=a.id);s.add(r)
        elif r.state=='left':r.state='pending';r.conversation_id=None
        await s.flush();out=await dto(s,m,a.id)
    return web.json_response({'ok':True,'meetup':out})


@portal.endpoint
async def decide(request):
    data=await portal.body(request)
    if type(data.get('accept')) is not bool:raise portal.Error('Выберите действие.')
    slug=portal.clean(data.get('profile'),32,True)
    async with portal.mutation() as s:
        a=await portal.identity(s,request,True)
        m=await s.get(Meetup,request.match_info['mid'])
        if not m or m.host!=a.id:raise portal.Error('План недоступен.',404)
        p=(await s.scalars(select(Profile).where(Profile.slug==slug))).first()
        if not p or not p.active or await portal.blocked(s,a.id,p.account_id):raise portal.Error('Анкета недоступна.',404)
        target=await s.get(Account,p.account_id)
        if not target or not target.adult_at or target.banned_until and target.banned_until>now():raise portal.Error('Участник недоступен.',404)
        r=await s.get(MeetupRequest,(m.id,p.account_id))
        if not r or r.state not in ('pending','accepted'):raise portal.Error('Заявка недоступна.',409)
        if data['accept']:
            if m.closed or expired(m):raise portal.Error('Набор завершён.',409)
            await ready_profile(s,a.id)
            if r.state!='accepted':
                count=await s.scalar(select(func.count()).select_from(MeetupRequest).where(MeetupRequest.meetup_id==m.id,MeetupRequest.state=='accepted'))
                if count+1>=m.capacity:raise portal.Error('В компании уже нет свободных мест.',409)
            pair='company:'+m.id+':'+str(p.account_id)
            c=(await s.scalars(select(Conversation).where(Conversation.pair_key==pair))).first()
            if c and c.closed:
                c.pair_key=None
                await s.flush()
                c=None
            if not c:
                c=Conversation(id=secrets.token_hex(16),a=a.id,b=p.account_id,kind='company',pair_key=pair,accepted_a=True,accepted_b=True)
                s.add(c);await s.flush();s.add(ChatContext(conversation_id=c.id,meetup_id=m.id,title=m.title,url=m.url))
            r.state='accepted';r.conversation_id=c.id
        else:
            r.state='declined'
            if r.conversation_id:
                c=await s.get(Conversation,r.conversation_id)
                if c:await portal.close_conversation(s,c)
        await s.flush();out=await dto(s,m,a.id)
    return web.json_response({'ok':True,'meetup':out})


@portal.endpoint
async def leave(request):
    async with portal.mutation() as s:
        a=await portal.identity(s,request,True);r=await s.get(MeetupRequest,(request.match_info['mid'],a.id))
        if not r:raise portal.Error('Заявка не найдена.',404)
        r.state='left'
        if r.conversation_id:
            c=await s.get(Conversation,r.conversation_id)
            if c:await portal.close_conversation(s,c)
    return web.json_response({'ok':True})


@portal.endpoint
async def close(request):
    async with portal.mutation() as s:
        a=await portal.identity(s,request,True);m=await s.get(Meetup,request.match_info['mid'])
        if not m or m.host!=a.id:raise portal.Error('План недоступен.',404)
        m.closed=True
    return web.json_response({'ok':True})


@portal.endpoint
async def read(request):
    data=await portal.body(request);upto=portal.integer(data.get('upto'),0,2**53-1)
    async with portal.mutation() as s:
        a=await portal.identity(s,request,True);c=await portal.conversation(s,request,a)
        last=await s.scalar(select(func.max(Message.id)).where(Message.conversation_id==c.id)) or 0
        r=await s.get(ReadReceipt,(c.id,a.id))
        if not r:r=ReadReceipt(conversation_id=c.id,account_id=a.id,last_id=0);s.add(r)
        r.last_id=max(r.last_id,min(upto,last))
    return web.json_response({'ok':True})


def install_routes(app):
    for method,path,handler in [('GET','/meetups',listings),('GET','/meetups/mine',mine),('POST','/meetups',create),
       ('GET','/meetups/{mid}',detail),('POST','/meetups/{mid}/request',ask),('POST','/meetups/{mid}/decide',decide),
       ('POST','/meetups/{mid}/leave',leave),('POST','/meetups/{mid}/close',close),('POST','/conversations/{cid}/read',read)]:
        app.router.add_route(method,portal.PREFIX+path,handler)
