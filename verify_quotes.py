"""Check every footnote quote in an answer against the raw text of its source page.

Footnote format, one per line:
    [^1]: https://example.com/page "sentence copied verbatim from the page"
Quotes may use "..." / “...” / 「...」. Join omitted parts with … (parts must appear in order).
When the figures exist only in a chart image, cite the image (summary in your own words):
    [^2]: https://example.com/page [image: https://example.com/chart.png] "figures and conditions read from the chart"
The script checks that the image is on that page and loads as an image. It cannot read the figures:
someone has to look at the image.

Usage:
    python -X utf8 verify_quotes.py answer.md
    python -X utf8 verify_quotes.py --text URL    # print a page's raw text (copy quotes from here)
    python -X utf8 verify_quotes.py --images URL  # list a page's images as "URL | alt text"
    python -X utf8 verify_quotes.py --download-image IMAGE_URL [--out PATH]   # save an image to look at, print its path
                                                  # (PATH ending in / or \\ is a folder)
    python -X utf8 verify_quotes.py --selftest
    python -X utf8 verify_quotes.py --check-support [--support-threshold 0.7] answer.md
Exit code 0 when every quote and cited image is found, every body link is footnoted, every footnote line
parses and every [^N] above Unverified is defined; 1 otherwise.

Optional extras, used only when needed:
    pip install pdfminer.six                           # PDF sources
    pip install playwright && playwright install chromium   # pages rendered by JavaScript

--check-support (opt-in second check): after the string match, asks the Gemini Decision 2 API whether
each verified quote really supports the body sentence that cites it. Needs GEMINI_API_KEY (environment
variable; on Windows also the user environment). The claim, the quote and an excerpt of the page are
sent to Google. It is a quick screen for public material, not a replacement for the cold read.
"""
import argparse
import contextlib
import functools
import gzip
import hashlib
import html
import html.parser
import http.client
import io
import json
import os
import re
import ssl
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zlib

# A bare URL or [name](URL); models vary in how they write it.
FOOTNOTE = re.compile(r'^\[\^([^\]]+)\]:\s*(?:\[[^\]]*\]\()?(https?://[^\s)]+)\)?\s*[「"“](.+)[」"”]\s*$')
# The same with [image: URL] (or [img: URL]) between the page and the summary.
IMAGE_FOOTNOTE = re.compile(
    r'^\[\^([^\]]+)\]:\s*(?:\[[^\]]*\]\()?(https?://[^\s)]+)\)?\s*'
    r'\[(?:image|img)\s*[:：]\s*(?:\[[^\]]*\]\((https?://[^\s\]]+)\)|(https?://[^\s\]]+))\s*\]\s*[「"“](.+)[」"”]\s*$', re.I)
DEFINITION = re.compile(r'^\s*\[\^([^\]]+)\]:')  # any line meant as a footnote, well-formed or not
IMAGE_PATH = re.compile(r'\.(?:png|jpe?g|webp|gif|avif)$', re.I)
# Heading that opens the unverified section, in the languages users most often answer in.
UNVERIFIED = re.compile(r'unverified|未確認|未验证|未驗證|미확인|non vérifié|no verificado|nicht verifiziert', re.I)
USER_AGENT = 'verified-research/1.0 (+https://github.com/MetamoL/skills)'
MIN_TEXT = 200  # shorter than this, the page body did not come through
MAX_HTML_BYTES = 10 * 1024 * 1024    # text responses, before and after gzip
MAX_BINARY_BYTES = 30 * 1024 * 1024  # images, PDFs and anything else
MAX_SRCSET = 16 * 1024  # characters of one srcset attribute that are read

DECISIONS_URL = 'https://generativelanguage.googleapis.com/v1beta/decisions'
DECISIONS_MODEL = 'gemini-decision-2'
SUPPORT_THRESHOLD = 0.70  # noul at or above this counts as SUPPORTED
LOW_CONFIDENCE = 0.6
SUPPORT_QUESTION = {
    'supports_claim': {
        'type': 'noul',
        'instructions': (
            'You are given a CLAIM from an answer, the QUOTE that is footnoted to it, and an EXCERPT of the source '
            'page around the quote. Does the quote really support the claim as worded? Judge strictly: the quote '
            'must state what the claim states, not merely a related topic.'
        ),
        'criteria': {
            'true_description': 'The quote directly supports the claim: same subject, same figures, same scope and strength.',
            'false_description': (
                'The quote is unrelated, takes the claim out of context, or the claim exaggerates, generalises or '
                'overstates what the quote says.'
            ),
        },
    },
}


class Unfetchable(Exception):
    pass


class Refused(Unfetchable):
    """The site refuses automated readers; respect that and find another copy."""

    def __init__(self, code):
        super().__init__(f'HTTP {code}, site refuses automated access: cite an official API (e.g. Europe PMC for PubMed), DOI/abstract page, or archive copy instead')
        self.code = code


class CannotSave(Exception):
    """A local problem with --out, not a problem with the source."""


class SupportError(Exception):
    """A failed support request. fatal: later requests would fail the same way, so stop asking."""

    def __init__(self, message, fatal=False):
        super().__init__(message)
        self.fatal = fatal


def norm(text):
    # Ignore width, case and whitespace (CJK text has no spaces between words, so drop them all).
    text = unicodedata.normalize('NFKC', text).lower()
    text = text.replace('’', "'").replace('‘', "'").replace('“', '"').replace('”', '"')
    return re.sub(r'[\s|`]+', '', text)  # | and ` too: models quote markdown tables and code spans


def page_text(raw):
    raw = re.sub(r'(?is)<(script|style|noscript)[^>]*>.*?</\1>', ' ', raw)
    return html.unescape(re.sub(r'<[^>]+>', ' ', raw))


def quote_parts(quote):
    for part in re.split(r'…|\.\.\.', quote):
        # A quoted sentence may end where the page's heading or clause has no full stop.
        part = norm(part).strip('.,;:!?。、．，')
        if part:
            yield part


def contains(page, quote):
    pos = 0
    for part in quote_parts(quote):
        pos = page.find(part, pos)
        if pos < 0:
            return False
        pos += len(part)
    return True


def locate(page, quote):
    # (start, end) of the quote within the normalized page, or None.
    start, pos = None, 0
    for part in quote_parts(quote):
        found = page.find(part, pos)
        if found < 0:
            return None
        if start is None:
            start = found
        pos = found + len(part)
    return None if start is None else (start, pos)


def pdf_text(data):
    try:  # pdfminer.six over pypdf: pypdf garbles CJK fonts without a ToUnicode map
        from pdfminer.high_level import extract_text
    except ImportError:
        raise Unfetchable('PDF: run `pip install pdfminer.six`')
    return extract_text(io.BytesIO(data))


def decode_html(data, charset):
    # Servers often omit the charset (Shift_JIS pages in particular); fall back to the page's own <meta>.
    if not charset:
        m = re.search(rb'charset=["\']?([\w-]+)', data[:4096], re.I)
        charset = m.group(1).decode() if m else 'utf-8'
    try:
        return data.decode(charset, errors='replace')
    except LookupError:
        return data.decode('utf-8', errors='replace')


@functools.lru_cache(maxsize=None)
def rendered(url):
    # (text, HTML, final URL) of the page after its JavaScript ran.
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise Unfetchable('page needs JavaScript: run `pip install playwright && playwright install chromium`')
    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            page = browser.new_page()
            page.goto(url, timeout=30000)
            page.wait_for_load_state('networkidle', timeout=15000)
            return page.inner_text('body'), page.content(), page.url
        finally:
            browser.close()


