#!/usr/bin/env python3
"""Send to Kindle for Press. Lives on the Beelink at ~/apps/press-kindle.

The app queues a row in `kindle_sends`. This loop picks it up, builds an EPUB
from the cached article (text, pictures, a cover) and puts it on the Kindle.

Auto (KINDLE_AUTO=1, the default): every article dropped in the group chat, and
the Kindle owner's own "Just me" links, are queued here without a tap, once
fetched, unless already read or dismissed in the app. Each one is queued at
most once ever, so deleting it on the Kindle keeps it gone. The first run
reaches back KINDLE_AUTO_DAYS (7). Each file's modified time is set to when it
was shared, so KOReader sorted by date shows the newest share first.

Two ways to get it there, KINDLE_DELIVERY picks one:

  koreader (default)  The Kindle is jailbroken and read in KOReader. The book
      is copied over SSH into /mnt/us/documents/To Read/, where KOReader's file
      browser shows it at once. The Kindle only answers while KOReader is open
      and on the home network, so a send waits in the queue (note "waiting for
      the Kindle") until it does. Its address drifts with DHCP: the last one
      that worked is tried first, then the one ~/apps/kindlepush last found,
      then a scan of the LAN for the SSH port.

  email  Mail the EPUB to the Send-to-Kindle address. It lands in the stock
      Kindle library, which KOReader cannot open. Needs the bridge's env file
      mounted (see docker-compose.yml) for KINDLE_EMAIL, GMAIL_USER and
      GMAIL_APP_PASSWORD. Brevo will not do: mail sent as a gmail address
      through Brevo fails SPF and Amazon drops it.

Standard library only, plus the ssh client for the koreader route.

    sender.py                               the loop
    sender.py --build article.json out.epub  build one EPUB from a row, send nothing
"""
import datetime
import html
import io
import json
import os
import ipaddress
import re
import shlex
import smtplib
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from html.parser import HTMLParser
from xml.dom import minidom

POLL_SECONDS = int(os.environ.get('KINDLE_POLL_SECONDS', '15'))
DELIVERY = os.environ.get('KINDLE_DELIVERY', 'koreader')            # koreader | email
SSH_PORT = int(os.environ.get('KINDLE_SSH_PORT', '2222'))
SSH_KEY = os.environ.get('KINDLE_SSH_KEY', '/run/kindle_key')
STATE_DIR = os.environ.get('KINDLE_STATE', '/state')
HOST_HINT = os.environ.get('KINDLE_HOST_HINT', '/run/kindlepush/.host')   # what kindlepush last found
SCAN_NET = os.environ.get('KINDLE_SCAN_NET', '192.168.4.0/22')
SCAN_EVERY = 120                        # seconds between LAN scans while the Kindle is away
DEST = os.environ.get('KINDLE_DEST', '/mnt/us/documents/To Read')
AUTO = os.environ.get('KINDLE_AUTO', '1') == '1'
AUTO_DAYS = int(os.environ.get('KINDLE_AUTO_DAYS', '7'))
AUTO_EVERY = 60                         # seconds between looks for new shares
WAITING = 'waiting for the Kindle'
MAX_ATTEMPTS = 3
MAX_IMAGES = 40
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_EPUB_BYTES = 20 * 1024 * 1024          # Gmail refuses attachments near 25 MB
IMAGE_TYPES = {'image/jpeg': 'jpg', 'image/png': 'png', 'image/gif': 'gif'}
UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15'


def log(*a):
    print(time.strftime('%Y-%m-%d %H:%M:%S'), *a, flush=True)


# ------------------------------------------------------------------ config
def bridge_values():
    """KINDLE_EMAIL, GMAIL_USER, GMAIL_APP_PASSWORD: the environment wins, the
    bridge's env file fills the rest."""
    want = ('KINDLE_EMAIL', 'GMAIL_USER', 'GMAIL_APP_PASSWORD')
    got = {k: os.environ.get(k, '') for k in want}
    path = os.environ.get('BRIDGE_ENV', '/run/bridge.env')
    try:
        with open(path) as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                k, v = line.split('=', 1)
                k = k.strip().removeprefix('export ').strip()
                if k in want and not got[k]:
                    got[k] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return got


