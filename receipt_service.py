"""Bank transfer receipts (אסמכתאות) -> payment details in the XML file.

parse_receipt() reads a bank PDF and returns what it could find. Some banks
write Hebrew in visual order (reversed), so the text is read both as is and
reversed. Anything not found stays empty, and the user fills it in on screen.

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


def parse_receipt(pdf_bytes: bytes) -> dict:
    try:
        return parse_text(receipt_text(pdf_bytes))
    except Exception as exc:  # unreadable or scanned PDF: fill in by hand
        return {'error': str(exc)}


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