def require_http(url):
    # urllib would also open file:, ftp: and data: URLs.
    try:
        scheme = urllib.parse.urlsplit(url).scheme
    except ValueError as e:
        raise Unfetchable(f'invalid URL: {e}')
    if scheme not in ('http', 'https'):
        raise Unfetchable('not an http(s) URL')


class _HttpOnlyRedirect(urllib.request.HTTPRedirectHandler):
    # newurl is already joined with the page URL. urllib refuses file: itself but would follow ftp:.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            require_http(newurl)
        except Unfetchable as e:
            raise Unfetchable(f'HTTP {code}, redirect refused: {e}')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def read_limited(res, ctype):
    # The body of a response, un-gzipped; Unfetchable when it is too large, damaged or cut short.
    limit = MAX_HTML_BYTES if re.search(r'text|html|xml|json', ctype, re.I) else MAX_BINARY_BYTES
    data = res.read(limit + 1)
    if len(data) <= limit and getattr(res, 'length', None):
        # Unlike read(), read(n) does not complain when the connection closes early.
        raise Unfetchable('response cut short')
    if len(data) <= limit and res.headers.get('Content-Encoding', '').strip().lower() in ('gzip', 'x-gzip'):
        try:
            data = gzip.GzipFile(fileobj=io.BytesIO(data)).read(limit + 1)
        except (OSError, EOFError, zlib.error) as e:
            raise Unfetchable(f'damaged gzip response: {e}')
    if len(data) > limit:
        raise Unfetchable(f'response too large (over {limit // 1024 // 1024} MB)')
    return data


def download(url, *handlers):
    # (bytes, content type, charset, final URL). handlers: extra urllib handlers, for the selftest.
    require_http(url)
    ascii_url = urllib.parse.quote(url, safe="%/:=&?~#+!$,;'@()*[]")
    req = urllib.request.Request(ascii_url, headers={'User-Agent': USER_AGENT})
    ctx = ssl.create_default_context()
    ctx.options |= getattr(ssl, 'OP_LEGACY_SERVER_CONNECT', 0x4)  # older government servers need it
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), _HttpOnlyRedirect(), *handlers)
    try:
        with opener.open(req, timeout=20) as res:
            ctype = res.headers.get('Content-Type', '')
            return read_limited(res, ctype), ctype, res.headers.get_content_charset(), res.geturl()
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 429, 451):
            raise Refused(e.code)
        if 300 <= e.code < 400:
            raise Unfetchable(f'HTTP {e.code}, redirect refused')
        raise Unfetchable(f'HTTP {e.code}')


def is_pdf(data, ctype):
    return 'pdf' in ctype or data[:5] == b'%PDF-'


def fetch(url, get=download):
    data, ctype, charset, _ = get(url)
    if is_pdf(data, ctype):
        return pdf_text(data)
    text = page_text(decode_html(data, charset))
    if len(norm(text)) < MIN_TEXT:
        text = rendered(url)[0]
    return text


# ---- images: charts whose figures are not in the page text ----

def srcset_urls(value):
    # URLs of a srcset, largest first. URLs may contain commas: only a comma at the end of a URL or after its
    # size separates candidates. One pass from left to right, so a hostile value cannot make it slow.
    cut = len(value) > MAX_SRCSET
    value = value[:MAX_SRCSET]
    found, pos = [], 0
    while True:
        pos = re.compile(r'[\s,]*').match(value, pos).end()
        token = re.compile(r'\S+').match(value, pos)
        if not token:
            break
        url, pos = token.group().rstrip(','), token.end()
        size = 1.0
        if url == token.group():  # no comma right after the URL: its size runs to the next comma
            end = value.find(',', pos)
            end = len(value) if end < 0 else end
            if cut and end == len(value):
                break  # the limit fell inside this candidate
            m = re.match(r'\s*(\d+(?:\.\d+)?)[wx]', value[pos:end])
            size, pos = float(m.group(1)) if m else 1.0, end
        found.append((url, size))
    return [url for url, _ in sorted(found, key=lambda c: -c[1])]


class ImageCollector(html.parser.HTMLParser):
    """images: {URL: alt}, one entry per <img> (its largest version) and per link to an image file.
    urls: every image URL on the page, the smaller srcset versions and skipped ones included."""

    def __init__(self, base):
        super().__init__()
        self.base = base
        self.images, self.urls, self.skipped = {}, set(), 0
        self.link = None  # image link currently open; it takes the alt text of the <img> inside it

    def resolve(self, url):
        try:
            parts = urllib.parse.urlsplit(urllib.parse.urljoin(self.base, (url or '').strip()))
            if parts.scheme not in ('http', 'https'):
                return None
            # Encode what would end the URL inside a footnote, so that --images output can be pasted as is.
            quoted = (re.sub(r'[\s\[\]]', lambda m: urllib.parse.quote(m.group()), part) for part in parts[2:])
            return urllib.parse.urlunsplit((*parts[:2], *quoted))
        except ValueError:
            return None

    def add(self, candidates, alt, noise=False):
        urls = [u for u in map(self.resolve, candidates) if u]
        self.urls.update(urls)
        shown = next((u for u in urls if not urllib.parse.urlsplit(u).path.lower().endswith('.svg')), None)
        if noise or not shown:
            self.skipped += 1
            return None
        self.images[shown] = self.images.get(shown) or alt
        return shown

    def handle_starttag(self, tag, attrs):
        a = {k: v or '' for k, v in attrs}
        if tag == 'base' and a.get('href'):
            self.base = self.resolve(a['href']) or self.base
        elif tag == 'a':
            url = self.resolve(a.get('href')) if a.get('href') else None
            is_image = url and IMAGE_PATH.search(urllib.parse.urlsplit(url).path)
            self.link = self.add([url], '') if is_image else None
        elif tag in ('img', 'source'):
            sets = [u for k in ('data-srcset', 'data-lazy-srcset', 'srcset') for u in srcset_urls(a.get(k, ''))]
            # Lazy-loading pages put a placeholder in src and the real image in data-*.
            # <source src> is video or audio, not an image.
            single = [a[k] for k in ('data-src', 'data-lazy-src', 'data-original', 'src') if a.get(k)] if tag == 'img' else []
            if not sets and not single:
                return
            alt = re.sub(r'\s+', ' ', a.get('alt', '')).strip()[:200]
            pixel = any(re.fullmatch(r'[0-2](px)?', a.get(k, '').strip()) for k in ('width', 'height'))
            self.add(sets + single, alt, noise=pixel)
            if self.link:
                self.images[self.link] = self.images[self.link] or alt

    def handle_endtag(self, tag):
        if tag == 'a':
            self.link = None


def collect_images(raw, base):
    collector = ImageCollector(base)
    collector.feed(raw)
    collector.close()
    return collector


def page_images(url, get=download):
    data, ctype, charset, final = get(url)
    if is_pdf(data, ctype) or image_type(data):
        raise Unfetchable('not an HTML page, so it has no image list')
    raw = decode_html(data, charset)
    found = collect_images(raw, final)
    if not found.images or len(norm(page_text(raw))) < MIN_TEXT:
        try:
            _, raw, final = rendered(url)
            found = collect_images(raw, final)
        except Exception:
            if not found.images:
                raise
    return found


def image_key(url):
    # What identifies an image: ignore scheme, fragment and percent-encoding style. The query is ignored only
    # for a path that names an image file (?ver=2, ?w=600); in /image.php?id=7 the query is the image.
    parts = urllib.parse.urlsplit(url)
    path = urllib.parse.unquote(parts.path)
    host = re.sub(r':(80|443)$', '', parts.netloc.lower())
    return host, path, '' if IMAGE_PATH.search(path) else urllib.parse.unquote(parts.query)


