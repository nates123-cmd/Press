#!/usr/bin/env python3
"""Send to Kindle for Press. Lives on the Beelink at ~/apps/press-kindle.

The app queues a row in `kindle_sends`. This loop picks it up, builds an EPUB
from the cached article (text, pictures, a cover), and emails it to the
Send-to-Kindle address. Amazon converts it and it shows up in the Kindle
library on the next sync.

Standard library only, same as share/server.py.

Why email and why Gmail: Amazon has no API for personal documents, and it only
accepts mail from an approved sender. The media bridge already mails books to
the same Kindle from the same Gmail account, so this reads the three values it
needs (KINDLE_EMAIL, GMAIL_USER, GMAIL_APP_PASSWORD) from the bridge's own env
file, mounted read-only. Nothing is copied, and a rotated password is picked
up here too. Brevo will not do: mail sent as a gmail address through Brevo
fails SPF and Amazon drops it.

    sender.py                               the loop
    sender.py --build article.json out.epub  build one EPUB from a row, send nothing
"""
import datetime
import html
import io
import json
import os
import re
import smtplib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from email.message import EmailMessage
from html.parser import HTMLParser
from xml.dom import minidom

POLL_SECONDS = int(os.environ.get('KINDLE_POLL_SECONDS', '15'))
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
    q = ('kindle_sends?status=eq.pending&order=requested_at&limit=5'
         '&select=id,attempts,profiles(kindle),articles(' + ARTICLE_COLS + ')')
    return api('GET', q) or []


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
    if isinstance(e, (urllib.error.URLError, OSError)):
        return 'Network trouble on the Beelink: ' + str(e)[:140]
    return (type(e).__name__ + ': ' + str(e))[:200]


def handle(row, cfg):
    sid, a = row['id'], row.get('articles') or {}
    attempts = (row.get('attempts') or 0) + 1
    if not (row.get('profiles') or {}).get('kindle'):
        return finish(sid, status='failed', attempts=attempts, error='No Kindle is set up for this person')
    if a.get('status') != 'ready' or not a.get('content_html'):
        return finish(sid, status='failed', attempts=attempts, error='The article has no cached text to send')
    if not all(cfg.values()):
        return finish(sid, status='failed', attempts=attempts, error='The Kindle address or mail login is missing on the Beelink')
    try:
        data, shown, skipped = build_epub(a)
        if len(data) > MAX_EPUB_BYTES:
            return finish(sid, status='failed', attempts=attempts, error='Too big to email (%.0f MB)' % (len(data) / 1e6))
        name = file_name(a.get('title'))
        mail(cfg, (a.get('title') or 'Article').strip(), data, name)
    except Exception as e:
        final = attempts >= MAX_ATTEMPTS
        log('send %s failed (try %d of %d): %r' % (sid[:8], attempts, MAX_ATTEMPTS, e))
        return finish(sid, attempts=attempts, error=plain(e), **({'status': 'failed'} if final else {}))
    note = '%s, %.1f MB, %d picture%s' % (name, len(data) / 1e6, shown, '' if shown == 1 else 's')
    if skipped:
        note += ', %d skipped' % skipped
    finish(sid, status='sent', attempts=attempts, error=None, note=note,
           sent_at=datetime.datetime.now(datetime.timezone.utc).isoformat())
    log('sent %s: %s' % (sid[:8], note))


def main():
    if len(sys.argv) == 4 and sys.argv[1] == '--build':
        with open(sys.argv[2]) as fh:
            a = json.load(fh)
        data, shown, skipped = build_epub(a)
        with open(sys.argv[3], 'wb') as fh:
            fh.write(data)
        print('%s: %d bytes, %d pictures, %d skipped' % (file_name(a.get('title')), len(data), shown, skipped))
        return
    cfg = bridge_values()
    log('press-kindle up. kindle address %s, mail login %s' % (
        'set' if cfg['KINDLE_EMAIL'] else 'MISSING', 'set' if cfg['GMAIL_USER'] and cfg['GMAIL_APP_PASSWORD'] else 'MISSING'))
    while True:
        try:
            rows = pending()
            if rows:
                cfg = bridge_values()       # a rotated password takes effect without a restart
            for row in rows:
                handle(row, cfg)
        except Exception as e:
            log('pass failed:', repr(e)[:200])
        time.sleep(POLL_SECONDS)


if __name__ == '__main__':
    main()
