"""Bank transfer receipts (אסמכתאות) -> payment details in the XML file.

parse_receipt() reads a bank receipt and returns what it could find. A PDF with
text is read directly (some banks write Hebrew in visual order, so it is read both
ways); a scanned PDF or a picture goes through OCR (tesseract). Anything not found
stays empty, and the user fills it in on screen. A transfer made after 18:30 gets
the next business day as its value date.

apply_receipt() writes the details into one money transfer (PirteiHaavaratKsafim).
When the receipt covers only some of the transfer's salary months, those months
move to a new transfer of their own, with the receipt's details, and the other
months stay in the original transfer as they were.
"""
from __future__ import annotations

import copy
import io
import itertools
import re
import uuid
from datetime import date
from decimal import Decimal, InvalidOperation

BANKS = {
    'לאומי': 10, 'הפועלים': 12, 'פועלים': 12, 'דיסקונט': 11, 'מזרחי': 20, 'טפחות': 20,
    'הבינלאומי': 31, 'בינלאומי': 31, 'מרכנתיל': 17, 'יהב': 4, 'ירושלים': 54, 'איגוד': 13,
    'אוצר החייל': 14, 'מסד': 46, 'פאג"י': 52, 'פאגי': 52, 'הדואר': 9, 'וואן זירו': 18, 'one zero': 18,
}
NIL = '{http://www.w3.org/2001/XMLSchema-instance}nil'
_HEB = re.compile(r'[\u0590-\u05FF]')
_DATE = r'(\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4})'


def _logical(line: str) -> str:
    """Visual-order Hebrew line -> reading order."""
    out = []
    for tok in reversed(line.split()):
        tok = tok[::-1] if _HEB.search(tok) else tok
        out.append({'(': ')', ')': '('}.get(tok, tok))
    return ' '.join(out)


def _date(text: str) -> str:
    d, m, y = re.split(r'[/.\-]', text)
    y = int(y) + (2000 if len(y) == 2 else 0)
    try:
        return date(y, int(m), int(d)).isoformat()
    except ValueError:
        return ''


def _amount(text: str) -> str:
    try:
        return str(Decimal(text.replace(',', '')).quantize(Decimal('0.01')))
    except InvalidOperation:
        return ''


def _bank_code(text: str) -> str:
    for name, code in BANKS.items():
        if name in text:
            return str(code)
    return ''


def receipt_text(pdf_bytes: bytes) -> str:
    import pdfplumber
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        return '\n'.join(page.extract_text() or '' for page in pdf.pages)