def image_type(data):
    # Judge by the bytes: error pages are sometimes served as image/*.
    for magic, ext in ((b'\x89PNG\r\n\x1a\n', 'png'), (b'\xff\xd8\xff', 'jpg'), (b'GIF87a', 'gif'), (b'GIF89a', 'gif')):
        if data.startswith(magic):
            return ext
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'webp'
    if data[4:8] == b'ftyp':
        # AVIF: named as the major brand, or listed as compatible under a generic HEIF major brand.
        box = data[:min(int.from_bytes(data[:4], 'big'), 4096)]
        compatible = {box[i:i + 4] for i in range(16, len(box), 4)}
        major = data[8:12]
        if major in (b'avif', b'avis') or major in (b'mif1', b'msf1') and compatible & {b'avif', b'avis'}:
            return 'avif'
    return None


def fetch_image(url, get=download):
    # (bytes, extension) of a real image, or Unfetchable.
    require_http(url)
    try:
        data, ctype, _, _ = get(url)
    except Refused as e:
        raise Unfetchable(f'HTTP {e.code}, site refuses automated access to the image: quote text that states the figure, or list it under Unverified')
    ext = image_type(data)
    if not ext:
        if 'svg' in ctype:
            raise Unfetchable('SVG is text: read it with --text and quote it')
        raise Unfetchable(f'not a PNG/JPEG/WebP/GIF/AVIF image (Content-Type: {ctype or "none"})')
    return data, ext


def save_image(url, out=None, get=download):
    if out is not None and not out.strip():
        raise CannotSave('--out is empty')
    data, ext = fetch_image(url, get)
    stem = re.sub(r'[^\w-]+', '_', os.path.splitext(urllib.parse.urlsplit(url).path.split('/')[-1])[0])[:60] or 'image'
    name = f'{stem}-{hashlib.sha256(url.encode()).hexdigest()[:8]}.{ext}'
    if out is None:
        out = os.path.join(tempfile.gettempdir(), 'verified-research', name)
    elif out.endswith(('/', '\\')):
        out = os.path.join(out[:-1] + os.sep, name)
    elif os.path.isdir(out):
        out = os.path.join(out, name)
    elif os.path.splitext(out)[1].lower().replace('.jpeg', '.jpg') != f'.{ext}':
        print(f'note: the file is really .{ext}; a viewer that trusts the extension may fail', file=sys.stderr)
    try:
        out = os.path.abspath(out)
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, 'wb') as f:
            f.write(data)
    except (OSError, ValueError) as e:
        raise CannotSave(e)
    return out


def parse_footnote(line):
    # (label, page URL, image URL or None, quote), or None when the line is not a footnote.
    m = FOOTNOTE.match(line)
    if m:
        label, url, quote = m.groups()
        return label, url, None, quote
    m = IMAGE_FOOTNOTE.match(line)
    if m:
        label, url, named, bare, quote = m.groups()
        return label, url, named or bare, quote
    return None


def is_unverified_heading(line):
    # Match a section heading like "## Unverified", "**未確認**", "Unverified:", not prose like "Some facts are unverified."
    stripped = line.strip()
    if not stripped or len(stripped) > 80:
        return False
    cleaned = re.sub(r'^[#>*\s_`-]+|[*:_\s`-]+$', '', stripped)
    if not cleaned or len(cleaned) > 40:
        return False
    if re.search(r'[.。!?！？]$', cleaned):
        return False
    return bool(UNVERIFIED.fullmatch(cleaned))


def unchecked_links(raw, footnote_urls):
    # A link in the body (above the unverified section) that no footnote checks is a bypass.
    found = []
    for line in raw:
        if is_unverified_heading(line):
            break
        if DEFINITION.match(line):
            continue
        for url in re.findall(r'https?://[^\s)\]」>]+', line):
            if url not in footnote_urls:
                print(f'UNCHECKED LINK in body (move it to a footnote with a quote): {url}')
                found.append(url)
    return found


def malformed_footnotes(raw):
    # A footnote line the parser cannot read would otherwise go unchecked without a word.
    found = [(m.group(1), line.strip()) for line in raw for m in [DEFINITION.match(line)] if m and not parse_footnote(line)]
    for label, line in found:
        print(f'[^{label}] MALFORMED footnote, not checked: {line[:200]}\n    write it on one unindented line as [^1]: PAGE_URL "verbatim quote"'
              ' or [^1]: PAGE_URL [image: IMAGE_URL] "what the image shows"')
    return found


def undefined_footnotes(raw):
    # [^N] cited above the unverified section without any [^N]: line. Code is skipped: there [^...] is
    # usually a regular expression.
    defined = {m.group(1) for line in raw for m in [DEFINITION.match(line)] if m}
    found, fences = [], []  # open fences: (its marks, is it code)
    for line in raw:
        m = re.match(r'\s*(```+(?!.*`)|~~~+)\s*(\w*)', line)
        code = bool(fences) and fences[-1][1]
        if m and fences and not m.group(2) and m.group(1).startswith(fences[-1][0]):
            fences.pop()
        elif m and not code:
            # An answer wrapped whole in ```markdown is still an answer.
            fences.append((m.group(1), m.group(2).lower() not in ('markdown', 'md')))
        if m or code:
            continue
        if is_unverified_heading(line):
            break
        if DEFINITION.match(line):
            continue
        for marker in MARKER.findall(re.sub(r'`[^`]*`', ' ', line)):
            label = marker[2:-1]
            if label not in defined and label not in found:
                print(f'[^{label}] UNDEFINED FOOTNOTE (cited in the body, but there is no [^{label}]: line)')
                found.append(label)
    return found


# ---- --check-support: does the quote support the claim that cites it? ----

MARKER = re.compile(r'\[\^[^\]]+\]')
MAX_CLAIM = 1500
MAX_QUOTE = 1000
SAFETY_CODES = frozenset({'safety', 'prohibited_content', 'blocklist', 'image_safety', 'content_blocked'})
# Split after sentence-ending punctuation (plus any trailing closing quotes and attached [^n] markers),
# without splitting inside decimals like "3.14".
_SENTENCE_SPLIT = re.compile(
    r'(?:(?<=[。！？])|(?<![0-9])(?<=[.!?])(?![0-9]))'
    r'(?:["\'”’」』）\)]*\s*(?:\[\^[^\]]+\]\s*)*)(?=\s|$|[^\s\]\)」』”’])'
)


def _split_sentences(line):
    # Split a body line into sentence segments keeping attached footnote markers with their sentence.
    parts = []
    start = 0
    for m in _SENTENCE_SPLIT.finditer(line):
        end = m.end()
        seg = line[start:end].strip()
        if seg:
            parts.append(seg)
        start = end
    tail = line[start:].strip()
    if tail:
        parts.append(tail)
    return parts or [line]


def extract_claims(raw, label):
    # Body sentences (above the Unverified heading) that cite [^label]; '' when nothing cites it.
    marker = f'[^{label}]'
    claims = []
    for line in raw:
        if is_unverified_heading(line):
            break
        if line.startswith('[^') or marker not in line:
            continue
        for seg in _split_sentences(line):
            if marker not in seg:
                continue
            text = MARKER.sub('', seg)
            text = re.sub(r'\s+', ' ', text).strip()
            if text:
                claims.append(text)
    return '\n'.join(claims)[:MAX_CLAIM]


