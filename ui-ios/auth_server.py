# -*- coding: utf-8 -*-
"""校园网认证后端

给界面提供本地 HTTP 接口，做三件事：

1. 真实认证：探测网络 → 找认证页 → 向 ePortal 提交账号密码 → 保持心跳
2. 凭据存储：账号与密码都用 Windows DPAPI 加密后落盘（只能本机本用户解开）
3. 状态同步：界面轮询 /api/state 拿到阶段、结果与失败原因

只监听 127.0.0.1，且用一次性 token 做同源校验，其他进程拿不到接口。
"""
import base64
import ctypes
import json
import os
import re
import socket
import ssl
import subprocess
import threading
import time
import http.client
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_DIR_NAME = 'CampusNetIOS'
CRED_FILE = 'auth.json'
TOKEN = base64.urlsafe_b64encode(os.urandom(18)).decode('ascii').rstrip('=')

PROBES = [
    'http://connect.rom.miui.com/generate_204',
    'http://www.gstatic.com/generate_204',
    'http://204.ustc.edu.cn',
]

_LOCK = threading.Lock()
_AUTH_THREAD = None

STATE = {
    'phase': 'idle',        # idle | connecting | connected | failed
    'stage': '',            # net | portal | submit | done
    'message': '',
    'kind': '',             # network | credential | service | locked | arrears
    'ip': '',
    'ssid': '',
    'purl': '',
    'since': 0.0,
    'user': '',
}

# 认证成功后服务器给的会话信息，用于心跳保活
SESSION = {'userIndex': '', 'interval': 0, 'purl': '', 'ip': '', 'beat': 0.0}

# 由界面下发的运行参数
SETTINGS = {'check_interval': 20, 'auto_reconnect': True}


# ============================================================
# DPAPI：账号密码加密落盘
# ============================================================
class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ('cbData', ctypes.c_uint32),
        ('pbData', ctypes.POINTER(ctypes.c_char)),
    ]


_crypt32 = None
_dll_lock = threading.Lock()


def _load_crypt32():
    global _crypt32
    if _crypt32 is None:
        with _dll_lock:
            if _crypt32 is None:
                try:
                    dll = ctypes.WinDLL('crypt32', use_last_error=True)
                    protect = dll.CryptProtectData
                    protect.restype = ctypes.c_bool
                    protect.argtypes = [
                        ctypes.POINTER(_DATA_BLOB),      # pDataIn
                        ctypes.c_wchar_p,                # szDataDescr
                        ctypes.POINTER(_DATA_BLOB),      # pOptionalEntropy
                        ctypes.c_void_p,                 # pvReserved
                        ctypes.c_void_p,                 # pPromptStruct
                        ctypes.c_uint32,                 # dwFlags
                        ctypes.POINTER(_DATA_BLOB),      # pDataOut
                    ]
                    unprotect = dll.CryptUnprotectData
                    unprotect.restype = ctypes.c_bool
                    unprotect.argtypes = [
                        ctypes.POINTER(_DATA_BLOB),      # pDataIn
                        ctypes.c_void_p,                 # ppszDataDescr
                        ctypes.POINTER(_DATA_BLOB),      # pOptionalEntropy
                        ctypes.c_void_p,                 # pvReserved
                        ctypes.c_void_p,                 # pPromptStruct
                        ctypes.c_uint32,                 # dwFlags
                        ctypes.POINTER(_DATA_BLOB),      # pDataOut
                    ]
                    _crypt32 = (protect, unprotect)
                except Exception:
                    _crypt32 = (False, False)
    return _crypt32


def _blob(data):
    raw = bytes(data or b'')
    if not raw:
        return _DATA_BLOB(0, None), None
    buf = ctypes.create_string_buffer(raw)
    blob = _DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    return blob, buf


def _take(blob):
    try:
        if not blob or not blob.cbData:
            return b''
        return ctypes.string_at(blob.pbData, blob.cbData)
    finally:
        if blob and blob.pbData:
            try:
                ctypes.windll.kernel32.LocalFree(blob.pbData)
            except Exception:
                pass


def encrypt(text):
    """明文 -> 'dpapi:<base64>'；不可用时返回 ''（调用方降级）"""
    if not text:
        return ''
    protect, _ = _load_crypt32()
    if not protect:
        return ''
    blob_in, keep = _blob(text.encode('utf-8'))
    blob_out = _DATA_BLOB()
    ok = protect(ctypes.byref(blob_in), 'CampusNet', None, None, None, 0x1,
                 ctypes.byref(blob_out))
    if not ok:
        return ''
    raw = _take(blob_out)
    return 'dpapi:' + base64.b64encode(raw).decode('ascii')