def parse_text(raw: str) -> dict:
    lines = [l for l in raw.splitlines() if l.strip()]
    # The orientation with more known words wins.
    known = ('סכום', 'אסמכתא', 'העברה', 'חשבון', 'בנק', 'תאריך')
    rev = [_logical(l) for l in lines]
    if sum(w in ' '.join(rev) for w in known) > sum(w in ' '.join(lines) for w in known):
        lines = rev
    text = '\n'.join(lines)
    found = {'bank': '', 'branch': '', 'account': '', 'date': '', 'amount': '', 'reference': '',
             'payee_bank': '', 'payee_account': '', 'purpose': '', 'text': text}

    m = re.search(r'אסמכתא\s*:?\s*(\d{3,})', text) or re.search(r'(\d{3,})\s*:?\s*אסמכתא', text)
    if m:
        found['reference'] = m.group(1)
    m = re.search(r'ערך\s*:?\s*' + _DATE, text) or re.search(_DATE + r'\s*:?\s*ערך', text) \
        or re.search(r'בתאריך\s*:?\s*' + _DATE, text)
    if m:
        found['date'] = _date(m.group(1))
    m = re.search(r'סכום(?: ה)?העברה\s*:?\s*(?:ש"ח|₪)?\s*([\d,]+\.\d{2})', text) \
        or re.search(r'סכום[^\n\d]{0,20}([\d,]+\.\d{2})', text)
    if m:
        found['amount'] = _amount(m.group(1))
    if not found['date']:
        m = re.search(r'תאריך ביצוע\s*:?\s*' + _DATE, text)
        if m:
            found['date'] = _date(m.group(1))
    if not found['amount']:
        m = re.search(r'לתשלום[^\n\d]{0,12}([\d,]+\.\d{2})', text)
        if m:
            found['amount'] = _amount(m.group(1))
    m = re.search(r'לחיוב\s*:?\s*(\d{2,3})-(\d{3,9})/?(\d{0,3})', text)
    if m:
        found['branch'], found['account'] = m.group(1).zfill(3), m.group(2) + m.group(3)
    m = re.search(r'מהות(?: ה)?העברה\s*:?\s*(.+)', text)
    if m:
        found['purpose'] = m.group(1).strip()

    def section(title):
        i = next((k for k, l in enumerate(lines) if title in l), None)
        return lines[i + 1:i + 5] if i is not None else []

    for l in section('החשבון המעביר'):
        m = re.search(r'(\d{1,3})-(\d{2,9})(?:/(\d{1,3}))?', l)
        if m and not re.fullmatch(r'[-\s]+', l):
            found['branch'] = m.group(1).zfill(3)
            found['account'] = m.group(2) + (m.group(3) or '')
            break
    for l in section('פרטי המוטב'):
        if re.fullmatch(r'[-\s]+', l) or 'שם' in l:
            continue
        nums = re.findall(r'\d{4,}', l)
        if nums:
            found['payee_account'] = nums[-1]
            found['payee_bank'] = _bank_code(l)
            break

    m = re.search(r'(?:מס\.?|מספר)\s*לקוח\s*:?\s*(\d{1,3})-\d+-(\d{2,9})/?(\d{0,3})', text) \
        or re.search(r'(\d{2})-\d{3}-(\d{2,9})/?(\d{0,3})\s*:?\s*לקוח', text)
    if m:
        found['bank'] = found['bank'] or m.group(1)
        found['account'] = found['account'] or m.group(2) + m.group(3)
    if not found['bank']:
        tail = '\n'.join(lines[-4:] + lines[:2])
        found['bank'] = _bank_code(tail)
    return found


def value_date(day: str, time: str = '') -> tuple[str, str]:
    """A transfer made after 18:30 counts from the next business day (Sun-Thu)."""
    if not day or not time:
        return day, ''
    h, m = (int(x) for x in time.split(':'))
    if (h, m) < (18, 30):
        return day, ''
    d = date.fromisoformat(day)
    from datetime import timedelta
    d += timedelta(days=1)
    while d.weekday() in (4, 5):  # Friday, Saturday
        d += timedelta(days=1)
    return d.isoformat(), f'ההעברה בוצעה ב-{time}, אחרי 18:30, ולכן תאריך הערך הוא יום העסקים הבא.'


def _time(text: str) -> str:
    m = re.search(r'(?<![\d:])([01]?\d|2[0-3]):([0-5]\d)(?![\d:])', text)
    return f'{int(m.group(1)):02d}:{m.group(2)}' if m else ''


def _finish(found: dict) -> dict:
    found.setdefault('amount_options', [found['amount']] if found.get('amount') else [])
    found['time'] = found.get('time') or _time(found.get('text', ''))
    found['date'], found['date_note'] = value_date(found.get('date', ''), found['time'])
    return found


# ---------------------------------------------------------------- scanned receipts (OCR)

def _images(content: bytes) -> list:
    from PIL import Image
    if not content.startswith(b'%PDF-'):
        return [Image.open(io.BytesIO(content))]
    images = []
    try:
        from pypdf import PdfReader
        for page in PdfReader(io.BytesIO(content)).pages:
            for img in page.images:
                images.append(Image.open(io.BytesIO(img.data)))
    except Exception:
        pass
    if not images:  # simple scans: the page is one JPEG
        start = content.find(b'\xff\xd8\xff')
        end = content.find(b'\xff\xd9', start)
        if start >= 0 and end > start:
            images.append(Image.open(io.BytesIO(content[start:end + 2])))
    return images