def excerpt(page, quote, width=300, limit=2000):
    # Original (un-normalized) page text around the quote, so the model sees real context. '' if not locatable.
    flat, index = [], []
    for i, ch in enumerate(page):
        n = norm(ch)
        flat.append(n)
        index.extend([i] * len(n))
    span = locate(''.join(flat), quote)
    if not span:
        return ''
    a = max(0, index[span[0]] - width)
    b = min(len(page), index[span[1] - 1] + 1 + width)
    return re.sub(r'\s+', ' ', page[a:min(b, a + limit)]).strip()


def build_input(claim, quote, around):
    return f'CLAIM:\n{claim}\n\nQUOTE:\n{quote[:MAX_QUOTE]}\n\nEXCERPT:\n{around or "(not available)"}'


def build_request(claim, quote, around):
    return {'model': DECISIONS_MODEL, 'input': build_input(claim, quote, around), 'questions': SUPPORT_QUESTION}


def _registry_key():
    if sys.platform != 'win32':
        return None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment') as k:
            value, _ = winreg.QueryValueEx(k, 'GEMINI_API_KEY')
    except (OSError, ImportError):
        return None
    return value if isinstance(value, str) else None


def get_api_key(environ=None, registry=_registry_key):
    # Process environment first; on Windows a variable set after this shell started lives only in the registry.
    environ = os.environ if environ is None else environ
    return (environ.get('GEMINI_API_KEY') or registry() or '').strip() or None


def scrub(text, key):
    return text.replace(key, '***') if key else text


def _valid_header_key(key):
    return bool(key) and all(33 <= ord(ch) <= 126 for ch in key)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise SupportError(f'HTTP {code}: redirect refused to protect GEMINI_API_KEY', fatal=True)


def _default_support_urlopen(req, timeout=60):
    return urllib.request.build_opener(_NoRedirect()).open(req, timeout=timeout)


def ask_support(key, payload, urlopen=None):
    # One Decision 2 request. Returns (noul, confidence). Raises SupportError; its message never holds the key.
    if not _valid_header_key(key):
        raise SupportError('invalid GEMINI_API_KEY (contains whitespace, control or non-ASCII characters)', fatal=True)
    urlopen = urlopen or _default_support_urlopen
    req = urllib.request.Request(
        DECISIONS_URL, data=json.dumps(payload).encode('utf-8'), method='POST',
        headers={'Content-Type': 'application/json'})
    req.add_unredirected_header('x-goog-api-key', key)
    try:
        with urlopen(req, timeout=60) as res:
            body = res.read()
    except SupportError:
        raise
    except urllib.error.HTTPError as e:
        detail = err_code = ''
        try:
            raw = e.read(2000).decode('utf-8', errors='replace')
            try:
                err_obj = json.loads(raw).get('error', {})
                detail = str(err_obj.get('message') or '')
                err_code = str(err_obj.get('code') or '')
            except (ValueError, KeyError, TypeError, AttributeError):
                detail = raw
        except Exception:
            pass
        detail = re.sub(r'\s+', ' ', scrub(detail, key)).strip()[:200]
        if e.code == 400:
            if err_code.lower() in SAFETY_CODES:
                raise SupportError(f'HTTP 400: blocked by safety filter ({err_code}: {detail or "no detail"})')
            if 'api key' in detail.lower() or err_code.upper() == 'API_KEY_INVALID':
                raise SupportError(f'HTTP 400: API key rejected ({detail or "check GEMINI_API_KEY"})', fatal=True)
            raise SupportError(f'HTTP 400: bad request ({detail or "no detail"})')
        if e.code == 429:
            raise SupportError('HTTP 429: rate limited, wait and rerun', fatal=True)
        if e.code in (401, 403):
            raise SupportError(f'HTTP {e.code}: the API key was refused (check GEMINI_API_KEY)', fatal=True)
        raise SupportError(f'HTTP {e.code} ({detail or "no detail"})')
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
        raise SupportError(scrub(f'network failure: {getattr(e, "reason", e)}', key), fatal=True)
    try:
        answer = json.loads(body)['answers']['supports_claim']
        ans_type = answer.get('type', 'noul')
        noul = answer['noul']
        confidence = answer.get('confidence')
    except (ValueError, KeyError, TypeError, AttributeError):
        raise SupportError('unexpected response (no answers.supports_claim.noul)')
    numeric = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
    if ans_type != 'noul':
        raise SupportError(f'unexpected response (expected type noul, got {ans_type!r})')
    if not numeric(noul) or not 0 <= noul <= 1:
        raise SupportError('unexpected response (noul is not a probability in [0, 1])')
    if confidence is not None and (not numeric(confidence) or not 0 <= confidence <= 1):
        raise SupportError('unexpected response (confidence is not a probability in [0, 1])')
    return noul, confidence


def judge(noul, confidence, threshold):
    # noul is a probability over the whole [0, 1]; 0.0 and 1.0 are legitimate answers.
    status = 'SUPPORTED' if noul >= threshold else 'WEAK/UNSUPPORTED'
    note = ' (low confidence: read it yourself)' if confidence is not None and confidence < LOW_CONFIDENCE else ''
    return status, note


def check_support(items, raw, key, threshold, ask=ask_support):
    # items: (label, quote, page text) for footnotes whose quote was found on the page. Returns failures.
    bad = {'weak': 0, 'error': 0}
    supported = unreferenced = 0
    stop = None
    for label, quote, page in items:
        claim = extract_claims(raw, label)
        if not claim:  # never send an empty claim to the API
            print(f'[^{label}] UNREFERENCED (no body sentence cites it; not sent to the API)')
            unreferenced += 1
            continue
        if stop:
            print(f'[^{label}] SUPPORT NOT CHECKED ({stop})')
            bad['error'] += 1
            continue
        try:
            noul, confidence = ask(key, build_request(claim, quote, excerpt(page, quote)))
        except SupportError as e:
            print(f'[^{label}] SUPPORT ERROR ({e})')
            bad['error'] += 1
            stop = str(e) if e.fatal else None
            continue
        status, note = judge(noul, confidence, threshold)
        conf = '' if confidence is None else f' confidence={confidence:.2f}'
        print(f'[^{label}] {status} noul={noul:.2f}{conf}{note}')
        if status == 'SUPPORTED':
            supported += 1
        else:
            bad['weak'] += 1
            print(f'    claim: {claim}\n    quote: "{quote}"')
    print(f'{supported}/{len(items)} claims supported (threshold {threshold:.2f}; {bad["weak"]} weak, '
          f'{bad["error"]} errors, {unreferenced} unreferenced)')
    return bad['weak'] + bad['error']


def check_image(label, url, image, get):
    # Is the cited image on the cited page, and is it really an image? Prints the result, returns True when both hold.
    try:
        known = {image_key(u) for u in page_images(url, get).urls}
    except Exception as e:
        print(f'[^{label}] UNFETCHABLE ({e}) {url}')
        return False
    if image_key(image) not in known:
        print(f'[^{label}] IMAGE NOT ON PAGE {url}\n    {image}')
        return False
    try:
        fetch_image(image, get)
    except Exception as e:
        print(f'[^{label}] IMAGE UNFETCHABLE ({e}) {image}')
        return False
    print(f'[^{label}] IMAGE OK (on the page and loads; the figures still need a second look at the image)')
    return True