def decrypt(text):
    if not text:
        return ''
    if not text.startswith('dpapi:'):
        return text
    _protect, unprotect = _load_crypt32()
    if not unprotect:
        return ''
    try:
        raw = base64.b64decode(text[6:])
    except Exception:
        return ''
    blob_in, keep = _blob(raw)
    blob_out = _DATA_BLOB()
    ok = unprotect(ctypes.byref(blob_in), None, None, None, None, 0x1,
                   ctypes.byref(blob_out))
    if not ok:
        return ''
    try:
        return _take(blob_out).decode('utf-8', 'ignore')
    except Exception:
        return ''


# ============================================================
# 凭据存储
# ============================================================
def _data_dir():
    base = os.environ.get('LOCALAPPDATA') or os.path.expanduser('~')
    path = os.path.join(base, APP_DIR_NAME)
    try:
        os.makedirs(path)
    except OSError:
        pass
    return path


def _cred_path():
    return os.path.join(_data_dir(), CRED_FILE)


def load_creds():
    """返回 {'user':..., 'password':..., 'remember':bool, 'auto':bool}"""
    try:
        with open(_cred_path(), 'r', encoding='utf-8') as f:
            raw = json.load(f)
    except Exception:
        return {}
    pwd = decrypt(raw.get('password') or '')
    user = decrypt(raw.get('user') or '')
    return {
        'user': user,
        'password': pwd,
        'remember': bool(raw.get('remember')),
        'auto': bool(raw.get('auto')),
    }


def save_creds(user, password, remember, auto):
    if not remember:
        clear_creds()
        return True
    payload = {
        'user': encrypt(user) or user,
        'password': encrypt(password) or '',
        'remember': True,
        'auto': bool(auto),
    }
    try:
        path = _cred_path()
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, path)
        return True
    except Exception:
        return False


def clear_creds():
    try:
        os.remove(_cred_path())
    except OSError:
        pass
    return True


# ============================================================
# 网络探测
# ============================================================
def _run(cmd, timeout=15):
    flags = 0x08000000 if os.name == 'nt' else 0
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True,
                           timeout=timeout, creationflags=flags)
        out = p.stdout or b''
        err = p.stderr or b''
        for enc in ('utf-8', 'gbk'):
            try:
                return p.returncode, (out + err).decode(enc)
            except UnicodeDecodeError:
                continue
        return p.returncode, (out + err).decode('utf-8', 'ignore')
    except Exception as e:
        return -1, str(e)


def wlan_ip():
    code, out = _run('netsh interface ip show addresses "WLAN"')
    if code == 0:
        m = re.search(r'IP\s*(?:地址|Address)[^\d]*(\d+\.\d+\.\d+\.\d+)', out)
        if m:
            return m.group(1)
    return local_ip()


