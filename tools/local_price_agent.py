#!/usr/bin/env python3
"""
Local hybrid price agent for Cotizador Pro.
Runs on the user's machine (residential IP) and processes scrape jobs from the backend.

Usage:
  set COTIZADOR_URL=https://micotizadorpro.onrender.com
  set LOCAL_AGENT_TOKEN=your-token
  python tools/local_price_agent.py

The token must match LOCAL_AGENT_TOKEN configured on the server.
"""
import os, time, json, re, sys
from urllib.request import Request, urlopen
from urllib.parse import urlparse, quote_plus
from urllib.error import URLError, HTTPError

BASE = os.environ.get('COTIZADOR_URL', 'https://micotizadorpro.onrender.com').rstrip('/')
TOKEN = os.environ.get('LOCAL_AGENT_TOKEN', '').strip()
POLL_SECONDS = float(os.environ.get('AGENT_POLL_SECONDS', '8'))

def log(*a):
    print(time.strftime('%H:%M:%S'), *a, flush=True)

def http_json(method, url, body=None, headers=None, timeout=20):
    data = json.dumps(body).encode('utf-8') if body is not None else None
    hdrs = {'Content-Type': 'application/json', 'User-Agent': 'CotizadorLocalAgent/1.0'}
    if headers:
        hdrs.update(headers)
    req = Request(url, data=data, headers=hdrs, method=method)
    with urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        return json.loads(raw.decode('utf-8', errors='replace'))

def fetch_text(url, timeout=15):
    hdrs = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'es-CL,es;q=0.9,en;q=0.7',
    }
    req = Request(url, headers=hdrs, method='GET')
    with urlopen(req, timeout=timeout) as resp:
        raw = resp.read(3_000_000)
        return raw.decode('utf-8', errors='replace')

def extract_prices(html):
    text = html or ''
    prices = []
    def addv(raw, w=1):
        try:
            v = int(str(raw).replace('.','').replace(',','').replace(' ','').replace('$',''))
        except Exception:
            return
        if 1000 <= v <= 50000000:
            prices.append((v,w))
    for rx in [
        r'"price"\s*:\s*"?([0-9][0-9.,]{3,})"?',
        r'"(?:lowPrice|highPrice|offerPrice|salePrice|currentPrice)"\s*:\s*"?([0-9][0-9.,]{3,})"?',
        r'data-(?:price|precio|product-price|sale-price|normal-price|internet-price)[="\']\s*"?([0-9][0-9.,]{3,})"?',
        r'itemprop=["\']price["\'][^>]*content=["\']([0-9][0-9.,]{3,})["\']',
        r'content=["\']([0-9][0-9.,]{3,})["\'][^>]*itemprop=["\']price["\']',
    ]:
        for m in re.finditer(rx, text, re.I):
            addv(m.group(1), 3)
    for m in re.finditer(r'(?:\$|CLP)\s*([0-9]{1,3}(?:[.\s][0-9]{3})+|[0-9]{4,9})', text, re.I):
        addv(m.group(1), 2)
    for m in re.finditer(r'(?:precio|valor|price|oferta|internet|transferencia)[^0-9]{0,30}([0-9]{1,3}(?:[.\s][0-9]{3})+|[0-9]{5,9})', text, re.I):
        addv(m.group(1), 2)
    if not prices:
        for m in re.finditer(r'([0-9]{1,3}(?:\.[0-9]{3}){1,3})', text):
            addv(m.group(1), 1)
    vals = sorted(set(v for v,w in prices))
    if not vals:
        return {'valor':0,'min':0,'med':0,'max':0,'candidatos':[]}
    if len(vals) >= 4:
        q1 = vals[len(vals)//4]; q3 = vals[(len(vals)*3)//4]; iqr = max(q3-q1,1)
        lo, hi = max(1000,q1-int(1.5*iqr)), q3+int(1.5*iqr)
        filt = [v for v in vals if lo <= v <= hi]
        if filt: vals = filt
    minv, maxv = vals[0], vals[-1]
    medv = vals[len(vals)//2]
    freq = {}
    for v,w in prices:
        if minv <= v <= maxv: freq[v]=freq.get(v,0)+w
    best = max(freq.items(), key=lambda kv:(kv[1], -abs(kv[0]-medv)))[0] if freq else medv
    return {'valor':best,'min':minv,'med':medv,'max':maxv,'candidatos':vals[:20]}

def process_job(job):
    payload = job.get('payload') or {}
    url = (payload.get('url') or '').strip()
    query = (payload.get('query') or '').strip()
    if not url:
        # if only query/sites, try simple ddg
        if query:
            url = 'https://duckduckgo.com/html/?q=' + quote_plus(query + ' precio Chile')
        else:
            return {'ok': False, 'agent_message': 'Job sin URL/query.'}
    try:
        html = fetch_text(url, timeout=15)
        stats = extract_prices(html)
        msg = 'Revisé la página desde agente local y encontré precios.' if stats['valor'] > 0 else 'Revisé la página desde agente local, pero no pude identificar precios claros. Te dejo el enlace para revisión manual.'
        return {'ok': True, 'url': url, 'stats': stats, 'agent_message': msg, 'source': 'local_agent'}
    except Exception as e:
        return {'ok': False, 'url': url, 'blocked': True, 'agent_message': f'No pude acceder a la fuente desde el agente local ({str(e)[:80]}). Te dejo el enlace para revisión manual.', 'source': 'local_agent'}

def main():
    if not TOKEN:
        log('Falta LOCAL_AGENT_TOKEN. Configúralo en el entorno.')
        sys.exit(1)
    log('Agente local iniciado. Backend:', BASE)
    while True:
        try:
            data = http_json('GET', f'{BASE}/api/agent/jobs/pending?token={TOKEN}')
            jobs = data.get('jobs') or []
            if jobs:
                log(f'{len(jobs)} job(s) pendiente(s)')
            for job in jobs:
                jid = job.get('id')
                log('Procesando', jid, job.get('payload',{}).get('url') or job.get('payload',{}).get('query'))
                result = process_job(job)
                http_json('POST', f'{BASE}/api/agent/jobs/{jid}/result', {'token': TOKEN, 'status': 'done', 'result': result}, headers={'X-Agent-Token': TOKEN})
                log('Resultado enviado', jid, 'valor=', (result.get('stats') or {}).get('valor'))
        except Exception as e:
            log('Error ciclo:', str(e)[:120])
        time.sleep(POLL_SECONDS)

if __name__ == '__main__':
    main()