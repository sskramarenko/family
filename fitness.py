import asyncio, datetime as dt, html, io, json, os, re, secrets, sqlite3, subprocess, time
from pathlib import Path
from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
from aiogram.utils.web_app import safe_parse_webapp_init_data
from aiohttp import web
from PIL import Image, ImageOps

TZ=dt.timezone(dt.timedelta(hours=3))
def today():
    return dt.datetime.now(TZ).date()

def parse(text,names,now):
    s=text.casefold().replace(',', '.')
    def one(pattern):
        hits=re.findall(pattern,s,re.M)
        if len(hits)!=1:
            raise ValueError('Неоднозначные данные')
        return hits[0]
    aliases=names if isinstance(names,dict) else {n:n for n in names}
    matches=[n for n,label in aliases.items() if re.search(r'(?m)^[ \t]*'+re.escape(label.casefold())+r'[ \t]*$',s)]
    if len(matches)!=1:
        raise ValueError('Нужно точное имя')
    dates=re.findall(r'\b\d{2}\.\d{2}\.\d{4}\b',s)
    months='января февраля марта апреля мая июня июля августа сентября октября ноября декабря'.split()
    days=[dt.datetime.strptime(d,'%d.%m.%Y').date() for d in dates]
    for d,m,y in re.findall(r'\b(\d{1,2}) +('+'|'.join(months)+r')\b(?: +(\d{4}))?',s):
        year=int(y or now.year)
        day=dt.date(year,months.index(m)+1,int(d))
        if not y and day>now:
            day=day.replace(year=year-1)
        days.append(day)
    if len(days)!=1 or not now-dt.timedelta(days=now.weekday()+7)<=days[0]<now:
        raise ValueError('Нужна дата с понедельника прошлой недели по вчера')
    k=km=p=None
    try:
        fact,goal=one(r'\bподвижность\s+(\d{1,4})(?:\s*/\s*(\d{1,4}))?\s*ккал\b')
        k=int(fact)
        if goal and int(goal):
            p=round(k*100/int(goal),2)
    except ValueError:
        pass
    try:
        p=float(one(r'\bподвижность\s+(?:\d+(?:\s*/\s*\d+)?\s*ккал\s+)?(\d{1,4}(?:\.\d+)?)\s*%'))
    except ValueError:
        pass
    try:
        km=float(one(r'\b(?:расстояние|дистанция)\s+(\d{1,3}(?:\.\d{1,2})?)\s*км\b'))
    except ValueError:
        pass
    if k is km is p is None:
        raise ValueError('Не видны подписи и единицы')
    return matches[0],days[0].isoformat(),k,km,p

def photo_parse(text,roster,now,caption):
    if not caption:
        return parse(text,roster,now)
    if not re.fullmatch(r'\d{2}\.\d{2}\.\d{4}',caption):
        raise ValueError()
    if re.search(r'\d{2}\.\d{2}\.\d{4}|\b\d{1,2} +[а-я]+я\b',text,re.I):
        row=parse(text,roster,now)
        if row[1]!=dt.datetime.strptime(caption,'%d.%m.%Y').date().isoformat():
            raise ValueError()
        return row
    labels=dict(roster) if isinstance(roster,dict) else {n:n for n in roster}
    for n in labels:
        if re.search(r'(?im)^\s*'+re.escape(n)+r'\s*$',text):
            labels[n]=n
    text=re.sub(r'(?i)дистанция\s+\d[ \d]*?\s+(\d+[.,]\d+\s*км)',r'Дистанция \1',text)
    return parse(caption+'\n'+text,labels,now)

def ocr(raw):
    im=Image.open(io.BytesIO(raw),formats=['JPEG','PNG'])
    if im.width*im.height>14000000:
        raise ValueError()
    im=ImageOps.grayscale(im)
    if im.resize((1,1)).getpixel((0,0))<120:
        im=ImageOps.invert(im)
    buf=io.BytesIO()
    im.save(buf,'PNG')
    return subprocess.run(['tesseract','stdin','stdout','-l','rus+eng','--psm','6'],
        input=buf.getvalue(),capture_output=True,timeout=25,check=True).stdout.decode()