def local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('223.5.5.5', 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return ''


def current_ssid():
    code, out = _run('netsh wlan show interfaces')
    if code != 0:
        return ''
    m = re.search(r'^\s*SSID\s*[:：]\s*(.+?)\s*$', out, re.M)
    return m.group(1).strip() if m else ''


class Response(object):
    def __init__(self, status, url, text, headers):
        self.status = status
        self.url = url
        self.text = text
        self.headers = headers


UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36')


def request(url, method='GET', data=None, headers=None, bind_ip=None,
            timeout=8, max_redirect=6):
    hdrs = {'User-Agent': UA, 'Accept': '*/*',
            'Accept-Language': 'zh-CN,zh;q=0.9', 'Connection': 'close'}
    if headers:
        hdrs.update(headers)
    body = None
    if data is not None:
        if isinstance(data, dict):
            body = urllib.parse.urlencode(data).encode('utf-8')
            hdrs.setdefault('Content-Type',
                            'application/x-www-form-urlencoded')
        elif isinstance(data, str):
            body = data.encode('utf-8')
        else:
            body = data
    src = (bind_ip, 0) if bind_ip else None
    cur = url
    for _ in range(max_redirect + 1):
        p = urllib.parse.urlsplit(cur)
        scheme = (p.scheme or 'http').lower()
        host = p.hostname or ''
        port = p.port or (443 if scheme == 'https' else 80)
        path = p.path or '/'
        if p.query:
            path += '?' + p.query
        if not host:
            raise ValueError('非法 URL: %s' % cur)
        if scheme == 'https':
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            conn = http.client.HTTPSConnection(
                host, port, timeout=timeout, context=ctx, source_address=src)
        else:
            conn = http.client.HTTPConnection(
                host, port, timeout=timeout, source_address=src)
        try:
            conn.request(method, path, body=body, headers=hdrs)
            r = conn.getresponse()
            raw = r.read()
            rh = dict((k.lower(), v) for k, v in r.getheaders())
            status = r.status
            loc = rh.get('location')
        finally:
            try:
                conn.close()
            except Exception:
                pass
        if status in (301, 302, 303, 307, 308) and loc:
            cur = urllib.parse.urljoin(cur, loc)
            if status in (301, 302, 303):
                method, body = 'GET', None
                hdrs.pop('Content-Type', None)
        else:
            return Response(status, cur, raw.decode('utf-8', 'ignore'), rh)
    raise RuntimeError('重定向次数过多')


def _probe(url, bind_ip=None, timeout=5):
    try:
        r = request(url, bind_ip=bind_ip, timeout=timeout, max_redirect=0)
        return r.status, r.headers.get('location'), r.text
    except Exception as e:
        return None, None, str(e)


def internet_ok(bind_ip=None, timeout=4):
    for u in PROBES:
        code, _loc, body = _probe(u, bind_ip=bind_ip, timeout=timeout)
        if code == 204:
            return True
        if code == 200 and body is not None:
            if len(body.strip()) <= 8 or 'generate_204' in body.lower():
                return True
    return False


def detect_portal(bind_ip=None, timeout=5):
    for u in PROBES:
        code, loc, body = _probe(u, bind_ip=bind_ip, timeout=timeout)
        if loc and loc.startswith('http'):
            return loc
        if code == 200 and body:
            m = re.search(r'https?://[^\s"\'<>]+', body)
            if m and 'generate_204' not in m.group(0):
                return m.group(0)
    return ''


# ============================================================
# ePortal 认证
# ============================================================
def _json(text):
    try:
        return json.loads(text)
    except Exception:
        pass
    try:
        i, j = text.find('{'), text.rfind('}')
        if 0 <= i < j:
            return json.loads(text[i:j + 1])
    except Exception:
        pass
    return {}


def _api(purl, method):
    p = urllib.parse.urlsplit(purl)
    return '%s://%s/eportal/InterFace.do?method=%s' % (
        p.scheme, p.netloc, method)


def _query(purl):
    return purl.split('?', 1)[1] if '?' in purl else ''


def is_eportal(purl):
    return bool(purl) and '/eportal/' in purl.lower()


def get_services(purl, ip):
    try:
        r = request(_api(purl, 'getServices'), method='POST',
                    data=b'', bind_ip=ip, timeout=8,
                    headers={'Referer': purl,
                             'Content-Type': 'application/x-www-form-urlencoded'})
        info = _json(r.text)
        if info.get('isService') == 'false':
            return '', []
        raw = info.get('serviceJson') or '[]'
        items = json.loads(raw) if isinstance(raw, str) else raw
        names = [i.get('name') or '' for i in items if isinstance(i, dict)]
        return (names[0] if names else ''), names
    except Exception:
        return '', []


def eportal_login(user, pwd, ip, purl):
    """返回 (ok, message, kind)"""
    qs = _query(purl)
    if not qs:
        return False, '认证页缺少 queryString 参数', 'service'
    cookie = None
    try:
        r0 = request(purl, bind_ip=ip, timeout=8)
        cookie = r0.headers.get('set-cookie')
    except Exception:
        pass
    service, _ = get_services(purl, ip)
    data = {
        'userId': user,
        'password': pwd,
        'service': service,
        'queryString': qs,
        'operatorPwd': '',
        'operatorUserId': '',
        'validcode': '',
        'passwordEncrypt': 'false',
    }
    hdrs = {'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
            'Referer': purl}
    if cookie:
        hdrs['Cookie'] = cookie.split(';')[0]
    try:
        r = request(_api(purl, 'login'), method='POST',
                    data=urllib.parse.urlencode(data).encode('utf-8'),
                    bind_ip=ip, timeout=15, headers=hdrs)
    except Exception as e:
        return False, '连接认证服务器失败：%s' % e, 'service'
    info = _json(r.text)
    result = (info.get('result') or '').lower()
    msg = (info.get('message') or '').strip()
    if result == 'success':
        try:
            SESSION.update({
                'userIndex': info.get('userIndex') or '',
                'interval': int(info.get('keepaliveInterval') or 0),
                'purl': purl,
                'ip': ip,
                'beat': time.time(),
            })
        except Exception:
            pass
        return True, msg or '认证成功', ''
    if any(k in msg for k in ('已在线', '已经在线', '已登录')):
        return True, msg, ''
    if not info:
        return False, '认证服务器返回异常：%s' % (r.text[:80] or ('HTTP ' + str(r.status))), 'service'
    return False, msg or '认证失败', classify(msg)


def classify(msg):
    """把认证服务器的返回文案映射成界面用的失败类型"""
    m = msg or ''
    if any(k in m for k in ('锁定', '冻结', '停用', '禁用')):
        return 'locked'
    if any(k in m for k in ('欠费', '余额', '缴费')):
        return 'arrears'
    if any(k in m for k in ('密码', '用户不存在', '账号不存在', '用户名', '学号')):
        return 'credential'
    if any(k in m for k in ('超时', '无响应', '连接')):
        return 'service'
    return 'credential'


# ============================================================
# 认证流程
# ============================================================
def _set(**kw):
    with _LOCK:
        STATE.update(kw)


def snapshot():
    with _LOCK:
        return dict(STATE)


def _auth_worker(user, pwd, remember, auto):
    try:
        _set(phase='connecting', stage='net', kind='', message='正在检测网络',
             user=user, since=time.time())
        ip = wlan_ip()
        ssid = current_ssid()
        if not ip:
            _set(phase='failed', stage='', kind='network',
                 message='未连接到无线网络，请先连上校园网 Wi-Fi')
            return
        _set(ip=ip, ssid=ssid)

        _set(stage='portal', message='正在获取认证页')
        if internet_ok(bind_ip=ip):
            _set(phase='connected', stage='done', kind='',
                 message='当前已在线，无需重复认证', since=time.time())
            save_creds(user, pwd, remember, auto)
            return

        purl = detect_portal(bind_ip=ip)
        if not purl:
            _set(phase='failed', stage='', kind='network',
                 message='无法访问认证页，请确认已连接校园网并关闭代理')
            return
        _set(purl=purl)

        _set(stage='submit', message='正在提交认证')
        ok, msg, kind = eportal_login(user, pwd, ip, purl)
        if ok:
            _set(phase='connected', stage='done', kind='',
                 message=msg or '认证成功', since=time.time())
            save_creds(user, pwd, remember, auto)
        else:
            _set(phase='failed', stage='', kind=kind or 'credential',
                 message=msg or '认证失败')
    except Exception as e:
        _set(phase='failed', stage='', kind='service',
             message='认证过程出错：%s' % e)
    finally:
        if snapshot().get('phase') == 'connected':
            _ensure_monitor()


_monitor_lock = threading.Lock()
_monitor_started = False


def _keepalive():
    """按服务器返回的间隔发心跳；没有会话信息就什么都不做"""
    s = SESSION
    if not s['userIndex'] or s['interval'] <= 0 or not s['purl']:
        return
    if time.time() - s['beat'] < max(30, s['interval']):
        return
    try:
        body = urllib.parse.urlencode({'userIndex': s['userIndex']}).encode()
        request(_api(s['purl'], 'keepalive'), method='POST', data=body,
                bind_ip=s['ip'] or None, timeout=8,
                headers={'Referer': s['purl'],
                         'Content-Type': 'application/x-www-form-urlencoded'})
        s['beat'] = time.time()
    except Exception:
        pass


def _monitor():
    """常驻巡检：一边发心跳，一边探测是否掉线。

    只跑一个线程（不是每次认证都新建），所以重连多少次都不会堆线程。
    """
    while True:
        try:
            ci = max(10, int(SETTINGS.get('check_interval') or 20))
            time.sleep(ci)
            if snapshot().get('phase') != 'connected':
                continue
            _keepalive()
            ip = snapshot().get('ip') or None
            if not internet_ok(bind_ip=ip, timeout=4):
                SESSION.update({'userIndex': '', 'interval': 0})
                _set(phase='idle', stage='', kind='',
                     message='网络已断开', since=time.time())
        except Exception:
            time.sleep(5)


def _ensure_monitor():
    global _monitor_started
    with _monitor_lock:
        if _monitor_started:
            return
        _monitor_started = True
    threading.Thread(target=_monitor, daemon=True).start()


def start_auth(user, pwd, remember, auto):
    """返回 (accepted, reason)"""
    global _AUTH_THREAD
    cur = snapshot()
    if cur.get('phase') == 'connecting':
        return False, 'busy'
    with _LOCK:
        _AUTH_THREAD = threading.Thread(
            target=_auth_worker, args=(user, pwd, remember, auto), daemon=True)
        _AUTH_THREAD.start()
    return True, ''


def logout():
    SESSION.update({'userIndex': '', 'interval': 0})
    _set(phase='idle', stage='', kind='', message='', since=time.time())


# ============================================================
# HTTP 接口
# ============================================================
class Handler(BaseHTTPRequestHandler):
    server_version = 'CampusNet/1.2'
    html_path = ''
    frame_ok = None

    def log_message(self, fmt, *args):
        pass

    # ---------- 工具 ----------
    def _send(self, code, body, ctype='application/json; charset=utf-8',
              extra=None):
        if isinstance(body, str):
            body = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _body(self):
        try:
            n = int(self.headers.get('Content-Length') or 0)
            raw = self.rfile.read(n) if n else b''
            return json.loads(raw.decode('utf-8')) if raw else {}
        except Exception:
            return {}

    def _same_origin(self):
        host = self.headers.get('Host') or ''
        if not (host.startswith('127.0.0.1') or host.startswith('localhost')):
            return False
        cookie = self.headers.get('Cookie') or ''
        return ('cn_token=' + TOKEN) in cookie

    # ---------- 路由 ----------
    def do_GET(self):
        path = self.path.split('?', 1)[0]
        if path in ('/', '/index.html'):
            try:
                with open(self.html_path, 'r', encoding='utf-8') as f:
                    html = f.read()
            except Exception as e:
                self._send(500, '页面读取失败：%s' % e, 'text/plain; charset=utf-8')
                return
            self._send(200, html, 'text/html; charset=utf-8',
                       {'Set-Cookie': 'cn_token=%s; Path=/; SameSite=Strict' % TOKEN})
            return
        if path == '/api/ping':
            self._json({'ok': True, 'version': '1.2'})
            return
        if not self._same_origin():
            self._json({'ok': False, 'error': 'forbidden'}, 403)
            return
        if path == '/api/state':
            snap = snapshot()
            creds = load_creds()
            snap['saved'] = bool(creds.get('user'))
            snap['savedUser'] = creds.get('user') or ''
            snap['auto'] = bool(creds.get('auto'))
            self._json(snap)
            return
        if path == '/api/creds':
            creds = load_creds()
            self._json({'saved': bool(creds.get('user')),
                        'user': creds.get('user') or '',
                        'auto': bool(creds.get('auto')),
                        'dpapi': bool(creds.get('password'))})
            return
        self._json({'ok': False, 'error': 'not found'}, 404)

    def do_POST(self):
        path = self.path.split('?', 1)[0]
        if not self._same_origin():
            self._json({'ok': False, 'error': 'forbidden'}, 403)
            return
        body = self._body()
        if path == '/api/relogin':
            creds = load_creds()
            if not (creds.get('user') and creds.get('password')):
                self._json({'ok': False, 'error': 'nocred'}, 400)
                return
            ok, reason = start_auth(creds['user'], creds['password'], True,
                                    bool(creds.get('auto')))
            if not ok:
                self._json({'ok': False, 'error': reason}, 409)
                return
            self._json({'ok': True, 'accepted': True}, 202)
            return
        if path == '/api/login':
            user = (body.get('user') or '').strip()
            pwd = body.get('password') or ''
            remember = bool(body.get('remember'))
            auto = bool(body.get('auto'))
            if not user or not pwd:
                self._json({'ok': False, 'error': 'empty'}, 400)
                return
            ok, reason = start_auth(user, pwd, remember, auto)
            if not ok:
                self._json({'ok': False, 'error': reason}, 409)
                return
            self._json({'ok': True, 'accepted': True}, 202)
            return
        if path == '/api/logout':
            logout()
            self._json({'ok': True})
            return
        if path == '/api/creds':
            user = (body.get('user') or '').strip()
            remember = bool(body.get('remember'))
            if remember and user:
                save_creds(user, body.get('password') or '', True,
                           bool(body.get('auto')))
            else:
                clear_creds()
            self._json({'ok': True})
            return
        if path == '/api/settings':
            ci = body.get('check_interval')
            if ci is not None:
                try:
                    SETTINGS['check_interval'] = max(10, min(300, int(ci)))
                except Exception:
                    pass
            if 'auto_reconnect' in body:
                SETTINGS['auto_reconnect'] = bool(body.get('auto_reconnect'))
            self._json({'ok': True, 'settings': dict(SETTINGS)})
            return
        self._json({'ok': False, 'error': 'not found'}, 404)


def serve(html_path):
    """启动本地服务，返回可打开的地址"""
    Handler.html_path = html_path
    httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    httpd.daemon_threads = True
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    _ensure_monitor()
    return 'http://127.0.0.1:%d/' % port
