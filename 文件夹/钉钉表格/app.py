import argparse
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from threading import Lock
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ROOT = Path(__file__).resolve().parent
NODE = '14lgGw3P8vvGo7peF7ON5K5g85daZ90D'
SHEET, VIEW = 'dv19yqvsgs3oebp3pcjys', 'VsPL8ia'
SOURCE = f'https://alidocs.dingtalk.com/i/nodes/{NODE}?iframeQuery=entrance%3Ddata%26sheetId%3D{SHEET}%26viewId%3D{VIEW}'
ROLES = {'backend': '后端', 'frontend': '前端', 'qa': '测试'}
CST = timezone(timedelta(hours=8))
DEMO_USERS = {'admin': ('安排人', 'admin-demo', True), 'dev': ('研发负责人', 'dev-demo', False),
              'qa': ('测试负责人', 'qa-demo', False)}


class Problem(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def stamp():
    return datetime.now(CST).isoformat(timespec='seconds')


def demo_view():
    rows = [
        ('REQ-101', '采购申请增加成本中心校验', '采购管理', '待评估', '提交时验证成本中心与申请组织是否匹配。'),
        ('REQ-102', '销售订单支持批量关闭', '销售管理', '已评估', '支持按筛选结果批量关闭未发货订单。'),
        ('REQ-103', '库存流水新增导出范围筛选', '库存管理', '待评估', '导出前按仓库和发生日期筛选流水。'),
        ('REQ-104', '应付对账列表优化', '财务管理', '已评估', '优化对账列表字段和默认排序。'),
        ('REQ-105', '供应商档案新增审批状态', '采购管理', '待评估', '列表展示当前审批状态。'),
    ]
    return dict(sheet_id=SHEET, view_id=VIEW, columns=[dict(id=k, name=v) for k, v in
                [('name', '名称'), ('module', '所属模块'), ('phase', '需求状态'), ('priority', '优先级'),
                 ('summary', '需求摘要'), ('backend', '后端负责人'), ('frontend', '前端负责人'), ('qa', '测试负责人')]],
                name_field='name', summary_field='summary', records=[
                    dict(id=i, values=dict(name=n, module=m, phase=p, summary=s, priority='高' if i == 'REQ-101' else '普通',
                                           backend='研发负责人', frontend='研发负责人', qa='测试负责人' if i != 'REQ-103' else ''), link_state='none',
                         url='', owners=dict(backend='dev', frontend='dev', qa='qa' if i != 'REQ-103' else ''))
                    for i, n, m, p, s in rows])


def validated_view(raw):
    try:
        if (raw['sheet_id'], raw['view_id']) != (SHEET, VIEW) or not all(isinstance(raw[k], list) for k in ('columns', 'records')):
            raise ValueError
        columns = [dict(id=c['id'], name=c['name']) for c in raw['columns']]
        if not all(isinstance(x, str) and x for c in columns for x in c.values()):
            raise ValueError
        fields = {c['id'] for c in columns}
        name = raw.get('name_field')
        summary = raw.get('summary_field')
        if len(fields) != len(columns) or any(k is not None and k not in fields for k in (name, summary)):
            raise ValueError
        records, seen = [], set()
        for r in raw['records']:
            ident = r['id']
            if not isinstance(ident, str) or not ident or ident in seen:
                raise ValueError
            seen.add(ident)
            values = {k: r['values'].get(k, '') for k in fields}
            if not all(isinstance(v, str) for v in values.values()):
                raise ValueError
            state, url = (r.get('link_state', 'missing'), r.get('url', '')) if name else ('none', '')
            if state not in {'linked', 'none', 'missing'} or not isinstance(url, str):
                raise ValueError
            if state == 'linked':
                target = urlsplit(url)
                if (target.scheme != 'https' or not target.hostname or target.username or target.password
                        or any(c.isspace() or c == '\\' or ord(c) < 32 for c in url)):
                    raise ValueError
            else:
                url = ''
            owners = {k: v for k, v in r.get('owners', {}).items() if k in ROLES and isinstance(v, str)}
            records.append(dict(id=ident, name=values.get(name) or '未显示名称', values=values, owners=owners,
                                url=url, link_state=state, summary=values.get(summary, '')))
        return columns, records
    except (AssertionError, KeyError, TypeError, ValueError, AttributeError) as exc:
        raise Problem('快照格式无效，或不是配置的工作表与视图') from exc


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class DingTalkRobot:
    def __init__(self, key, secret, code):
        self.key, self.secret, self.code = key, secret, code
        self.lock = Lock()
        self.token = ''
        self.expires = 0
        self.http = build_opener(NoRedirect())

    def post(self, path, body, token=None):
        headers = {'Content-Type': 'application/json'}
        if token:
            headers['x-acs-dingtalk-access-token'] = token
        req = Request('https://api.dingtalk.com/v1.0/' + path, json.dumps(body, ensure_ascii=False).encode(), headers)
        with self.http.open(req, timeout=5) as res:
            payload = json.loads(res.read(128_000))
        if not isinstance(payload, dict):
            raise ValueError('无效钉钉回执')
        return payload

    def access_token(self):
        with self.lock:
            if time.monotonic() >= self.expires:
                result = self.post('oauth2/accessToken', dict(appKey=self.key, appSecret=self.secret))
                token, expires = result.get('accessToken'), result.get('expireIn')
                if not isinstance(token, str) or not token or type(expires) is not int or expires <= 0:
                    raise ValueError('无效应用凭据回执')
                self.token, self.expires = token, time.monotonic() + max(0, expires - 60)
            return self.token

    def send(self, owner, url, count):
        try:
            token = self.access_token()
        except (OSError, ValueError):
            return '发送失败', None
        text = f'你有 {count} 项角色排期待填写。登录后可查看需求原文并提交计划完成日。\n\n[前往填写排期]({url})'
        try:
            reply = self.post('robot/oToMessages/batchSend', dict(robotCode=self.code, userIds=[owner],
                msgKey='sampleMarkdown', msgParam=json.dumps(dict(title='需求排期通知', text=text), ensure_ascii=False)), token)
        except HTTPError as exc:
            exc.close()
            if exc.code in (400, 401, 403, 404, 429):
                if exc.code == 401:
                    with self.lock:
                        self.expires = 0
                return '发送失败', None
            return '待核对', None
        except (OSError, ValueError):
            return '待核对', None
        rejected = [reply.get(k, []) for k in ('invalidStaffIdList', 'flowControlledStaffIdList')]
        if not all(isinstance(x, list) for x in rejected):
            return '待核对', None
        if any(owner in x for x in rejected):
            return '发送失败', None
        receipt = reply.get('processQueryKey')
        return ('已发送', receipt) if isinstance(receipt, str) and receipt and not reply.get('code') else ('待核对', None)


SCHEMA = '''
CREATE TABLE IF NOT EXISTS config(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS records(id TEXT PRIMARY KEY, payload TEXT NOT NULL, active INTEGER NOT NULL, position INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS notices(id TEXT PRIMARY KEY, owner TEXT NOT NULL, status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS notice_receipts(id TEXT PRIMARY KEY REFERENCES notices(id), receipt TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY, record TEXT NOT NULL REFERENCES records(id), role TEXT NOT NULL,
  owner TEXT NOT NULL, state TEXT NOT NULL, date TEXT, notice_id TEXT REFERENCES notices(id), summary TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS active_role ON tasks(record, role) WHERE state != '已撤销';
CREATE TABLE IF NOT EXISTS task_history(id INTEGER PRIMARY KEY, task INTEGER NOT NULL REFERENCES tasks(id),
  actor TEXT NOT NULL, action TEXT NOT NULL, date TEXT, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user_id TEXT NOT NULL, expires TEXT NOT NULL);
'''


class App:
    def __init__(self, db, demo, snapshot, admin_password, robot=None, origin='', gateway='', admins=()):
        self.db, self.demo, self.snapshot = db, demo, snapshot
        self.robot, self.origin, self.gateway, self.admins = robot, origin, gateway, frozenset(admins)
        self.pool = ThreadPoolExecutor(max_workers=4) if robot else None
        self.confirmation_key = secrets.token_bytes(32)
        self.users = DEMO_USERS if demo else {'admin': ('安排人', admin_password, True)}
        db.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as con, con:
            con.executescript(SCHEMA)
            mode = 'robot' if robot else 'demo' if demo else 'snapshot'
            saved_mode = self.get(con, 'mode')
            if saved_mode and saved_mode != mode:
                raise SystemExit('数据库模式不匹配，请使用独立的数据文件。')
            self.put(con, 'mode', mode)
            if demo and not self.get(con, 'synced_at'):
                self.sync(con)
            if robot:
                con.execute("UPDATE notices SET status='待核对' WHERE status='发送中'")

    def connect(self):
        con = sqlite3.connect(self.db, timeout=8)
        con.row_factory = sqlite3.Row
        con.execute('PRAGMA foreign_keys=ON')
        return con

    @staticmethod
    def get(con, key, default=None):
        row = con.execute('SELECT value FROM config WHERE key=?', (key,)).fetchone()
        return json.loads(row['value']) if row else default

    @staticmethod
    def put(con, key, value):
        con.execute('INSERT OR REPLACE INTO config VALUES (?,?)', (key, json.dumps(value, ensure_ascii=False)))

    def person(self, ident):
        name, _, admin = self.users[ident]
        return dict(id=ident, name=name, admin=admin)

    def people(self):
        return [self.person(i) for i, u in self.users.items() if not u[2]]

    def sync(self, con):
        try:
            raw = demo_view() if self.demo else json.loads(self.snapshot.read_text(encoding='utf-8'))
            columns, records = validated_view(raw)
            owner_fields = raw.get('owner_fields', {})
            if self.robot and (not isinstance(owner_fields, dict) or set(owner_fields) != set(ROLES)
                               or any(not isinstance(v, str) or v not in {c['id'] for c in columns} for v in owner_fields.values())
                               or len(set(owner_fields.values())) != len(ROLES)):
                raise Problem('正式模式需要三个人员字段的可见列 ID 映射')
        except (OSError, UnicodeError, ValueError, Problem) as exc:
            self.put(con, 'stale', True)
            raise Problem(str(exc) if isinstance(exc, Problem) else '无法读取指定视图的快照文件') from exc
        old_active = {r['id']: json.loads(r['payload']) for r in con.execute('SELECT id,payload FROM records WHERE active=1')}
        con.execute('UPDATE records SET active=0')
        active = {r['id'] for r in records}
        for ident in old_active.keys() - active:
            con.execute('UPDATE records SET payload=? WHERE id=?', (json.dumps(dict(id=ident, name='记录已移出源视图',
                        values={}, owners={}, url='', link_state='none', summary=''), ensure_ascii=False), ident))
            con.execute('UPDATE tasks SET summary=\'\' WHERE record=?', (ident,))
        if self.get(con, 'summary_field') != raw.get('summary_field'):
            con.execute('UPDATE tasks SET summary=\'\'')
        for pos, r in enumerate(records):
            con.execute('INSERT INTO records VALUES (?,?,1,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,active=1,position=excluded.position',
                        (r['id'], json.dumps(r, ensure_ascii=False), pos))
        self.put(con, 'columns', columns)
        self.put(con, 'name_field', raw.get('name_field'))
        self.put(con, 'owner_fields', owner_fields if isinstance(owner_fields, dict) else {})
        self.put(con, 'summary_field', raw.get('summary_field'))
        self.put(con, 'synced_at', stamp())
        self.put(con, 'stale', False)

    def list_view(self, con):
        by_record = defaultdict(dict)
        histories = defaultdict(lambda: defaultdict(list))
        for entry in con.execute('''SELECT t.record,t.role,h.actor,h.action,h.date,h.at FROM task_history h
                                    JOIN tasks t ON t.id=h.task ORDER BY h.id DESC'''):
            histories[entry['record']][entry['role']].append({k: entry[k] for k in ('actor', 'action', 'date', 'at')})
        for t in con.execute('SELECT t.*, n.status AS notification FROM tasks t LEFT JOIN notices n ON t.notice_id=n.id ORDER BY t.id'):
            by_record[t['record']][t['role']] = {k: t[k] for k in ('id', 'owner', 'state', 'date', 'notification', 'notice_id')}
            by_record[t['record']][t['role']]['history'] = histories[t['record']][t['role']]
        records = []
        for row in con.execute('SELECT * FROM records WHERE active=1 ORDER BY position,id'):
            r = json.loads(row['payload'])
            r.pop('summary', None)
            tasks = by_record[row['id']]
            applicable = [t for t in tasks.values() if t['state'] in {'待填', '已填写'}]
            dates = [t['date'] for t in applicable if t['date']]
            complete = bool(applicable) and len(dates) == len(applicable)
            status = '已齐' if complete else '部分已填' if dates else '待填' if applicable else '已撤销' if any(t['state'] == '已撤销' for t in tasks.values()) else '未发起'
            planned = {role: t['date'] for role, t in tasks.items() if t['state'] == '已填写'}
            qa = planned.get('qa')
            warning = bool(qa and any(planned.get(role, '') > qa for role in ('backend', 'frontend')))
            r.update(tasks=tasks, status=status, finish=max(dates) if complete else None, warning=warning)
            records.append(r)
        notices = [dict(n, url='/?batch=' + n['id']) for n in con.execute('''
            SELECT n.*, count(t.id) AS count FROM notices n JOIN tasks t ON t.notice_id=n.id AND t.state != '已撤销'
            JOIN records r ON r.id=t.record AND r.active=1
            GROUP BY n.id ORDER BY n.rowid DESC''')]
        return dict(columns=self.get(con, 'columns', []), name_field=self.get(con, 'name_field'),
                    records=records, people=self.people(),
                    synced_at=self.get(con, 'synced_at'), stale=self.get(con, 'stale', True), notices=notices,
                    demo=self.demo, live=bool(self.robot), source=SOURCE)

    def plan(self, con, ids):
        if not (self.demo or self.robot):
            raise Problem('只读快照模式不允许正式派单', 403)
        if self.get(con, 'stale', True):
            raise Problem('源视图快照已过期，请先同步', 409)
        if not isinstance(ids, list) or not 1 <= len(ids) <= 500 or not all(isinstance(i, str) and i for i in ids):
            raise Problem('每次请选择 1 至 500 条需求')
        valid, issues, recipients, names = [], [], defaultdict(list), {}
        for rec in dict.fromkeys(ids):
            row = con.execute('SELECT payload FROM records WHERE id=? AND active=1', (rec,)).fetchone()
            if not row:
                issues.append(f'{rec}：已不在源视图')
                continue
            r = json.loads(row['payload'])
            for role, role_name in ROLES.items():
                owner = r['owners'].get(role)
                label = f'{r["name"]} · {role_name}'
                current = con.execute("SELECT owner FROM tasks WHERE record=? AND role=? AND state IN ('待填','已填写')", (rec, role)).fetchone()
                if not owner or owner == '-':
                    issues.append(label + '：源表未填写负责人')
                elif (self.demo and (owner not in self.users or self.users[owner][2])) or (self.robot and not re.fullmatch(r'[A-Za-z0-9_.@-]{1,128}', owner)):
                    issues.append(label + '：无法识别钉钉用户')
                elif current and current['owner'] == owner:
                    issues.append(label + '：已发起，不重复通知')
                else:
                    valid.append((rec, role, owner, r['summary']))
                    recipients[owner].append(label)
                    names[owner] = self.users[owner][0] if self.demo else r['values'].get(self.get(con, 'owner_fields', {}).get(role)) or owner
        counts = Counter(t[1] for t in valid)
        preview = dict(valid=len(valid), issues=issues, records=len({t[0] for t in valid}),
                       counts={role: counts[role] for role in ROLES},
                       recipients=[dict(id=i, name=names[i], items=labels) for i, labels in recipients.items()])
        return valid, preview

    def confirmation(self, con, ids):
        valid, preview = self.plan(con, ids)
        content = json.dumps([valid, preview], ensure_ascii=False, sort_keys=True).encode()
        return valid, dict(preview, confirmation=hmac.digest(self.confirmation_key, content, 'sha256').hex())

    def notice(self, con, owner):
        ident = secrets.token_urlsafe(18)
        con.execute('INSERT INTO notices VALUES (?,?,?)', (ident, owner, '发送中' if self.robot else '演示消息'))
        return ident

    def dispatch(self, con, ids, token, actor):
        valid, preview = self.confirmation(con, ids)
        if not isinstance(token, str) or not token.isascii() or not hmac.compare_digest(token, preview['confirmation']):
            raise Problem('排期内容已变化或未经确认，请重新预览', 409)
        notices = {r['id']: self.notice(con, r['id']) for r in preview['recipients']}
        for rec, role, owner, summary in valid:
            prior = con.execute("SELECT id,date FROM tasks WHERE record=? AND role=? AND state != '已撤销'", (rec, role)).fetchone()
            if prior:
                con.execute("UPDATE tasks SET state='已撤销' WHERE id=?", (prior['id'],))
                self.history(con, prior['id'], actor, '按源表负责人重新发起', prior['date'])
            task = con.execute("INSERT INTO tasks(record,role,owner,state,notice_id,summary) VALUES (?,?,?,'待填',?,?)",
                               (rec, role, owner, notices[owner], summary)).lastrowid
            self.history(con, task, actor, '发起')
        return dict(created=len(valid), issues=preview['issues']), list(notices.values())

    def jobs(self, con, ident):
        return list(con.execute('''SELECT t.record,t.role,t.owner,r.payload FROM tasks t JOIN records r ON r.id=t.record
            WHERE t.notice_id=? AND t.state != '已撤销' AND r.active=1''', (ident,)))

    def send_notice(self, ident):
        with closing(self.connect()) as con, con:
            stale = self.get(con, 'stale', True)
            rows = [] if stale else self.jobs(con, ident)
        valid = [r for r in rows if json.loads(r['payload'])['owners'].get(r['role']) == r['owner']]
        if valid:
            state, receipt = self.robot.send(valid[0]['owner'], self.origin + '/?batch=' + ident, len(valid))
        else:
            state, receipt = ('发送失败' if stale else '已跳过'), None
        with closing(self.connect()) as con, con:
            con.execute("UPDATE notices SET status=? WHERE id=? AND status='发送中'", (state, ident))
            if receipt:
                con.execute('INSERT INTO notice_receipts VALUES (?,?)', (ident, receipt))

    def retry(self, con, ident):
        if not self.robot or not isinstance(ident, str) or self.get(con, 'stale', True):
            raise Problem('当前不能重试通知', 409)
        if not con.execute("UPDATE notices SET status='发送中' WHERE id=? AND status='发送失败'", (ident,)).rowcount:
            raise Problem('只允许重试明确失败的通知', 409)

    @staticmethod
    def history(con, ident, actor, action, value=None):
        con.execute('INSERT INTO task_history(task,actor,action,date,at) VALUES (?,?,?,?,?)', (ident, actor, action, value, stamp()))

    @staticmethod
    def task(con, ident):
        if type(ident) is not int:
            raise Problem('任务编号无效')
        t = con.execute('SELECT * FROM tasks WHERE id=?', (ident,)).fetchone()
        if not t or t['state'] not in {'待填', '已填写'}:
            raise Problem('任务不存在或不可操作', 404)
        return t

    @staticmethod
    def mine(con, actor, batch):
        args = [actor]
        query = "SELECT t.*,r.payload,r.active FROM tasks t JOIN records r ON t.record=r.id WHERE r.active=1 AND t.owner=? AND t.state IN ('待填','已填写')"
        if batch:
            query += ' AND t.notice_id=?'
            args.append(batch)
        tasks = []
        for t in con.execute(query + ' ORDER BY t.id DESC', args):
            r = json.loads(t['payload'])
            if r['owners'].get(t['role']) != actor:
                continue
            tasks.append(dict(id=t['id'], name=r['name'], url=r['url'], link_state=r['link_state'], role=t['role'],
                              date=t['date'], summary=t['summary']))
        return dict(tasks=tasks, today=datetime.now(CST).date().isoformat())

    def submit(self, con, actor, ident, value):
        t = self.task(con, ident)
        record = con.execute('SELECT active,payload FROM records WHERE id=?', (t['record'],)).fetchone()
        if t['owner'] != actor or not record['active'] or json.loads(record['payload'])['owners'].get(t['role']) != actor:
            raise Problem('任务不存在或不可操作', 404)
        try:
            d = date.fromisoformat(value)
            if d.isoformat() != value or d < datetime.now(CST).date():
                raise ValueError
        except (ValueError, TypeError) as exc:
            raise Problem('请选择不早于今天的有效完成日') from exc
        if t['date'] != value:
            con.execute("UPDATE tasks SET state='已填写',date=? WHERE id=?", (value, ident))
            self.history(con, ident, actor, '修改' if t['date'] else '填写', value)
        return dict(ok=True)


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def reply(self, status, content, name='application/json; charset=utf-8', cookie=None):
        data = content if isinstance(content, bytes) else json.dumps(content, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', name)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Frame-Options', 'DENY')
        if cookie:
            self.send_header('Set-Cookie', cookie)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.handle_route(False)

    def do_POST(self):
        self.handle_route(True)

    def handle_route(self, post):
        app = self.server.app
        con = None
        try:
            jobs = []
            identity = None
            if app.robot:
                signature = self.headers.get('X-Schedule-Gateway', '')
                identity = self.headers.get('X-Schedule-User', '')
                if (not hmac.compare_digest(signature.encode(), app.gateway.encode())
                        or not re.fullmatch(r'[A-Za-z0-9_.@-]{1,128}', identity)):
                    raise Problem('仅允许通过公司身份网关访问', 403)
            elif self.headers.get('Host') not in {f'127.0.0.1:{self.server.server_port}', f'localhost:{self.server.server_port}'}:
                raise Problem('请使用本地地址访问', 403)
            target = urlsplit(self.path)
            path = target.path
            if not post and path == '/':
                return self.reply(200, (ROOT / 'index.html').read_bytes(), 'text/html; charset=utf-8')
            if not path.startswith('/api/'):
                raise Problem('页面不存在', 404)
            payload = {}
            if post:
                if self.headers.get_content_type() != 'application/json':
                    raise Problem('只接受 JSON 请求', 415)
                origin = self.headers.get('Origin')
                expected = app.origin if app.robot else 'http://' + self.headers.get('Host', '')
                if (app.robot or origin) and origin != expected:
                    raise Problem('不接受跨站提交', 403)
                try:
                    length = int(self.headers.get('Content-Length', '0'))
                    if not 0 < length <= 512_000:
                        raise ValueError
                    payload = json.loads(self.rfile.read(length))
                    if not isinstance(payload, dict):
                        raise ValueError
                except (ValueError, UnicodeError) as exc:
                    raise Problem('请求格式无效或内容过大') from exc
            cookies = SimpleCookie(self.headers.get('Cookie', ''))
            token = cookies['sid'].value if 'sid' in cookies else ''
            con = app.connect()
            con.execute('BEGIN IMMEDIATE' if post else 'BEGIN')
            s = con.execute('SELECT user_id FROM sessions WHERE token=? AND expires>?', (token, stamp())).fetchone()
            user = (dict(id=identity, name=identity, admin=identity in app.admins) if app.robot
                    else app.person(s['user_id']) if s and s['user_id'] in app.users else None)
            cookie = None
            if not post and path == '/api/session':
                result = dict(user=user, demo=app.demo, live=bool(app.robot))
            elif post and path == '/api/login' and not app.robot:
                ident, password = payload.get('id'), payload.get('password')
                person = app.users.get(ident) if isinstance(ident, str) else None
                if not person or not isinstance(password, str) or not hmac.compare_digest(password.encode(), person[1].encode()):
                    raise Problem('账号或密码不正确', 401)
                con.execute('DELETE FROM sessions WHERE expires<=? OR token=?', (stamp(), token))
                token = secrets.token_urlsafe(32)
                con.execute('INSERT INTO sessions VALUES (?,?,?)', (token, ident, (datetime.now(CST) + timedelta(hours=8)).isoformat(timespec='seconds')))
                result = dict(user=app.person(ident), demo=app.demo)
                cookie = f'sid={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=28800'
            elif post and path == '/api/logout' and not app.robot:
                con.execute('DELETE FROM sessions WHERE token=?', (token,))
                result = dict(ok=True)
                cookie = 'sid=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0'
            else:
                if not user:
                    raise Problem('请先登录', 401)
                if user['admin'] and path not in {'/api/mine', '/api/date'}:
                    if not post and path == '/api/list':
                        result = app.list_view(con)
                    elif post and path == '/api/sync':
                        try:
                            app.sync(con)
                        except Problem:
                            con.commit()
                            raise
                        result = app.list_view(con)
                    elif post and path == '/api/preview':
                        _, result = app.confirmation(con, payload.get('ids'))
                    elif post and path == '/api/dispatch':
                        result, jobs = app.dispatch(con, payload.get('ids'), payload.get('confirmation'), user['id'])
                    elif post and path == '/api/retry':
                        ident = payload.get('id')
                        app.retry(con, ident)
                        jobs, result = [ident], dict(ok=True)
                    else:
                        raise Problem('操作不存在或无权限', 404)
                elif not post and path == '/api/mine':
                    result = app.mine(con, user['id'], parse_qs(target.query).get('batch', [''])[0])
                elif post and path == '/api/date':
                    result = app.submit(con, user['id'], payload.get('id'), payload.get('date'))
                else:
                    raise Problem('操作不存在或无权限', 404)
            con.commit()
            if app.robot:
                for ident in jobs:
                    app.pool.submit(app.send_notice, ident)
            self.reply(200, result, cookie=cookie)
        except Problem as exc:
            if con:
                con.rollback()
            self.reply(exc.status, dict(error=str(exc)))
        except sqlite3.Error:
            if con:
                con.rollback()
            self.reply(HTTPStatus.SERVICE_UNAVAILABLE, dict(error='本地存储暂不可用，请稍后重试'))
        finally:
            if con:
                con.close()

    def log_request(self, code='-', size='-'):
        pass


def main():
    parser = argparse.ArgumentParser(description='钉钉需求排期工具（本地开发版）')
    parser.add_argument('--port', type=int, default=18765)
    parser.add_argument('--db', type=Path, help='本地 SQLite 数据文件')
    parser.add_argument('--snapshot', type=Path, help='仅查看经授权且保留视图结构的本地 JSON 快照；省略则启动演示模式')
    parser.add_argument('--robot', action='store_true', help='使用企业机器人定向发送，要求内网 HTTPS 身份网关')
    args = parser.parse_args()
    demo = args.snapshot is None
    password = os.environ.get('SCHEDULE_ADMIN_PASSWORD', '')
    robot, origin, gateway, admins = None, '', '', []
    if args.robot:
        env = os.environ
        key, secret, code = (env.get(k, '') for k in ('DINGTALK_APP_KEY', 'DINGTALK_APP_SECRET', 'DINGTALK_ROBOT_CODE'))
        origin, gateway = env.get('SCHEDULE_ORIGIN', ''), env.get('SCHEDULE_GATEWAY_SECRET', '')
        admins = [v.strip() for v in env.get('SCHEDULE_ADMINS', '').split(',') if v.strip()]
        if (not args.snapshot or not all((key, secret, code, admins)) or len(gateway) < 32
                or not re.fullmatch(r'https://[A-Za-z0-9.-]+(?::[0-9]+)?', origin)
                or '.' not in urlsplit(origin).hostname or urlsplit(origin).hostname.startswith('127.')):
            parser.error('正式模式需要授权快照、应用凭据、HTTPS 内网域名、网关密钥（至少 32 字符）及管理员钉钉 ID')
        robot = DingTalkRobot(key, secret, code)
    if not demo and not robot and len(password) < 16:
        parser.error('快照模式需要通过 SCHEDULE_ADMIN_PASSWORD 设置至少 16 字符的管理员密码')
    os.umask(0o077)
    db = args.db or Path.home() / '.local/share/dingtalk-schedule' / ('robot.sqlite3' if robot else 'demo.sqlite3' if demo else 'snapshot.sqlite3')
    if not demo and db.resolve() == args.snapshot.resolve():
        parser.error('数据库和快照必须使用不同路径')
    app = App(db, demo, args.snapshot, password, robot, origin, gateway, admins)
    with ThreadingHTTPServer(('127.0.0.1', args.port), Handler) as server:
        server.app = app
        mode = '企业机器人' if robot else '演示' if demo else '只读快照'
        print(f'排期工具：{origin if robot else f"http://127.0.0.1:{server.server_port}/"}（{mode}）', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