def check(path, support=None, key=None, get=download, ask=ask_support):
    cache, pages = {}, {}
    get = functools.lru_cache(maxsize=None)(get)  # text and image footnotes share each download
    with open(path, encoding='utf-8') as f:
        raw = f.read().splitlines()
    lines = [note for note in map(parse_footnote, raw) if note]
    broken = malformed_footnotes(raw) + undefined_footnotes(raw)
    if not lines:
        if not broken:
            print('No footnotes found (format: [^1]: URL "quote")')
        return 1
    loose = len(unchecked_links(raw, {u for _, url, image, _ in lines for u in (url, image)}))
    bad = 0
    verified, images = [], []
    for label, url, image, quote in lines:
        if image:
            if check_image(label, url, image, get):
                images.append(label)
            else:
                bad += 1
            continue
        try:
            if url not in cache:
                pages[url] = fetch(url, get)
                cache[url] = norm(pages[url])
            text = cache[url]
            if len(text) < MIN_TEXT:
                raise Unfetchable('no page text')
        except Exception as e:  # unfetchable is reported apart from "quote not on page"
            print(f'[^{label}] UNFETCHABLE ({e}) {url}')
            bad += 1
            continue
        if contains(text, quote):
            print(f'[^{label}] OK')
            verified.append((label, quote, pages[url]))
        else:
            print(f'[^{label}] NOT ON PAGE {url}\n    "{quote}"')
            bad += 1
    cited = sum(1 for note in lines if note[2])
    if len(lines) > cited:
        print(f'{len(verified)}/{len(lines) - cited} quotes verified')
    if cited:
        print(f'{len(images)}/{cited} cited images verified (on the page and loads)')
    weak = 0
    if support is not None:
        for label in images:
            print(f'[^{label}] IMAGE FOOTNOTE, not sent to the API: another model must look at the image in the cold read '
                  '(画像脚注：Cold Read で別モデルが画像を直接目視確認すること)')
        if verified or not images:
            print('--check-support: sending claims, quotes and page excerpts to the Gemini API', file=sys.stderr)
            weak = check_support(verified, raw, key, support, ask)
    return 1 if bad or loose or weak or broken else 0


def selftest():
    page = norm(page_text('<p>東京都最低賃金は<b>10月1日</b>から\n時間額1,280円</p><script>x</script>'))
    assert contains(page, '時間額１，２８０円')
    assert contains(page, '東京都最低賃金は…1,280円')
    assert not contains(page, '1,280円…東京都')
    assert not contains(page, 'x')
    assert contains(norm('The API is  Closed to new customers.'), 'the api is closed…customers')
    assert contains(norm('Python is officially supported Binary releases'), 'Python is officially supported.')
    assert contains(norm('26.x Active LTS Lithium'), '26.x | Active LTS | Lithium')
    assert not contains(norm('price 1,280 yen'), '1,290')
    assert contains(norm('io_method=io_uring is available'), '`io_method=io_uring` is available')
    sjis = '<meta charset="Shift_JIS"><p>軽減税率</p>'.encode('cp932')
    assert '軽減税率' in decode_html(sjis, None)
    assert FOOTNOTE.match('[^1]: https://a.example/b 「引用」').groups() == ('1', 'https://a.example/b', '引用')
    assert FOOTNOTE.match('[^2]: [name](https://a.example/b) "quote"').groups() == ('2', 'https://a.example/b', 'quote')
    for heading in ('**Unverified**', '**未確認**'):
        body = ['Answer [doc](https://a.example/b)', 'see https://c.example/d', heading, 'https://e.example/f']
        assert unchecked_links(body, {'https://a.example/b'}) == ['https://c.example/d']
    with contextlib.redirect_stdout(io.StringIO()):  # the checks below print their reports; keep the output quiet
        selftest_support()
        selftest_images()
        selftest_download()
        selftest_footnotes()
    print('selftest ok')
    return 0


def selftest_support():
    # Claim extraction: several footnotes, nothing after Unverified, unreferenced footnotes.
    doc = [
        'Some facts are unverified. 結論は A です。[^1]',
        '- B も成り立つ。[^2] 同時に C でもある。[^1]',
        '[^1]: https://a.example/x "quote one"',
        '**未確認**',
        'D は不明[^3]',
        '[^3]: https://a.example/z "quote three"',
    ]
    assert extract_claims(doc, '1') == '結論は A です。\n同時に C でもある。'
    assert extract_claims(doc, '2') == '- B も成り立つ。'
    assert extract_claims(doc, '3') == ''  # cited only below Unverified
    assert extract_claims(doc, '9') == ''
    assert extract_claims(['x[^10]'], '1') == ''  # [^1] is not a prefix match of [^10]
    long_line = 'Old sentence. ' * 40 + 'It costs 3.14 USD.[^2][^1] ' + 'Next sentence. ' * 40
    assert extract_claims([long_line], '1') == 'It costs 3.14 USD.'
    assert extract_claims([long_line], '2') == 'It costs 3.14 USD.'
    # Excerpt comes from the original text, around the quote only.
    pg = 'intro ' * 200 + 'Rates rose to 5% in 2024. ' + 'outro ' * 200
    ex = excerpt(pg, 'rates rose…2024')
    assert 'Rates rose to 5% in 2024.' in ex and len(ex) < 800
    assert excerpt(pg, 'not on this page') == ''
    # Request JSON: documented shape, nothing secret in it.
    req = build_request('claim X', 'quote Y', 'around Z')
    q = req['questions']['supports_claim']
    assert req['model'] == 'gemini-decision-2' and q['type'] == 'noul' and q['instructions']
    assert q['criteria']['true_description'] and q['criteria']['false_description']
    assert req['input'] == 'CLAIM:\nclaim X\n\nQUOTE:\nquote Y\n\nEXCERPT:\naround Z'
    assert json.loads(json.dumps(req)) == req
    # noul is judged over the full [0, 1]; low confidence only adds a note.
    assert judge(0.0, 0.9, 0.7) == ('WEAK/UNSUPPORTED', '')
    assert judge(1.0, 0.9, 0.7) == ('SUPPORTED', '')
    assert judge(0.7, 0.9, 0.7)[0] == 'SUPPORTED'
    assert judge(0.69, 0.9, 0.7)[0] == 'WEAK/UNSUPPORTED'
    assert 'low confidence' in judge(0.9, 0.59, 0.7)[1] and judge(0.9, 0.6, 0.7)[1] == ''
    assert judge(0.9, None, 0.7) == ('SUPPORTED', '')

    # The API call, with the network replaced.
    key = 'SECRET-KEY-123'
    seen = {}

    class Reply:
        def __init__(self, body):
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n=-1):
            return self.body

    def opener_ok(body):
        def opener(req, timeout=None):
            seen['url'], seen['method'] = req.full_url, req.get_method()
            seen['headers'] = {k.lower(): v for k, v in req.header_items()}
            seen['data'] = json.loads(req.data)
            return Reply(json.dumps(body).encode())
        return opener

    def opener_http(code, text):
        def opener(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, code, 'err', {}, io.BytesIO(text.encode()))
        return opener

    def fails(opener):
        try:
            ask_support(key, req, opener)
        except SupportError as e:
            assert key not in str(e), 'API key leaked into an error'
            return e
        raise AssertionError('expected SupportError')

    for noul in (0.0, 1.0, 0.5):  # no [0.01, 0.99] clamp
        assert ask_support(key, req, opener_ok({'answers': {'supports_claim': {'type': 'noul', 'noul': noul, 'confidence': 0.8}}})) == (noul, 0.8)
    assert seen['url'] == 'https://generativelanguage.googleapis.com/v1beta/decisions' and seen['method'] == 'POST'
    assert seen['headers']['x-goog-api-key'] == key and seen['headers']['content-type'] == 'application/json'
    assert seen['data'] == req and key not in json.dumps(seen['data'])
    # Safety filter code vs invalid key vs bad request
    for sc in SAFETY_CODES:
        e = fails(opener_http(400, json.dumps({'error': {'code': sc, 'message': f'Rejected key={key}'}})))
        assert 'safety filter' in str(e) and sc in str(e) and not e.fatal
    e = fails(opener_http(400, json.dumps({'error': {'code': 'API_KEY_INVALID', 'message': 'API key not valid'}})))
    assert 'API key rejected' in str(e) and e.fatal
    # Key spanning the 200-char boundary must still be fully scrubbed
    boundary_err = json.dumps({'error': {'message': ('a' * 195) + key + 'tail'}})
    e = fails(opener_http(400, boundary_err))
    assert key[:6] not in str(e) and key not in str(e)
    # Key with newline must raise SupportError without leaking key
    try:
        ask_support('bad\n' + key, req, opener_ok({}))
        raise AssertionError('expected SupportError')
    except SupportError as e:
        assert key not in str(e) and e.fatal
    # Redirect must be refused
    try:
        _NoRedirect().redirect_request(urllib.request.Request(DECISIONS_URL), None, 302, 'Found', {}, 'https://evil.example/')
        raise AssertionError('expected SupportError')
    except SupportError as e:
        assert e.fatal
    e = fails(opener_http(429, 'slow down'))
    assert 'HTTP 429' in str(e) and e.fatal
    assert fails(opener_http(403, f'bad key {key}')).fatal
    assert 'HTTP 500' in str(fails(opener_http(500, 'oops')))

    def down(req, timeout=None):
        raise urllib.error.URLError(f'unreachable {key}')
    e = fails(down)
    assert 'network failure' in str(e) and e.fatal

    def cut(req, timeout=None):
        raise http.client.IncompleteRead(b'partial')
    e = fails(cut)
    assert 'network failure' in str(e) and e.fatal

    for bad_body in ({}, {'answers': {}}, {'answers': {'supports_claim': {'noul': 1.5}}},
                     {'answers': {'supports_claim': {'noul': 'x'}}}, {'answers': {'supports_claim': {'noul': True}}},
                     {'answers': {'supports_claim': {'type': 'choice', 'noul': 0.5}}},
                     {'answers': {'supports_claim': {'type': 'noul', 'noul': 0.5, 'confidence': 1.5}}}):
        fails(opener_ok(bad_body))

    # API key lookup: environment, then registry, then nothing.
    assert get_api_key({'GEMINI_API_KEY': ' k '}, lambda: 'reg') == 'k'
    assert get_api_key({}, lambda: 'reg') == 'reg'
    assert get_api_key({'GEMINI_API_KEY': ''}, lambda: None) is None
    assert get_api_key({}, lambda: '  ') is None

    # The whole loop: only referenced footnotes reach the API; a fatal error stops the rest.
    page = 'filler ' * 50 + 'Quote one here. Quote two here. ' + 'filler ' * 50
    items = [('1', 'Quote one here.', page), ('2', 'Quote two here.', page), ('3', 'Quote one here.', page)]
    calls = []

    def fake(k, payload):
        calls.append(payload['input'])
        return {'A': (0.95, 0.9), 'B': (0.2, 0.9)}[payload['input'].split('\n')[1]]

    docs = ['A[^1]', 'B[^2]', '[^1]: u "q"', '[^2]: u "q"', '[^3]: u "q"']
    assert check_support(items, docs, key, 0.7, fake) == 1  # [^2] weak; [^3] unreferenced
    assert len(calls) == 2 and all(c.split('\n')[1] for c in calls)
    assert 'Quote one here. Quote two here.' in calls[0]
    n = []

    def limited(k, payload):
        n.append(1)
        raise SupportError('HTTP 429: rate limited, wait and rerun', fatal=True)

    assert check_support(items[:2], ['A[^1]', 'B[^2]'], key, 0.7, limited) == 2 and len(n) == 1
    assert check_support([('1', 'q', page)], ['nothing cites it'], key, 0.7, limited) == 0 and len(n) == 1