class Store:
    def __init__(self,path):
        self.db=sqlite3.connect(path,isolation_level=None)
        self.q=self.db.execute
        self.q('CREATE TABLE IF NOT EXISTS scores(n TEXT,d TEXT,k REAL,km REAL,p REAL,PRIMARY KEY(n,d))')
        self.q('CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY,status TEXT)')
    def save(self,r):
        self.q('INSERT INTO scores VALUES(?,?,?,?,?) ON CONFLICT(n,d) DO UPDATE SET k=coalesce(excluded.k,k),km=coalesce(excluded.km,km),p=coalesce(excluded.p,p)',r)
    def rows(self,names,start,end):
        return [r for r in self.q('SELECT * FROM scores WHERE d BETWEEN ? AND ? ORDER BY d',(start,end)) if r[0] in names]
    def claim(self,key):
        return self.q("INSERT OR IGNORE INTO events VALUES(?,'pending')",(key,)).rowcount==1
    def done(self,key):
        self.q("UPDATE events SET status='sent' WHERE id=?",(key,))

def import_checked(store,path,names):
    if not path.exists():
        return
    data=json.loads(path.read_text(encoding='utf-8-sig'))
    checked=[]
    for n,d,k,goal,km in data:
        if n not in names or not 1<=goal<=9999 or not 0<=k<=9999 or not 0<=km<=999 or not 1<=(today()-dt.date.fromisoformat(d)).days<=14:
            raise ValueError('Invalid verified record')
        checked.append((n,d,k,km,round(100*k/goal,2)))
    store.q('BEGIN IMMEDIATE')
    try:
        for r in checked:
            store.q('INSERT OR IGNORE INTO scores VALUES(?,?,?,?,?)',r)
        store.q('COMMIT')
    except Exception:
        store.q('ROLLBACK')
        raise
    path.rename(path.with_suffix('.processed'))

def post(rows,names):
    lines=['Кто молодец за вчера']
    for i,unit in enumerate([' ккал',' км','% цели'],2):
        vals=[(r[i],r[0]) for r in rows if r[i] is not None]
        if vals:
            best=max(v for v,n in vals)
            lines.append(('🔥 ','👟 ','🎯 ')[i-2]+' и '.join(html.escape(n) for v,n in vals if v==best)+' — '+f'{best:g}'.replace('.',',')+unit)
    if len(lines)==1:
        return None
    if len(rows)<len(names) or any(None in r for r in rows):
        lines.append('Данные неполные. Пропуски не учитывались.')
    return '\n'.join(lines)