# ------------------------------------------------------------------ supabase
def api(method, path, body=None):
    url = os.environ['SUPABASE_URL'].rstrip('/') + '/rest/v1/' + path
    key = os.environ['SUPABASE_SERVICE_KEY']
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None)
    req.add_header('apikey', key)
    req.add_header('Authorization', 'Bearer ' + key)
    req.add_header('Content-Type', 'application/json')
    req.add_header('Prefer', 'return=minimal')
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
    return json.loads(raw) if raw else None


ARTICLE_COLS = 'id,url,site,status,title,byline,dek,published_at,hero_image_url,hero_caption,content_html'


def pending():
    """The queue, without article text. This runs every POLL_SECONDS and rows
    can wait for days while the Kindle is away: selecting content_html here
    cost about 1 GB of Supabase egress a day (Dec 2026)."""
    return api('GET', 'kindle_sends?status=eq.pending&order=requested_at&limit=5&select=id,note') or []


def load(send_id):
    """One queued send with its whole article, or None when it is no longer pending."""
    rows = api('GET', 'kindle_sends?id=eq.' + send_id + '&status=eq.pending'
                      '&select=id,attempts,note,requested_at,profiles(kindle),articles('
                      + ARTICLE_COLS + ',shares(shared_at))')
    return rows[0] if rows else None


def _iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def auto_since():
    """Shares older than this are never auto-sent. Set on the first run to
    AUTO_DAYS back, kept in /state so a restart does not re-reach."""
    path = os.path.join(STATE_DIR, 'auto_since')
    got = _read(path)
    if not got:
        got = _iso(time.time() - AUTO_DAYS * 86400)
        with open(path, 'w') as fh:
            fh.write(got)
        log('auto-send on: articles shared since', got)
    return got


def auto_queue():
    """Queue every new share for each Kindle owner. Returns how many."""
    since = max(auto_since(), _iso(time.time() - 14 * 86400))
    owners = api('GET', 'profiles?kindle=eq.true&select=id') or []
    if not owners:
        return 0
    shares = api('GET', 'shares?shared_at=gte.%s&select=article_id,profile_id,visibility,shared_at,'
                        'articles(status)&order=shared_at&limit=500' % urllib.parse.quote(since)) or []
    queued = 0
    for o in owners:
        me = o['id']
        mine = {}
        for sh in shares:
            if sh.get('visibility', 'group') != 'group' and sh['profile_id'] != me:
                continue                    # someone else's "Just me" link
            if (sh.get('articles') or {}).get('status') != 'ready':
                continue                    # not fetched yet (next pass), or link-only
            mine.setdefault(sh['article_id'], sh['shared_at'])
        if not mine:
            continue
        ids = ','.join(mine)
        done = {r['article_id'] for r in api('GET', 'kindle_sends?profile_id=eq.%s&article_id=in.(%s)&select=article_id' % (me, ids)) or []}
        seen = {r['article_id'] for r in api('GET', 'reads?profile_id=eq.%s&article_id=in.(%s)'
                                                    '&or=(read_at.not.is.null,dismissed_at.not.is.null)&select=article_id' % (me, ids)) or []}
        new = [{'article_id': aid, 'profile_id': me, 'note': 'auto'} for aid in mine if aid not in done and aid not in seen]
        if new:
            api('POST', 'kindle_sends', new)
            queued += len(new)
    if queued:
        log('auto-queued %d new article%s' % (queued, '' if queued == 1 else 's'))
    return queued


def finish(send_id, **patch):
    api('PATCH', 'kindle_sends?id=eq.' + send_id, patch)


# ------------------------------------------------------------------ epub
def esc(s):
    return html.escape(s or '', quote=True)