def selftest_images():
    # Extraction: relative URLs, lazy loading, srcset, links around thumbnails, noise.
    raw = '''<img src="/img/a.png" alt="Chart &amp; A"><!-- <img src="/commented.png"> -->
        <img src="data:image/gif;base64,R0lGOD" data-src="lazy.webp" alt="lazy"><img data-lazy-src="//cdn.example/l.jpg">
        <img src="s-300.jpg" srcset="s-300.jpg 300w, w_9,h_9/s-900.jpg 900w,s-600.jpg 600w">
        <picture><source srcset="p.webp 2x"><img src="p.png"></picture><video><source src="movie.mp4"></video>
        <a href="full.png"><img src="thumb.png" alt="fps"></a><a href="/next">text</a><a href="x.JPG?v=1">x</a>
        <img src="icon.svg"><img src="https://t.example/p?id=1" width="1" height="1"><img src="data:image/png;base64,AA">
        <script>"<img src='/scripted.png'>"</script>'''
    base = 'https://a.example/post/1/'
    found = collect_images(raw, base)
    assert found.images == {
        'https://a.example/img/a.png': 'Chart & A', base + 'lazy.webp': 'lazy', 'https://cdn.example/l.jpg': '',
        base + 'w_9,h_9/s-900.jpg': '', base + 'p.webp': '', base + 'p.png': '',
        base + 'full.png': 'fps', base + 'thumb.png': 'fps', base + 'x.JPG?v=1': ''}, found.images
    assert found.skipped == 3
    assert {base + 's-300.jpg', base + 's-600.jpg'} <= found.urls and 'https://a.example/commented.png' not in found.urls
    assert set(collect_images('<base href="/b/"><img src="c.png">', base).images) == {'https://a.example/b/c.png'}
    assert srcset_urls('a.png, b.png 2x') == ['b.png', 'a.png'] and srcset_urls('') == []
    assert srcset_urls(' ,a.png 1x,\n b.png , c.png 800w 600h,d.png bad') == ['c.png', 'a.png', 'b.png', 'd.png']
    for hostile in (',' * 2000, 'a' + ',' * 2000 + 'b', ', ' * 2000, 'a, ' * 2000, 'a 1' * 2000, ',' * 5_000_000):
        times = []
        for _ in range(3):  # the fastest of three, so that a busy machine does not fail the test
            start = time.perf_counter()
            srcset_urls(hostile)
            times.append(time.perf_counter() - start)
        assert min(times) < 0.02, (hostile[:9], min(times))
    long = srcset_urls(', '.join(f'https://a.example/{i:05}.png {i}w' for i in range(1, 2000)))
    assert 100 < len(long) < 1000 and all(re.fullmatch(r'https://a\.example/\d{5}\.png', u) for u in long)  # none cut in half

    # URLs that would break a footnote come out encoded, and paste into one as they are.
    odd = collect_images('<img src="/my chart [1].png?q=a b[]"><img src="http://[::1]/図　1.png">', base)
    assert list(odd.images) == ['https://a.example/my%20chart%20%5B1%5D.png?q=a%20b%5B%5D', 'http://[::1]/図%E3%80%801.png']
    pasted = next(iter(odd.images))
    assert parse_footnote(f'[^1]: {base} [image: {pasted}] "q"')[2] == pasted
    assert image_key(pasted) == image_key('https://a.example/my chart [1].png?q=a b[]')

    # Same image or not.
    same = lambda a, b: image_key(a) == image_key(b)
    assert same('https://a.example/c.png?ver=2#x', 'http://A.example:80/c.png')
    assert same('https://a.example/%e5%9b%b3.png', 'https://a.example/図.png')
    assert not same('https://a.example/c.png', 'https://b.example/c.png')
    assert not same('https://a.example/image.php?id=1', 'https://a.example/image.php?id=2')

    # Footnote forms.
    page, img = 'https://a.example/post/1/', 'https://a.example/img/a.png'
    for line in (f'[^2]: {page} [image: {img}] "60 fps"', f'[^2]: [name]({page}) [img: {img}] 「60 fps」',
                 f'[^2]: {page} [Image：[chart]({img})] “60 fps”'):
        assert parse_footnote(line) == ('2', page, img, '60 fps'), line
    assert parse_footnote(f'[^2]: {page} [image: {img[:-4]}(1).png] "q"')[2] == img[:-4] + '(1).png'
    assert parse_footnote(f'[^1]: {page} "text"') == ('1', page, None, 'text')

    # Whole runs, with the network replaced.
    png = b'\x89PNG\r\n\x1a\n' + b'0' * 20
    body = f'<p>Average frame rate was measured at 1080p. {"filler " * 60}</p>{raw}<img src="html.png"><img src="gone.png"><img src="no.png">'
    site = {page: (body.encode(), 'text/html'), img: (png, 'image/png'), base + 'html.png': (b'<!doctype html>', 'image/png')}
    hits = []

    def get(url):
        hits.append(url)
        if url.endswith('no.png'):
            raise Refused(403)
        if url.split('?')[0] not in site:
            raise Unfetchable('HTTP 404')
        return (*site[url.split('?')[0]], 'utf-8', url)

    def run(*lines, **kw):
        hits.clear()
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            path = os.path.join(d, 'answer.md')
            with open(path, 'w', encoding='utf-8') as f:
                f.write('\n'.join(lines))
            return check(path, get=get, **kw), out.getvalue()

    text_note = f'[^1]: {page} "Average frame rate was measured at 1080p."'
    image_note = f'[^2]: {page} [image: {img}] "60 fps"'
    code, out = run(f'A[^1] B[^2] ![chart]({img}) [post]({page})', text_note, image_note)
    assert code == 0 and '[^2] IMAGE OK' in out and '1/1 quotes verified' in out and '1/1 cited images' in out, out
    assert hits == [page, img]  # the page is downloaded once for both footnotes
    assert run('B[^2]', image_note.replace('a.png', 'a.png?ver=9'))[0] == 0
    for image, message in (('https://a.example/img/made-up.png', 'IMAGE NOT ON PAGE'),
                           ('https://other.example/img/a.png', 'IMAGE NOT ON PAGE'),
                           (base + 'gone.png', 'IMAGE UNFETCHABLE (HTTP 404)'), (base + 'no.png', 'automated access to the image: quote text'),
                           (base + 'html.png', 'IMAGE UNFETCHABLE (not a')):
        code, out = run('A[^1] B[^2]', text_note, image_note.replace(img, image))
        assert code == 1 and message in out and '[^1] OK' in out, out
    code, out = run('B[^2]', image_note.replace(page, 'https://a.example/missing'))
    assert code == 1 and '[^2] UNFETCHABLE (HTTP 404)' in out
    code, out = run('A[^1] B[^2]', text_note, f'[^2]: {page} [image: /img/a.png] "60 fps"')
    assert code == 1 and '[^2] MALFORMED' in out  # never skipped silently
    assert run('B[^2] https://a.example/other.png', image_note)[0] == 1  # a link no footnote checks still fails

    # --check-support: image footnotes never reach the API.
    asked = []

    def fake(k, payload):
        asked.append(payload['input'])
        return 0.95, 0.9

    code, out = run('A is so.[^1] B is 60 fps.[^2]', text_note, image_note, support=0.7, key='k', ask=fake)
    assert code == 0 and len(asked) == 1 and '60 fps' not in asked[0].split('EXCERPT')[0] and '1/1 claims supported' in out
    assert '[^2] IMAGE FOOTNOTE, not sent to the API' in out and 'Cold Read' in out
    assert run('B[^2]', image_note, support=0.7, key='k', ask=fake)[0] == 0 and len(asked) == 1

    # Download: real images only; the extension follows the bytes, not the URL.
    assert [image_type(d) for d in (b'\xff\xd8\xff\xe0', b'GIF89a', b'RIFF0000WEBP', b'0000ftypavif', b'<html>', b'')] == \
        ['jpg', 'gif', 'webp', 'avif', None, None]
    ftyp = lambda major, *brands: (16 + 4 * len(brands)).to_bytes(4, 'big') + b'ftyp' + major + b'\0' * 4 + b''.join(brands)
    assert image_type(ftyp(b'mif1', b'miaf', b'avif') + b'rest') == image_type(ftyp(b'msf1', b'avis')) == 'avif'
    assert image_type(ftyp(b'mif1', b'heic')) is image_type(ftyp(b'mif1', b'heic') + b'avif') is None  # HEIC; past the box
    with tempfile.TemporaryDirectory() as d:
        out = save_image(img, os.path.join(d, 'new', 'c.png'), get)
        with open(out, 'rb') as f:
            assert f.read() == png and out.endswith('c.png')
        assert re.search(r'a-[0-9a-f]{8}\.png$', save_image(img, d, get))
        for end in ('/', '\\'):  # a folder that does not exist yet
            folder = os.path.join(d, f'dir{ord(end)}')
            out = save_image(img, folder + end, get)
            assert os.path.dirname(out) == os.path.abspath(folder) and re.search(r'a-[0-9a-f]{8}\.png$', out), out
        hits.clear()
        for bad in ('', '  ', os.path.join(d, 'new', 'c.png', 'under-a-file.png'), os.path.join(d, 'nul\0.png')):
            try:
                save_image(img, bad, get)
                raise AssertionError('expected CannotSave')
            except CannotSave:
                pass
        assert len(hits) == 2  # an empty --out is refused before any download
        for url in (base + 'html.png', base + 'gone.png', 'file:///c.png'):
            try:
                save_image(url, os.path.join(d, 'bad.png'), get)
                raise AssertionError('expected Unfetchable')
            except Unfetchable:
                assert not os.path.exists(os.path.join(d, 'bad.png'))


