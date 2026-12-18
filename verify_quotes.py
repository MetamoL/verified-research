"""Check every footnote quote in an answer against the raw text of its source page.

Footnote format, one per line:
    [^1]: https://example.com/page "sentence copied verbatim from the page"
Quotes may use "..." / “...” / 「...」. Join omitted parts with … (parts must appear in order).

Usage:
    python -X utf8 verify_quotes.py answer.md
    python -X utf8 verify_quotes.py --text URL    # print a page's raw text (copy quotes from here)
    python -X utf8 verify_quotes.py --selftest
    python -X utf8 verify_quotes.py --check-support [--support-threshold 0.7] answer.md
Exit code 0 when every quote is found and every body link is footnoted, 1 otherwise.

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
import gzip
import html
import http.client
import io
import json
import os
import re
import ssl
import sys
import unicodedata
import urllib.error
import urllib.request

# A bare URL or [name](URL); models vary in how they write it.
FOOTNOTE = re.compile(r'^\[\^([^\]]+)\]:\s*(?:\[[^\]]*\]\()?(https?://[^\s)]+)\)?\s*[「"“](.+)[」"”]\s*$')
# Heading that opens the unverified section, in the languages users most often answer in.
UNVERIFIED = re.compile(r'unverified|未確認|未验证|未驗證|미확인|non vérifié|no verificado|nicht verifiziert', re.I)
USER_AGENT = 'verified-research/1.0 (+https://github.com/MetamoL/skills)'
MIN_TEXT = 200  # shorter than this, the page body did not come through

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


def rendered_text(url):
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
            return page.inner_text('body')
        finally:
            browser.close()


def fetch(url):
    req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    ctx = ssl.create_default_context()
    ctx.options |= getattr(ssl, 'OP_LEGACY_SERVER_CONNECT', 0x4)  # older government servers need it
    try:
        with urllib.request.urlopen(req, timeout=20, context=ctx) as res:
            ctype = res.headers.get('Content-Type', '')
            data = res.read()
            if res.headers.get('Content-Encoding') == 'gzip':
                data = gzip.decompress(data)
            charset = res.headers.get_content_charset()
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 429, 451):
            # The site refuses automated readers; respect that and find another copy.
            raise Unfetchable(f'HTTP {e.code}, site refuses automated access: cite an official API (e.g. Europe PMC for PubMed), DOI/abstract page, or archive copy instead')
        raise Unfetchable(f'HTTP {e.code}')
    if 'pdf' in ctype or data[:5] == b'%PDF-':
        return pdf_text(data)
    text = page_text(decode_html(data, charset))
    if len(norm(text)) < MIN_TEXT:
        text = rendered_text(url)
    return text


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
        if line.startswith('[^'):
            continue
        for url in re.findall(r'https?://[^\s)\]」>]+', line):
            if url not in footnote_urls:
                print(f'UNCHECKED LINK in body (move it to a footnote with a quote): {url}')
                found.append(url)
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


def check(path, support=None, key=None):
    cache, pages = {}, {}
    with open(path, encoding='utf-8') as f:
        raw = f.read().splitlines()
    lines = [m.groups() for m in map(FOOTNOTE.match, raw) if m]
    if not lines:
        print('No footnotes found (format: [^1]: URL "quote")')
        return 1
    loose = len(unchecked_links(raw, {url for _, url, _ in lines}))
    bad = 0
    verified = []
    for label, url, quote in lines:
        try:
            if url not in cache:
                pages[url] = fetch(url)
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
    print(f'{len(lines) - bad}/{len(lines)} quotes verified')
    weak = 0
    if support is not None:
        print('--check-support: sending claims, quotes and page excerpts to the Gemini API', file=sys.stderr)
        weak = check_support(verified, raw, key, support)
    return 1 if bad or loose or weak else 0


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


def build_parser():
    class Parser(argparse.ArgumentParser):
        def error(self, message):
            sys.exit(__doc__)

    p = Parser(add_help=False, allow_abbrev=False)
    p.add_argument('file', nargs='?')
    p.add_argument('--selftest', action='store_true')
    p.add_argument('--text', metavar='URL')
    p.add_argument('--check-support', action='store_true')
    p.add_argument('--support-threshold', type=float, default=SUPPORT_THRESHOLD)
    p.add_argument('-h', '--help', action='store_true')
    return p


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    args = build_parser().parse_args()
    modes = [args.selftest, args.text is not None, args.file is not None]
    if args.help or sum(modes) != 1 or not 0 <= args.support_threshold <= 1:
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