XML_BAD = re.compile('[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]')
KEEP = {'p', 'h2', 'h3', 'h4', 'blockquote', 'figure', 'figcaption', 'ul', 'ol', 'li', 'em', 'strong',
        'i', 'b', 'br', 'hr', 'pre', 'code', 'sup', 'sub', 'a', 'img'}
VOID = {'br', 'hr', 'img'}


class ToXhtml(HTMLParser):
    """The cached article is a small, known set of tags (fetcher/extract.mjs).
    Re-emit it as well-formed XHTML, with every picture swapped for its file
    inside the book, or dropped when it could not be fetched."""

    def __init__(self, image):
        super().__init__(convert_charrefs=True)
        self.image = image
        self.out = []
        self.stack = []

    def handle_starttag(self, tag, attrs):
        if tag not in KEEP:
            return
        a = dict(attrs)
        if tag == 'img':
            name = self.image(a.get('src'))
            if name:
                self.out.append('<img src="%s" alt="%s"/>' % (name, esc(a.get('alt'))))
            return
        if tag in VOID:
            self.out.append('<%s/>' % tag)
            return
        if tag == 'a' and (a.get('href') or '').startswith(('http://', 'https://')):
            self.out.append('<a href="%s">' % esc(a['href']))
        else:
            self.out.append('<%s>' % tag)
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in VOID or tag not in self.stack:
            return
        while self.stack:
            t = self.stack.pop()
            self.out.append('</%s>' % t)
            if t == tag:
                break

    def handle_data(self, data):
        self.out.append(html.escape(XML_BAD.sub('', data), quote=False))

    def result(self):
        self.close()
        while self.stack:
            self.out.append('</%s>' % self.stack.pop())
        return ''.join(self.out)


def fetch_image(url):
    """(bytes, extension) for a picture the Kindle can show, else None."""
    try:
        req = urllib.request.Request(url, headers={
            'User-Agent': UA, 'Accept': 'image/jpeg,image/png,image/gif;q=0.9',
            'Referer': '%s://%s/' % urllib.parse.urlsplit(url)[:2]})
        with urllib.request.urlopen(req, timeout=20) as r:
            ctype = (r.headers.get('Content-Type') or '').split(';')[0].strip().lower()
            data = r.read(MAX_IMAGE_BYTES + 1)
    except Exception as e:
        log('  picture skipped:', url[:90], repr(e)[:80])
        return None
    if len(data) > MAX_IMAGE_BYTES or len(data) < 200:
        return None
    # Trust the bytes over the header: some CDNs say octet-stream.
    ext = 'jpg' if data[:3] == b'\xff\xd8\xff' else 'png' if data[:8] == b'\x89PNG\r\n\x1a\n' else 'gif' if data[:4] == b'GIF8' else None
    if not ext:
        log('  picture skipped (%s, not jpeg/png/gif): %s' % (ctype or 'unknown type', url[:90]))
        return None
    return data, ext


CSS = """body { font-family: serif; line-height: 1.5; }
h1 { font-size: 1.6em; line-height: 1.2; margin: 0.4em 0 0.3em; }
h2 { font-size: 1.25em; margin-top: 1.4em; }
h3, h4 { font-size: 1.1em; margin-top: 1.2em; }
p.kicker { font-family: sans-serif; font-size: 0.75em; letter-spacing: 0.08em; text-transform: uppercase; margin: 0; }
p.dek { font-style: italic; font-size: 1.1em; margin: 0 0 0.6em; }
p.byline { font-family: sans-serif; font-size: 0.8em; margin: 0 0 0.8em; }
p.src { font-family: sans-serif; font-size: 0.8em; }
figure { margin: 1.2em 0; text-align: center; }
figure img, img { max-width: 100%; height: auto; }
figcaption { font-family: sans-serif; font-size: 0.75em; text-align: left; margin-top: 0.3em; }
blockquote { margin: 1em 1.2em; font-style: italic; }
pre { white-space: pre-wrap; font-size: 0.85em; }
"""