def selftest_download():
    # The real download(), with raw HTTP responses in place of the network.
    replies, asked = {}, []

    class Wire:
        def __init__(self, raw):
            self.raw = raw

        def makefile(self, mode):
            return io.BytesIO(self.raw)

    class Fake(urllib.request.HTTPHandler):
        def http_open(self, req):
            asked.append(req.full_url)
            res = http.client.HTTPResponse(Wire(replies[req.full_url]))
            res.begin()
            res.url, res.msg = req.full_url, res.reason
            return res

    def reply(body=b'', *headers, status='200 OK', length=None):
        lines = [f'HTTP/1.1 {status}', f'Content-Length: {len(body) if length is None else length}', *headers]
        return '\r\n'.join(lines).encode() + b'\r\n\r\n' + body

    url = 'http://a.example/x'

    def load(raw):
        replies[url] = raw
        return download(url, Fake())

    def refused(message, raw=None, target=url):
        try:
            download(target, Fake()) if raw is None else load(raw)
        except Unfetchable as e:
            assert message in str(e), e
            return
        raise AssertionError(f'expected Unfetchable: {message}')

    page, gz = 'Content-Type: text/html; charset=utf-8', 'Content-Encoding: gzip'
    assert load(reply(b'hello', page)) == (b'hello', 'text/html; charset=utf-8', 'utf-8', url)
    assert load(reply(gzip.compress(b'hello'), page, gz))[0] == b'hello'
    assert load(reply(b'', page))[0] == b''

    # Schemes: refused before anything is opened, and again on every redirect.
    asked.clear()
    for target in ('file:///C:/Windows/win.ini', 'FILE:///etc/passwd', 'ftp://a.example/x', 'data:text/html,x', '/x', 'http://[x/'):
        refused('URL', target=target)
    assert not asked
    for target in ('ftp://a.example/x', 'file:///etc/passwd', 'data:text/html,x'):
        refused('redirect refused', reply(b'', f'Location: {target}', status='302 Found'))
    replies['http://a.example/y'] = reply(b'moved', page)
    assert load(reply(b'', 'Location: /y', status='301 Moved'))[::3] == (b'moved', 'http://a.example/y')
    refused('site refuses automated access', reply(status='403 Forbidden'))
    refused('HTTP 404', reply(status='404 Not Found'))

    # Size: each limit holds exactly, before and after gzip; images and PDFs may be larger than text.
    html_max, image = b'0' * MAX_HTML_BYTES, 'Content-Type: image/png'
    assert len(load(reply(html_max, page))[0]) == len(load(reply(gzip.compress(html_max, 1), page, gz))[0]) == MAX_HTML_BYTES
    refused('response too large', reply(html_max + b'0', page))
    assert len(load(reply(html_max + b'0', image))[0]) == MAX_HTML_BYTES + 1
    refused('response too large', reply(b'0' * (MAX_BINARY_BYTES + 1), image))
    bomb = gzip.compress(b'0' * (MAX_BINARY_BYTES * 2), 9)
    assert len(bomb) < 100_000
    for kind in (page, image):
        refused('response too large', reply(bomb, kind, gz))
    good = gzip.compress(b'hello' * 100)
    for bad in (b'not gzip', good[:-12], good[:12] + b'\xff' * 20):
        refused('damaged gzip', reply(bad, page, gz))
    refused('cut short', reply(b'half', image, length=8))