async def install(dp,bot):
    owner=int(os.environ['FIT_OWNER'])
    group=int(os.getenv('FIT_GROUP') or os.environ['ALLOWED_CHATS'])
    url=os.environ['FIT_URL'].rstrip('/')
    roster=json.loads(os.environ.get('FIT_NAMES','[]'))
    names=list(roster)
    viewers=set(json.loads(os.environ.get('FIT_VIEWERS','[]')))|{owner}
    live=os.getenv('FIT_CONSENT')=='yes' and bool(names)
    publish=live and os.getenv('FIT_POST')=='yes'
    store=Store('/app/data/fitness.sqlite3')
    if live:
        try:
            import_checked(store,Path('/app/data/fitness-checked.json'),names)
        except Exception:
            import logging
            logging.error('Fitness import failed')
    router=Router()
    pending={}
    def keyboard(*buttons):
        return InlineKeyboardMarkup(inline_keyboard=[list(buttons)])
    launch=keyboard(InlineKeyboardButton(text='Семейный рейтинг',web_app=WebAppInfo(url=url+'/')))
    me=await bot.get_me()
    link=keyboard(InlineKeyboardButton(text='Открыть рейтинг',url='https://t.me/'+me.username+'?start=fitness'))
    async def allowed(uid):
        if uid!=owner and (not live or (uid not in viewers and os.getenv('FIT_GROUP_VIEW')!='yes')):
            return False
        try:
            return (await bot.get_chat_member(group,uid)).status in ('creator','administrator','member')
        except Exception:
            return False
    @router.message(F.chat.type=='private',F.text.regexp(r'^/(fitness|start fitness)$'))
    async def start(m):
        if await allowed(m.from_user.id):
            await m.answer('Семейный рейтинг' if live else 'Демо · вымышленные данные',reply_markup=launch)
        else:
            await m.answer('Не удалось подтвердить доступ к семейному рейтингу.')
    @router.message(F.chat.type=='private',F.from_user.id==owner,Command('fitcheck'))
    async def manual(m):
        if not live or not await allowed(owner):
            return
        try:
            _,n,d,ratio,distance=m.text.split()
            if n not in names or not re.fullmatch(r'\d{1,4}/[1-9]\d{0,3}',ratio) or not re.fullmatch(r'\d{1,3}([.,]\d{1,2})?',distance):
                raise ValueError()
            row=parse(f'{n}\n{d}\nПодвижность {ratio} ккал\nДистанция {distance} км',[n],today())
            if None in row:
                raise ValueError()
        except ValueError:
            return await m.answer('Проверьте имя, дату и числа. Формат /fitcheck Имя ДД.ММ.ГГГГ факт/цель км')
        await offer(m,row)
    @router.message(F.chat.type=='private',F.from_user.id==owner,F.photo)
    async def photo(m):
        if not live or not await allowed(owner):
            return await m.answer('Импорт выключен.')
        try:
            pic=m.photo[-1]
            if not pic.file_size or pic.file_size>8000000:
                raise ValueError()
            raw=await bot.download(pic)
            row=photo_parse(await asyncio.to_thread(ocr,raw.getvalue()),roster,today(),(m.caption or '').strip())
        except Exception:
            return await m.answer('Не удалось прочитать имя, дату или показатели. Если выделен только день недели, пришлите фото с подписью ДД.ММ.ГГГГ. Для ручной сверки /fitcheck Имя ДД.ММ.ГГГГ факт/цель км. Ничего не записано.')
        await offer(m,row,'Проверьте дату из подписи и выбранный день на снимке.\n' if m.caption else '')
    async def offer(m,row,prompt=''):
        key=secrets.token_hex(10)
        pending.clear()
        pending[key]=(time.time()+600,row)
        text=' · '.join(html.escape(str(x)) if x is not None else '—' for x in row)
        await m.answer(prompt+'Имя · дата · ккал · км · % цели\n'+text+'\nПрочерки сохраняют ранее введённые значения.',reply_markup=keyboard(
            InlineKeyboardButton(text='Верно',callback_data='fit:y'+key),InlineKeyboardButton(text='Отмена',callback_data='fit:n'+key)))
    @router.callback_query(F.from_user.id==owner,F.data.startswith('fit:'))
    async def confirm(c):
        item=pending.pop(c.data[5:],None)
        if not item or item[0]<time.time() or not live or not await allowed(owner):
            return await c.answer('Запрос устарел')
        if c.data[4]=='y':
            store.save(item[1])
            await c.message.edit_text('Записано',reply_markup=launch)
        else:
            await c.message.edit_text('Отменено')
        await c.answer()
    async def api(req):
        try:
            init=safe_parse_webapp_init_data(bot.token,(await req.text()))
            if not 0<=time.time()-init.auth_date.timestamp()<600 or not await allowed(init.user.id):
                raise ValueError()
        except Exception:
            raise web.HTTPForbidden()
        return web.json_response(dict(live=live,names=names if live else [],today=str(today()),
            rows=store.rows(names,'',str(today())) if live else []),headers={'Cache-Control':'no-store'})
    async def index(req):
        return web.FileResponse(Path(__file__).with_name('fitness.html'))
    app=web.Application(client_max_size=16384)
    app.router.add_get('/',index)
    app.router.add_post('/api',api)
    runner=web.AppRunner(app,access_log=None)
    await runner.setup()
    await web.TCPSite(runner,'0.0.0.0',int(os.getenv('PORT','8080'))).start()
    dp.include_router(router)
    async def tick(now):
        d=str(now.date()-dt.timedelta(days=1))
        if (10,15)<=(now.hour,now.minute)<(12,0) and store.claim('check'+d):
            gaps=[]
            for i in range(1,8):
                day=str(now.date()-dt.timedelta(days=i))
                ok={r[0] for r in store.rows(names,day,day) if None not in r}
                missing=[html.escape(n) for n in names if n not in ok]
                if missing:
                    gaps.append(day+' '+', '.join(missing))
            if gaps:
                await bot.send_message(owner,'Нужны снимки в личку до 12:00 МСК\n'+'\n'.join(gaps))
            store.done('check'+d)
        if publish and now.hour==12 and now.minute==0 and store.claim('post'+d):
            msg=post(store.rows(names,d,d),names)
            if msg:
                await bot.send_message(group,msg,reply_markup=link)
            else:
                await bot.send_message(owner,'Нет данных за '+d+'. Пост пропущен.')
            store.done('post'+d)
        if publish and (now.hour,now.minute)>(12,0) and store.claim('post'+d):
            await bot.send_message(owner,'В 12:00 бот был недоступен. Пост за '+d+' пропущен.')
            store.done('post'+d)
    async def loop():
        while live:
            try:
                await tick(dt.datetime.now(TZ))
                for key, in store.q("SELECT id FROM events WHERE status='pending'").fetchall():
                    await bot.send_message(owner,'Не подтверждена отправка '+key+'. Проверьте чат. Повтора не будет.')
                    store.done(key)
            except Exception:
                import logging
                logging.warning('Fitness task failed')
            await asyncio.sleep(15)
    asyncio.create_task(loop())