def pretty_date(iso):
    if not iso:
        return ''
    try:
        d = datetime.datetime.fromisoformat(iso.replace('Z', '+00:00'))
        return '%s %d, %d' % (d.strftime('%B'), d.day, d.year)
    except ValueError:
        return ''


def file_name(title):
    s = re.sub(r'[^\w\s.,\'()-]', '', title or 'Article', flags=re.UNICODE)
    s = re.sub(r'\s+', ' ', s).strip()[:90].strip(' .') or 'Article'
    return s + '.epub'


def build_epub(a, fetch=fetch_image):
    """Article row -> (epub bytes, pictures embedded, pictures skipped)."""
    title = (a.get('title') or '').strip() or a['url']
    site = a.get('site') or urllib.parse.urlsplit(a['url']).netloc
    author = (a.get('byline') or '').strip() or site
    body_html = (a.get('content_html') or '').replace('Credit...', 'Credit: ')
    hero = a.get('hero_image_url') or ''

    images = {}        # url -> file name in the book, or None when skipped
    files = []         # (name, bytes, media type)
    total = [0]

    def image(url):
        if not url or not url.startswith(('http://', 'https://')):
            return None
        if url in images:
            return images[url]
        images[url] = None
        if len(files) >= MAX_IMAGES or total[0] > MAX_EPUB_BYTES - MAX_IMAGE_BYTES:
            return None
        got = fetch(url)
        if not got:
            return None
        data, ext = got
        name = 'img%02d.%s' % (len(files) + 1, ext)
        files.append((name, data, 'image/' + ('jpeg' if ext == 'jpg' else ext)))
        total[0] += len(data)
        images[url] = name
        return name

    # The hero goes first so it is img01 and can be the cover. It is shown at
    # the top only when the body does not already open with it, the same test
    # the reader makes.
    hero_name = image(hero) if hero else None
    hero_in_body = bool(hero) and hero.split('?')[0][-40:] in body_html

    conv = ToXhtml(image)
    conv.feed(body_html)
    body = conv.result()

    kicker = ' &#183; '.join(esc(x) for x in (site, pretty_date(a.get('published_at'))) if x)
    head = ['<p class="kicker">%s</p>' % kicker, '<h1>%s</h1>' % esc(title)]
    if a.get('dek'):
        head.append('<p class="dek">%s</p>' % esc(a['dek']))
    if a.get('byline'):
        head.append('<p class="byline">By %s</p>' % esc(a['byline']))
    head.append('<hr/>')
    if hero_name and not hero_in_body:
        cap = (a.get('hero_caption') or '').replace('Credit...', 'Credit: ')
        head.append('<figure><img src="%s" alt=""/>%s</figure>' % (hero_name, '<figcaption>%s</figcaption>' % esc(cap) if cap else ''))
    foot = '<hr/><p class="src">Sent from Press Gang. <a href="%s">Open at %s</a></p>' % (esc(a['url']), esc(site))

    page = ('<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="en" lang="en"><head><meta charset="utf-8"/>'
            '<title>%s</title><link rel="stylesheet" type="text/css" href="style.css"/></head><body>\n%s\n%s\n%s\n</body></html>'
            % (esc(title), '\n'.join(head), body, foot))
    minidom.parseString(page.encode('utf-8'))      # refuse to mail a book Amazon would reject

    book_id = 'urn:uuid:' + str(a.get('id') or uuid.uuid4())
    now = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    manifest = ['<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
                '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
                '<item id="article" href="article.xhtml" media-type="application/xhtml+xml"/>',
                '<item id="css" href="style.css" media-type="text/css"/>']
    for name, _, mtype in files:
        cover = ' properties="cover-image"' if name == hero_name else ''
        manifest.append('<item id="%s" href="%s" media-type="%s"%s/>' % (name.split('.')[0], name, mtype, cover))
    meta = ['<dc:identifier id="uid">%s</dc:identifier>' % book_id,
            '<dc:title>%s</dc:title>' % esc(title),
            '<dc:creator>%s</dc:creator>' % esc(author),
            '<dc:publisher>%s</dc:publisher>' % esc(site),
            '<dc:source>%s</dc:source>' % esc(a['url']),
            '<dc:language>en</dc:language>',
            '<meta property="dcterms:modified">%s</meta>' % now]
    if a.get('published_at'):
        meta.append('<dc:date>%s</dc:date>' % esc(a['published_at'][:10]))
    if hero_name:
        meta.append('<meta name="cover" content="%s"/>' % hero_name.split('.')[0])
    opf = ('<?xml version="1.0" encoding="utf-8"?>\n'
           '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid" xml:lang="en">\n'
           '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n%s\n</metadata>\n<manifest>\n%s\n</manifest>\n'
           '<spine toc="ncx"><itemref idref="article"/></spine>\n</package>' % ('\n'.join(meta), '\n'.join(manifest)))
    nav = ('<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
           '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="en" lang="en">'
           '<head><meta charset="utf-8"/><title>%s</title></head><body><nav epub:type="toc"><ol>'
           '<li><a href="article.xhtml">%s</a></li></ol></nav></body></html>' % (esc(title), esc(title)))
    ncx = ('<?xml version="1.0" encoding="utf-8"?>\n'
           '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1"><head>'
           '<meta name="dtb:uid" content="%s"/></head><docTitle><text>%s</text></docTitle><navMap>'
           '<navPoint id="n1" playOrder="1"><navLabel><text>%s</text></navLabel><content src="article.xhtml"/></navPoint>'
           '</navMap></ncx>' % (esc(book_id), esc(title), esc(title)))
    container = ('<?xml version="1.0"?>\n<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                 '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
    for doc in (opf, nav, ncx, container):
        minidom.parseString(doc.encode('utf-8'))

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        # mimetype must be the first entry and stored, not compressed.
        z.writestr(zipfile.ZipInfo('mimetype'), 'application/epub+zip', compress_type=zipfile.ZIP_STORED)
        d = zipfile.ZIP_DEFLATED
        z.writestr('META-INF/container.xml', container, compress_type=d)
        z.writestr('OEBPS/content.opf', opf, compress_type=d)
        z.writestr('OEBPS/nav.xhtml', nav, compress_type=d)
        z.writestr('OEBPS/toc.ncx', ncx, compress_type=d)
        z.writestr('OEBPS/style.css', CSS, compress_type=d)
        z.writestr('OEBPS/article.xhtml', page, compress_type=d)
        for name, data, _ in files:
            z.writestr('OEBPS/' + name, data, compress_type=zipfile.ZIP_STORED)
    skipped = sum(1 for v in images.values() if v is None)
    return buf.getvalue(), len(files), skipped


# ------------------------------------------------------------------ koreader
def _read(path):
    try:
        with open(path) as fh:
            return fh.read().strip()
    except OSError:
        return ''


def _port_open(host, timeout=3.0):
    try:
        with socket.create_connection((host, SSH_PORT), timeout=timeout):
            return True
    except OSError:
        return False


def _ssh(host, command, data=None, timeout=120):
    known = os.path.join(STATE_DIR, 'known_hosts')
    return subprocess.run(
        ['ssh', '-p', str(SSH_PORT), '-i', SSH_KEY, '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=6',
         '-o', 'StrictHostKeyChecking=accept-new', '-o', 'UserKnownHostsFile=' + known,
         'root@' + host, command],
        input=data, capture_output=True, timeout=timeout)


def _is_kindle(host):
    """The port answers and our key gets in. Anything else on the LAN that
    happens to listen on the same port is not the Kindle."""
    if not _port_open(host):
        return False
    try:
        return _ssh(host, 'test -d /mnt/us/documents', timeout=20).returncode == 0
    except subprocess.TimeoutExpired:
        return False


_last_scan = [0.0]


def find_kindle():
    """The Kindle's address right now, or None when it is asleep or away."""
    mine = os.path.join(STATE_DIR, 'host')
    tried = []
    for host in (_read(mine), _read(HOST_HINT), os.environ.get('KINDLE_HOST', '')):
        if host and host not in tried:
            tried.append(host)
            if _is_kindle(host):
                return host
    if time.time() - _last_scan[0] < SCAN_EVERY:
        return None
    _last_scan[0] = time.time()
    hosts = [str(h) for h in ipaddress.ip_network(SCAN_NET).hosts()]
    with ThreadPoolExecutor(128) as ex:
        hits = [h for h, ok in zip(hosts, ex.map(lambda h: _port_open(h, 0.7), hosts)) if ok]
    for host in hits:
        if host not in tried and _is_kindle(host):
            log('Kindle found at', host)
            with open(mine, 'w') as fh:
                fh.write(host)
            return host
    return None


def push(host, data, name, stamp=None):
    """Copy the book into DEST. Written under a temporary name and renamed, so
    KOReader never lists half a file. Raises unless the size on the Kindle
    matches. stamp (unix time) becomes the file's modified time: the date sort
    in KOReader then lists the newest share first."""
    dest = DEST + '/' + name
    touch = ''
    if stamp:
        when = time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(stamp))
        touch = ' && { TZ=UTC touch -d %s %s 2>/dev/null || true; }' % (shlex.quote(when), shlex.quote(dest))
    cmd = 'mkdir -p %s && cat > %s && mv %s %s%s && wc -c < %s' % (
        shlex.quote(DEST), shlex.quote(dest + '.part'), shlex.quote(dest + '.part'), shlex.quote(dest), touch, shlex.quote(dest))
    r = _ssh(host, cmd, data=data, timeout=300)
    if r.returncode != 0:
        raise RuntimeError('The Kindle refused the copy: ' + r.stderr.decode('utf-8', 'replace').strip()[-160:])
    got = r.stdout.decode().strip().split()[-1:] or ['']
    if got[0] != str(len(data)):
        raise RuntimeError('The copy came up short (%s of %d bytes)' % (got[0] or '0', len(data)))