def selftest_footnotes():
    # Every line meant as a footnote is either checked or reported, and every citation has one.
    page, img = 'https://a.example/p', 'https://a.example/c.png'
    text = 'The measured average was 60 fps in this test. ' * 10

    def run(*lines):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(out):
            path = os.path.join(d, 'answer.md')
            with open(path, 'w', encoding='utf-8') as f:
                f.write('\n'.join(lines))
            return check(path, get=lambda url: (text.encode(), 'text/html', 'utf-8', url)), out.getvalue()

    ok = f'[^1]: {page} "average was 60 fps"'
    assert run('A[^1]', ok)[0] == 0
    for line in (f'[^2]: {page} [画像: {img}] "60 fps"', f'[^2]: {page} [image {img}] "60 fps"', f'[^2]: {page} [chart: {img}] "60 fps"',
                 f"[^2]: {page} 'average was 60 fps'", f'[^2]: {page} [image: {img}]', f'[^2]: {page}', '[^2]: "average was 60 fps"',
                 '[^2]:', f'  [^2]: {page} "average was 60 fps"', f'[^2]: ftp://a.example/p "average was 60 fps"'):
        for body in ('A[^1] B[^2]', 'A[^1]'):
            code, out = run(body, ok, line)
            assert code == 1 and '[^2] MALFORMED' in out and '[^1] OK' in out and 'UNDEFINED' not in out, (line, out)
        code, out = run('B[^2]', line)  # also when it is the only footnote
        assert code == 1 and '[^2] MALFORMED' in out, (line, out)
    code, out = run('A[^1] B[^9] C[^9][^x]', ok)
    assert code == 1 and out.count('[^9] UNDEFINED FOOTNOTE') == 1 and '[^x] UNDEFINED FOOTNOTE' in out, out
    code, out = run('B[^9]')
    assert code == 1 and '[^9] UNDEFINED FOOTNOTE' in out
    assert '[^2] UNDEFINED FOOTNOTE' in run('A[^1] B[^2]', ok, f'[^2]：{page} "average was 60 fps"')[1]  # full-width colon
    code, out = run('A[^1]', f'[^1] see {page}/other', ok)
    assert code == 1 and 'UNCHECKED LINK' in out and '[^1] OK' in out  # a line that opens with a marker is still body text
    assert run('A[^1]', '## Unverified', 'B[^9]', ok)[0] == 0  # below Unverified a citation may stay open
    assert run('A[^1] `[^a-z]+`', '```python', "re.sub('[^0-9]', '', s)", '```', ok)[0] == 0  # code, not a citation
    assert run('```python', "'[^0-9]'", '```', 'A[^1] B[^9]', ok)[0] == 1
    for wrapped in (['A[^1] B[^9]', ok, '```'], ['A[^1]', ok, '```', 'B[^9]'], ['```python', "'[^0-9]'", '```', 'A[^1] B[^9]', ok, '```']):
        code, out = run('```markdown', *wrapped)
        assert code == 1 and '[^9] UNDEFINED' in out and '[^0-9]' not in out, out
    assert run('```x``` A[^1]', 'B[^9]', ok)[0] == 1


def build_parser():
    class Parser(argparse.ArgumentParser):
        def error(self, message):
            sys.exit(__doc__)

    p = Parser(add_help=False, allow_abbrev=False)
    p.add_argument('file', nargs='?')
    p.add_argument('--selftest', action='store_true')
    p.add_argument('--text', metavar='URL')
    p.add_argument('--images', metavar='URL')
    p.add_argument('--download-image', metavar='IMAGE_URL')
    p.add_argument('--out', metavar='PATH')
    p.add_argument('--check-support', action='store_true')
    p.add_argument('--support-threshold', type=float, default=SUPPORT_THRESHOLD)
    p.add_argument('-h', '--help', action='store_true')
    return p


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    args = build_parser().parse_args()
    modes = [args.selftest, *(v is not None for v in (args.text, args.images, args.download_image, args.file))]
    if args.help or sum(modes) != 1 or not 0 <= args.support_threshold <= 1:
        sys.exit(__doc__)
    if args.out is not None and args.download_image is None:
        sys.exit(__doc__)
    extras = args.check_support or args.support_threshold != SUPPORT_THRESHOLD
    if args.selftest and not extras:
        sys.exit(selftest())
    if args.text is not None and not extras:
        try:
            text = re.sub(r'\s+', ' ', fetch(args.text)).strip()
        except Exception as e:
            sys.exit(f'UNFETCHABLE ({e})')
        print(text)
        sys.exit(0)
    if args.images is not None and not extras:
        try:
            found = page_images(args.images)
        except Exception as e:
            sys.exit(f'UNFETCHABLE ({e})')
        for url, alt in found.images.items():
            print(f'{url} | {alt or "(no alt)"}')
        print(f'{len(found.images)} images ({found.skipped} skipped: data: URIs, SVG, tracking pixels)', file=sys.stderr)
        sys.exit(0 if found.images else 1)
    if args.download_image is not None and not extras:
        try:
            print(save_image(args.download_image, args.out))
        except CannotSave as e:
            sys.exit(f'CANNOT SAVE ({e})')
        except Exception as e:
            sys.exit(f'UNFETCHABLE ({e})')
        sys.exit(0)
    if args.file is None or (args.support_threshold != SUPPORT_THRESHOLD and not args.check_support):
        sys.exit(__doc__)
    if not args.check_support:
        sys.exit(check(args.file))
    api_key = get_api_key()
    if not api_key:
        print('--check-support needs a Gemini API key: set GEMINI_API_KEY (environment variable; on Windows the '
              'user environment variable also works). Nothing was checked.')
        sys.exit(1)
    sys.exit(check(args.file, args.support_threshold, api_key))