def _ocr_lines(img, lang: str, psm: int = 6) -> list[tuple[int, str]]:
    import csv
    import subprocess
    buf = io.BytesIO()
    img.save(buf, 'PNG')
    out = subprocess.run(['tesseract', 'stdin', 'stdout', '-l', lang, '--psm', str(psm), 'tsv'],
                         input=buf.getvalue(), capture_output=True, timeout=60).stdout.decode('utf-8', 'ignore')
    lines = {}
    for r in csv.DictReader(io.StringIO(out), delimiter='\t', quoting=csv.QUOTE_NONE):
        if r.get('level') == '5' and (r.get('text') or '').strip():
            k = (r['block_num'], r['par_num'], r['line_num'])
            line = lines.setdefault(k, {'y': int(r['top']) + int(r['height']) // 2, 'w': []})
            line['w'].append((int(r['left']), r['text']))
    return [(v['y'], ' '.join(w for _, w in sorted(v['w']))) for v in lines.values()]


# label words (right column) -> field
_ROWS = [('reference', ('אסמכתא',)), ('debit', ('לחיוב',)), ('date', ('ביצוע',)), ('date', ('ערך',)),
         ('amount', ('סכום',)), ('payee_account', ('חשבון',))]
_PATTERNS = {
    'reference': r'(\d{3,9})',
    'debit': r'(\d{2,3})-(\d{3,9})/?(\d{0,3})',
    'date': r'(\d{1,2})[./](\d{1,2})[./](20\d\d)',
    'amount': r'(\d{1,3}(?:,\d{3})*\.\d{2})',
    'payee_account': r'(\d{2,3})-?(\d{4,9})',
}


def ocr_receipt(img) -> dict:
    """Table receipts: Hebrew labels on the right, values on the left. Each value row is read
    a few times in different ways and the most frequent reading wins."""
    import collections
    img = img.convert('L')
    if img.width < 1400:
        img = img.resize((img.width * 2, img.height * 2))
    w, h = img.size
    split, left = int(w * 0.80), int(w * 0.27)
    labels = _ocr_lines(img.crop((split, 0, w, h // 2)), 'heb')
    header = ' '.join(t for _, t in _ocr_lines(img.crop((0, 0, w, h // 8)), 'heb+eng'))
    if not _bank_code(header):
        header += ' ' + ' '.join(t for _, t in _ocr_lines(img.crop((w // 2, 0, w, h // 6)), 'heb', 11))
    rows = {}
    for y, text in labels:
        words = text.split()
        for field, need in _ROWS:
            if field in rows:
                continue
            if field == 'payee_account' and (words != ['חשבון'] and 'לחיוב' not in words and len(words) > 1 or 'לחיוב' in words):
                continue
            if all(n in words for n in need):
                rows[field] = y
    votes = collections.defaultdict(collections.Counter)
    for field, y in rows.items():
        for pad, scale, thr in ((28, 2, None), (34, 2, 160), (24, 3, None), (30, 1, None), (40, 2, 190)):
            crop = img.crop((left, max(0, y - pad), split, y + pad))
            crop = crop.resize((crop.width * scale, crop.height * scale))
            if thr:
                crop = crop.point(lambda p, t=thr: 255 if p > t else 0)
            for _, text in _ocr_lines(crop, 'eng', 7):
                text = text.replace('O', '0').replace('o', '0').replace(' ', '')
                m = re.search(_PATTERNS[field], text)
                if m:
                    votes[field][m.groups()] += 1
    best = lambda f: votes[f].most_common(1)[0][0] if votes[f] else None
    found = {'bank': _bank_code(header), 'branch': '', 'account': '', 'date': '', 'amount': '', 'reference': '',
             'payee_bank': '', 'payee_account': '', 'purpose': '', 'text': header, 'ocr': True}
    if best('reference'):
        found['reference'] = best('reference')[0]
    if best('debit'):
        b, a, c = best('debit')
        found['branch'], found['account'] = b.zfill(3), a + c
    if best('date'):
        d, m, y = best('date')
        try:
            found['date'] = date(int(y), int(m), int(d)).isoformat()
        except ValueError:
            pass
    if best('payee_account'):
        found['payee_account'] = best('payee_account')[1]
    found['amount_options'] = [_amount(g[0]) for g, _ in votes['amount'].most_common()]
    found['amount'] = found['amount_options'][0] if found['amount_options'] else ''
    found['time'] = _time(header)
    return found


def parse_receipt(content: bytes) -> dict:
    """PDF with text -> read the text. Scanned PDF or picture -> OCR. Nothing found -> fill in by hand."""
    try:
        if content.startswith(b'%PDF-'):
            try:
                text = receipt_text(content)
            except Exception:
                text = ''
            if len(re.findall(r'\d', text)) > 10:
                return _finish(parse_text(text))
        import shutil
        if not shutil.which('tesseract'):
            return {'error': 'האסמכתא סרוקה (תמונה) ואין במערכת קורא תמונות. יש למלא את הפרטים ידנית.'}
        images = _images(content)
        if not images:
            return {'error': 'לא נמצא טקסט או תמונה בקובץ.'}
        found = ocr_receipt(images[0])
        if not (found['amount'] or found['reference']):
            raw = '\n'.join(t for _, t in _ocr_lines(images[0].convert('L'), 'heb+eng'))
            found = {**parse_text(raw), 'ocr': True}
        return _finish(found)
    except Exception as exc:
        return {'error': str(exc)}


def pick_amount(tree, receipt: dict) -> str:
    """Of the amounts read from the receipt, the one that matches the file."""
    options = [a for a in receipt.get('amount_options') or [] if a] or ([receipt['amount']] if receipt.get('amount') else [])
    for a in options:
        for t in transfers(tree):
            if suggest_months(month_amounts(t), a):
                return a
    return options[0] if options else ''


# ---------------------------------------------------------------- XML side

def _all(node, name):
    return node.xpath(f".//*[local-name()='{name}']")


def _child(node, name):
    found = node.xpath(f"./*[local-name()='{name}']")
    return found[0] if found else None


def transfers(tree) -> list:
    return tree.xpath("//*[local-name()='PirteiHaavaratKsafim']")


def month_amounts(transfer) -> dict:
    """salary month (YYYY-MM-01) -> total contributions in this transfer."""
    out = {}
    for block in _all(transfer, 'ChodeshMaskoretVestatusOved'):
        month = (_child(block, 'CHODESH-MASKORET').text or '').strip()
        total = sum((Decimal((n.text or '0').strip() or '0') for n in _all(block, 'SCHUM-HAFRASHA')), Decimal('0'))
        out[month] = out.get(month, Decimal('0')) + total
    return dict(sorted(out.items()))


def describe(transfer) -> dict:
    g = lambda n: ((_child(transfer, n).text or '') if _child(transfer, n) is not None else '').strip()
    return {'fund': g('KOD-MEZAHE-KUPA-H-P'), 'payee': '-'.join(x.lstrip('0') or '0' for x in
            (g('MISPAR-BANK-KOLET'), g('MISPAR-SNIF-KOLET'), g('MISPAR-CHESHBON-KOLET'))),
            'payee_account': g('MISPAR-CHESHBON-KOLET').lstrip('0'), 'months': month_amounts(transfer)}


def suggest_months(amounts: dict, amount: str) -> list[str]:
    """Months whose total equals the receipt amount: consecutive months first, then any subset."""
    if not amount:
        return []
    target = Decimal(amount)
    months = list(amounts)
    hit = lambda ms: abs(sum(amounts[m] for m in ms) - target) <= Decimal('0.01')
    for size in range(len(months), 0, -1):
        for i in range(len(months) - size + 1):
            if hit(months[i:i + size]):
                return months[i:i + size]
    if len(months) <= 14:
        for size in range(len(months), 0, -1):
            for ms in itertools.combinations(months, size):
                if hit(ms):
                    return list(ms)
    return []


def suggest_transfer(tree, receipt: dict) -> int:
    """Index of the transfer this receipt belongs to (payee account, then amount)."""
    infos = [describe(t) for t in transfers(tree)]
    acc = (receipt.get('payee_account') or '').lstrip('0')
    for i, info in enumerate(infos):
        if acc and info['payee_account'] == acc and suggest_months(info['months'], receipt.get('amount')):
            return i
    for i, info in enumerate(infos):
        if acc and info['payee_account'] == acc:
            return i
    for i, info in enumerate(infos):
        if suggest_months(info['months'], receipt.get('amount')):
            return i
    return 0


def _set(transfer, name, value):
    node = _child(transfer, name)
    if node is None:
        return None
    before = (node.text or '').strip()
    node.text = value
    node.attrib.pop(NIL, None)
    return before


def _drop_months(transfer, keep: set):
    for block in _all(transfer, 'ChodeshMaskoretVestatusOved'):
        if (_child(block, 'CHODESH-MASKORET').text or '').strip() not in keep:
            block.getparent().remove(block)
    for oved in _all(transfer, 'PirteiOved'):
        if not _all(oved, 'ChodeshMaskoretVestatusOved'):
            oved.getparent().remove(oved)
    for kupa in _all(transfer, 'PirteiKupa'):
        if not _all(kupa, 'PirteiOved'):
            kupa.getparent().remove(kupa)


def _retotal(transfer):
    total = sum(month_amounts(transfer).values(), Decimal('0')).quantize(Decimal('0.01'))
    for name in ('SACH-HAFKADA-KUPA-H-P', 'SCHUM-HAFKADA-KOLEL'):
        node = _child(transfer, name)
        if node is not None and Decimal((node.text or '0').strip() or '0') != 0:
            node.text = str(total)


def apply_receipt(tree, index: int, months: list[str], details: dict) -> list[dict]:
    """Fill the receipt into transfer `index` for `months`. Returns rows for the changes table."""
    transfer = transfers(tree)[index]
    all_months = set(month_amounts(transfer))
    months = set(months) & all_months
    if not months:
        return []
    target = transfer
    if months != all_months:
        target = copy.deepcopy(transfer)
        _drop_months(target, months)
        _drop_months(transfer, all_months - months)
        _set(target, 'MISPAR-ZIHUI', str(uuid.uuid4()).upper())
        transfer.addnext(target)
        _retotal(transfer)
        _retotal(target)
    values = {
        'MISPAR-ASMACHTA-LEAHAVARAT-KSAFIM': details.get('reference', ''),
        'TAARICH-ERECH-HAFKADA-LEKUPA': details.get('date', ''),
        'MISPAR-BANK-MAASIK': str(int(details['bank'])) if str(details.get('bank', '')).isdigit() else '',
        'MISPAR-SNIF-MAASIK': re.sub(r'\D', '', details.get('branch', '')).zfill(3) if details.get('branch') else '',
        'MISPAR-CHESHBON-MAASIK': re.sub(r'\D', '', details.get('account', '')).zfill(20) if details.get('account') else '',
    }
    # The receipt amount is what was transferred for these months (fallback: their total in the file).
    paid = _amount(str(details.get('amount') or '')) or str(
        sum((month_amounts(target)[m] for m in months), Decimal('0')).quantize(Decimal('0.01')))
    values['SCHUM-HAFKADA-KOLEL'] = paid
    values['SACH-HAFKADA-KUPA-H-P'] = paid
    label = ', '.join(f'{m[5:7]}/{m[:4]}' for m in sorted(months))
    rows = []
    for name, value in values.items():
        if not value:
            continue
        before = _set(target, name, value)
        if before is not None and before != value:
            rows.append({'שדה': name, 'לפני': before or 'ריק', 'אחרי': value, 'חודשים': label})
    if months != all_months:
        rows.insert(0, {'שדה': 'פיצול העברה', 'לפני': ', '.join(f'{m[5:7]}/{m[:4]}' for m in sorted(all_months)),
                        'אחרי': f'העברה חדשה לחודשים {label}', 'חודשים': label})
    return rows