# ------------------------------------------------------------------ mail
def mail(cfg, title, data, name):
    msg = EmailMessage()
    msg['From'] = cfg['GMAIL_USER']
    msg['To'] = cfg['KINDLE_EMAIL']
    msg['Subject'] = title                  # Amazon reads the attachment, not the body
    msg.set_content(title + ', sent from Press')
    msg.add_attachment(data, maintype='application', subtype='epub+zip', filename=name)
    with smtplib.SMTP_SSL('smtp.gmail.com', 465, timeout=120) as s:
        s.login(cfg['GMAIL_USER'], cfg['GMAIL_APP_PASSWORD'])
        s.send_message(msg)


def plain(e):
    """An error a person can read in the app."""
    if isinstance(e, smtplib.SMTPAuthenticationError):
        return 'Gmail refused the login (the app password on the Beelink may have changed)'
    if isinstance(e, smtplib.SMTPException):
        return 'Gmail would not take the mail: ' + str(e)[:140]
    if isinstance(e, subprocess.TimeoutExpired):
        return 'The Kindle stopped answering partway through'
    if isinstance(e, RuntimeError):
        return str(e)[:200]
    if isinstance(e, (urllib.error.URLError, OSError)):
        return 'Network trouble on the Beelink: ' + str(e)[:140]
    return (type(e).__name__ + ': ' + str(e))[:200]


def share_time(row):
    """When the article was first shared, as unix time, else None."""
    times = [s.get('shared_at') for s in ((row.get('articles') or {}).get('shares') or []) if s.get('shared_at')]
    try:
        return datetime.datetime.fromisoformat(min(times).replace('Z', '+00:00')).timestamp() if times else None
    except ValueError:
        return None


def handle(row, cfg, host):
    sid = row['id']
    if DELIVERY != 'email' and not host:
        # Not a failure and not a try: the Kindle is asleep. Say so once, wait.
        # Must come before load(), so a waiting send never downloads its article.
        if row.get('note') != WAITING:
            finish(sid, note=WAITING, error=None)
            log('send %s waits: the Kindle is not answering' % sid[:8])
        return
    row = load(sid)
    if not row:
        return
    a = row.get('articles') or {}
    attempts = (row.get('attempts') or 0) + 1
    if not (row.get('profiles') or {}).get('kindle'):
        return finish(sid, status='failed', attempts=attempts, error='No Kindle is set up for this person')
    if a.get('status') != 'ready' or not a.get('content_html'):
        return finish(sid, status='failed', attempts=attempts, error='The article has no cached text to send')
    if DELIVERY == 'email' and not all(cfg.values()):
        return finish(sid, status='failed', attempts=attempts, error='The Kindle address or mail login is missing on the Beelink')
    try:
        data, shown, skipped = build_epub(a)
        if len(data) > MAX_EPUB_BYTES:
            return finish(sid, status='failed', attempts=attempts, error='Too big to send (%.0f MB)' % (len(data) / 1e6))
        name = file_name(a.get('title'))
        if DELIVERY == 'email':
            mail(cfg, (a.get('title') or 'Article').strip(), data, name)
        else:
            push(host, data, name, share_time(row))
    except Exception as e:
        final = attempts >= MAX_ATTEMPTS
        log('send %s failed (try %d of %d): %r' % (sid[:8], attempts, MAX_ATTEMPTS, e))
        return finish(sid, attempts=attempts, error=plain(e), note=None, **({'status': 'failed'} if final else {}))
    where = 'emailed' if DELIVERY == 'email' else 'in KOReader under ' + DEST.rstrip('/').rsplit('/', 1)[-1]
    note = '%s: %s, %.1f MB, %d picture%s' % (where, name, len(data) / 1e6, shown, '' if shown == 1 else 's')
    if skipped:
        note += ', %d skipped' % skipped
    finish(sid, status='sent', attempts=attempts, error=None, note=note,
           sent_at=datetime.datetime.now(datetime.timezone.utc).isoformat())
    log('sent %s %s' % (sid[:8], note))


def main():
    if len(sys.argv) == 4 and sys.argv[1] == '--build':
        with open(sys.argv[2]) as fh:
            a = json.load(fh)
        data, shown, skipped = build_epub(a)
        with open(sys.argv[3], 'wb') as fh:
            fh.write(data)
        print('%s: %d bytes, %d pictures, %d skipped' % (file_name(a.get('title')), len(data), shown, skipped))
        return
    cfg = bridge_values() if DELIVERY == 'email' else {}
    if DELIVERY == 'email':
        log('press-kindle up, by email. kindle address %s, mail login %s' % (
            'set' if cfg['KINDLE_EMAIL'] else 'MISSING', 'set' if cfg['GMAIL_USER'] and cfg['GMAIL_APP_PASSWORD'] else 'MISSING'))
    else:
        log('press-kindle up, by KOReader copy to %s. ssh key %s. auto %s' % (
            DEST, 'found' if os.path.exists(SSH_KEY) else 'MISSING', 'on' if AUTO else 'off'))
    last_auto = 0.0
    while True:
        if AUTO and time.time() - last_auto >= AUTO_EVERY:
            last_auto = time.time()
            try:
                auto_queue()
            except Exception as e:
                log('auto pass failed:', repr(e)[:200])
        try:
            rows = pending()
            host = None
            if rows and DELIVERY == 'email':
                cfg = bridge_values()       # a rotated password takes effect without a restart
            elif rows:
                host = find_kindle()
            for row in rows:
                handle(row, cfg, host)
        except Exception as e:
            log('pass failed:', repr(e)[:200])
        time.sleep(POLL_SECONDS)


if __name__ == '__main__':
    main()
