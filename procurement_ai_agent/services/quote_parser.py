# -*- coding: utf-8 -*-
"""Safe, deterministic vendor quotation document parser (CSV, XLSX, PDF).

Design guarantees:
- Validates extension, MIME type, and file size before reading bytes.
- Never uses eval(), exec(), pickle, or unsafe XML expansion.
- Caps row/column/page counts to prevent decompression bombs or memory exhaustion.
- Sanitizes spreadsheet formula-injection prefixes (=, +, -, @) on string values.
- Marks every extracted field with explicit confidence & missing/uncertain flags;
  extracted values are NEVER treated as verified until a human confirms them.
"""
import csv
import hashlib
import io
import logging
import re

_logger = logging.getLogger(__name__)

ALLOWED_EXTENSIONS = {'.csv', '.xlsx', '.pdf'}
ALLOWED_MIME_PREFIXES = (
    'text/csv',
    'text/plain',
    'application/csv',
    'application/vnd.ms-excel',
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    'application/pdf',
    'application/octet-stream',
)

MAX_ROWS = 500
MAX_COLS = 40
MAX_PDF_PAGES = 25
MAX_TEXT_LEN = 100000

FORMULA_PREFIXES = ('=', '+', '-', '@', '\t', '\r')

COLUMN_ALIASES = {
    'vendor_product_ref': (
        'sku', 'ref', 'reference', 'part', 'part_no', 'part_number',
        'vendor_ref', 'vendor_code', 'item_code', 'code', 'product_code',
    ),
    'description': (
        'description', 'product', 'item', 'name', 'product_name', 'details', 'title',
    ),
    'qty': (
        'qty', 'quantity', 'order_qty', 'units', 'count', 'amount_qty',
    ),
    'uom': (
        'uom', 'unit', 'unit_of_measure', 'measure', 'pack',
    ),
    'price_unit': (
        'unit_price', 'price_unit', 'price', 'rate', 'unit_cost', 'cost',
    ),
    'discount': (
        'discount', 'disc', 'discount_pct', 'discount_%', 'disc_%',
    ),
    'tax': (
        'tax', 'taxes', 'vat', 'gst', 'tax_pct', 'tax_%', 'tax_rate',
    ),
    'delivery_days': (
        'lead_time', 'delivery_days', 'lead_days', 'days', 'eta_days', 'delivery_time',
    ),
    'line_total': (
        'total', 'line_total', 'subtotal', 'amount', 'extended_price',
    ),
}

HEADER_PATTERNS = {
    'vendor_name': re.compile(r'(?:vendor|supplier|from|company)\s*[:\-]\s*([^\n]{2,120})', re.IGNORECASE),
    'quote_reference': re.compile(r'(?:quote|quotation|rfq|proposal|ref)\s*(?:no|number|#)?\s*[:\-]\s*([A-Z0-9][A-Z0-9\-/_.]{1,40})', re.IGNORECASE),
    'quote_date': re.compile(r'(?:quote\s*date|date)\s*[:\-]\s*(\d{4}-\d{2}-\d{2}|\d{2}[/\-]\d{2}[/\-]\d{4})', re.IGNORECASE),
    'validity_date': re.compile(r'(?:valid\s*until|validity|expires?|expiry\s*date)\s*[:\-]\s*(\d{4}-\d{2}-\d{2}|\d{2}[/\-]\d{2}[/\-]\d{4})', re.IGNORECASE),
    'currency': re.compile(r'(?:currency|curr)\s*[:\-]\s*([A-Z]{3})\b|\b(USD|EUR|GBP|INR|CAD|AUD|JPY|CHF|SGD|AED)\b', re.IGNORECASE),
    'delivery_charge': re.compile(r'(?:shipping|freight|delivery(?:\s*charge|\s*cost|\s*fee)?)\s*[:\-]\s*(?:[A-Z$€£₹]{0,3}\s*)?(\d+(?:[.,]\d{1,2})?)', re.IGNORECASE),
    'payment_terms': re.compile(r'(?:payment\s*terms?)\s*[:\-]\s*([^\n]{2,80})', re.IGNORECASE),
    'incoterms': re.compile(r'(?:incoterms?|delivery\s*terms?)\s*[:\-]\s*([A-Z]{3}(?:\s+[^\n,]{1,40})?)', re.IGNORECASE),
    'lead_time_days': re.compile(r'(?:lead\s*time|delivery)\s*[:\-]\s*(\d{1,3})\s*(?:days?|d)\b', re.IGNORECASE),
}

PDF_LINE_PATTERN = re.compile(
    r'^(?P<desc>.{3,80}?)\s{2,}(?P<qty>\d+(?:[.,]\d+)?)\s+(?:(?P<uom>[A-Za-z]{1,10})\s+)?'
    r'(?:[A-Z$€£₹]{0,3}\s*)?(?P<price>\d+(?:[.,]\d{1,4})?)'
    r'(?:\s+(?:[A-Z$€£₹]{0,3}\s*)?(?P<total>\d+(?:[.,]\d{1,2})?))?\s*$'
)


class QuoteParseError(ValueError):
    """Raised on validation or parsing errors with user-safe messages."""


def compute_sha256(raw_bytes):
    return hashlib.sha256(raw_bytes or b'').hexdigest()


def sanitize_cell_text(val):
    if val is None:
        return ''
    text = str(val).strip()
    if text and text[0] in FORMULA_PREFIXES:
        text = text.lstrip('=+@\t\r')
        if text.startswith('-') and not re.match(r'^-\d', text):
            text = text.lstrip('-')
    return text.strip()


def _parse_float(val, default=None):
    if val is None or val == '':
        return default
    if isinstance(val, (int, float)):
        return float(val)
    cleaned = str(val).strip()
    cleaned = re.sub(r'[^\d,.\-]', '', cleaned)
    if not cleaned or cleaned == '-':
        return default
    if ',' in cleaned and '.' in cleaned:
        if cleaned.rfind(',') > cleaned.rfind('.'):
            cleaned = cleaned.replace('.', '').replace(',', '.')
        else:
            cleaned = cleaned.replace(',', '')
    elif ',' in cleaned:
        parts = cleaned.split(',')
        if len(parts) == 2 and len(parts[1]) <= 4:
            cleaned = cleaned.replace(',', '.')
        else:
            cleaned = cleaned.replace(',', '')
    try:
        return float(cleaned)
    except ValueError:
        return default


def _normalize_date(raw):
    if not raw:
        return False
    raw = str(raw).strip()
    m = re.match(r'^(\d{4})-(\d{2})-(\d{2})$', raw)
    if m:
        return raw
    m = re.match(r'^(\d{2})[/\-](\d{2})[/\-](\d{4})$', raw)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f'{y:04d}-{mo:02d}-{d:02d}'
    return False


def validate_upload(filename, raw_bytes, mimetype=None, max_mb=10):
    """Validate uploaded quotation file extension, size, MIME type, and magic bytes."""
    if not filename or not raw_bytes:
        raise QuoteParseError('Please upload a non-empty CSV, XLSX, or PDF file.')

    lower = filename.lower().strip()
    ext = ''
    for allowed in ALLOWED_EXTENSIONS:
        if lower.endswith(allowed):
            ext = allowed
            break
    if not ext:
        raise QuoteParseError('Unsupported file type. Allowed formats: CSV, XLSX, PDF.')

    max_bytes = max(int(max_mb or 10), 1) * 1024 * 1024
    if len(raw_bytes) > max_bytes:
        raise QuoteParseError(f'File exceeds maximum allowed size of {max_mb} MB.')

    if mimetype:
        mime_clean = mimetype.split(';')[0].strip().lower()
        if mime_clean and mime_clean not in ALLOWED_MIME_PREFIXES:
            raise QuoteParseError(f'Unsupported MIME type: {mime_clean}. Allowed: CSV, XLSX, PDF.')

    if ext == '.pdf' and not raw_bytes.startswith(b'%PDF'):
        raise QuoteParseError('File content does not appear to be a valid PDF document.')
    if ext == '.xlsx' and not raw_bytes.startswith(b'PK\x03\x04'):
        raise QuoteParseError('File content does not appear to be a valid XLSX workbook.')

    return ext


def _normalize_header_name(col_name):
    if not col_name:
        return ''
    norm = re.sub(r'[^a-z0-9%]+', '_', str(col_name).strip().lower()).strip('_')
    for canonical, aliases in COLUMN_ALIASES.items():
        if norm in aliases:
            return canonical
    for canonical, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            if alias in norm:
                return canonical
    return ''


def _extract_lines_from_rows(rows):
    if not rows:
        return [], ['No rows found in uploaded file.']

    warnings = []
    header_idx = None
    col_map = {}

    for idx, row in enumerate(rows[:15]):
        candidate_map = {}
        for col_i, cell in enumerate(row[:MAX_COLS]):
            canon = _normalize_header_name(cell)
            if canon and canon not in candidate_map.values():
                candidate_map[col_i] = canon
        if len(candidate_map) >= 2 and any(k in candidate_map.values() for k in ('description', 'vendor_product_ref', 'price_unit')):
            header_idx = idx
            col_map = candidate_map
            break

    if header_idx is None:
        return [], ['Could not identify quotation table header columns. Please review or enter lines manually.']

    meta_text_lines = []
    for pre_row in rows[:header_idx]:
        parts = [sanitize_cell_text(c).rstrip(':').strip() for c in pre_row[:4]]
        parts = [p for p in parts if p]
        if parts:
            meta_text_lines.append(': '.join(parts))

    lines = []
    for row in rows[header_idx + 1:header_idx + 1 + MAX_ROWS]:
        if not row or not any(str(c or '').strip() for c in row):
            continue
        raw_vals = {}
        for col_i, canon in col_map.items():
            raw_vals[canon] = row[col_i] if col_i < len(row) else ''

        desc = sanitize_cell_text(raw_vals.get('description'))
        vendor_ref = sanitize_cell_text(raw_vals.get('vendor_product_ref'))
        qty = _parse_float(raw_vals.get('qty'), default=None)
        price_unit = _parse_float(raw_vals.get('price_unit'), default=None)
        discount = _parse_float(raw_vals.get('discount'), default=0.0)
        tax_raw = sanitize_cell_text(raw_vals.get('tax'))
        uom_raw = sanitize_cell_text(raw_vals.get('uom'))
        delivery_days = _parse_float(raw_vals.get('delivery_days'), default=None)
        line_total = _parse_float(raw_vals.get('line_total'), default=None)

        if not desc and not vendor_ref:
            continue
        if qty is None and price_unit is None:
            if re.search(r'\b(total|subtotal|tax|vat|gst|shipping|freight|notes?)\b', (desc or '').lower()):
                meta_text_lines.append(f'{desc}: {line_total or ""}')
                continue

        uncertain_fields = []
        if qty is None:
            uncertain_fields.append('product_qty')
        if price_unit is None:
            uncertain_fields.append('price_unit')
        if not tax_raw:
            uncertain_fields.append('tax')
        if delivery_days is None:
            uncertain_fields.append('delivery_days')

        confidence = 0.9 if not uncertain_fields else max(0.3, 0.9 - 0.15 * len(uncertain_fields))
        lines.append({
            'vendor_product_ref': vendor_ref,
            'original_description': desc or vendor_ref,
            'original_qty': qty if qty is not None else 0.0,
            'original_uom': uom_raw,
            'original_price_unit': price_unit if price_unit is not None else 0.0,
            'original_discount': max(discount or 0.0, 0.0),
            'original_tax_text': tax_raw,
            'original_delivery_days': int(delivery_days) if delivery_days is not None else 0,
            'original_line_total': line_total if line_total is not None else 0.0,
            'uncertain_fields': uncertain_fields,
            'confidence': round(confidence, 2),
        })

    if not lines:
        warnings.append('Header row detected, but no valid quotation line items could be extracted.')
    return lines, warnings + ([f'META:{line}' for line in meta_text_lines] if meta_text_lines else [])


def _extract_metadata_from_text(text):
    meta = {
        'vendor_name': '',
        'quote_reference': '',
        'quote_date': False,
        'validity_date': False,
        'currency': '',
        'delivery_charge': 0.0,
        'payment_terms': '',
        'incoterms': '',
        'lead_time_days': 0,
    }
    if not text:
        return meta
    sample = text[:MAX_TEXT_LEN]
    for key, pattern in HEADER_PATTERNS.items():
        m = pattern.search(sample)
        if not m:
            continue
        if key == 'currency':
            meta[key] = (m.group(1) or m.group(2) or '').upper()
        elif key in ('quote_date', 'validity_date'):
            meta[key] = _normalize_date(m.group(1))
        elif key == 'delivery_charge':
            meta[key] = max(_parse_float(m.group(1), default=0.0) or 0.0, 0.0)
        elif key == 'lead_time_days':
            meta[key] = max(int(_parse_float(m.group(1), default=0) or 0), 0)
        else:
            meta[key] = sanitize_cell_text(m.group(1))
    return meta


def parse_csv_bytes(raw_bytes):
    try:
        import chardet
        detected = chardet.detect(raw_bytes[:65536])
        enc = detected.get('encoding') or 'utf-8'
        text = raw_bytes.decode(enc, errors='replace')
    except Exception:
        text = raw_bytes.decode('utf-8-sig', errors='replace')

    if '\x00' in text[:1024]:
        raise QuoteParseError('CSV file appears to contain binary data.')

    reader = csv.reader(io.StringIO(text))
    rows = []
    for i, row in enumerate(reader):
        if i >= MAX_ROWS + 20:
            break
        rows.append([sanitize_cell_text(c) for c in row[:MAX_COLS]])

    lines, raw_warnings = _extract_lines_from_rows(rows)
    meta_lines = [w[5:] for w in raw_warnings if w.startswith('META:')]
    warnings = [w for w in raw_warnings if not w.startswith('META:')]
    meta = _extract_metadata_from_text('\n'.join(meta_lines))
    return {
        'metadata': meta,
        'lines': lines,
        'warnings': warnings,
        'raw_excerpt': text[:4000],
        'parser': 'csv_stdlib',
    }


def parse_xlsx_bytes(raw_bytes):
    try:
        import openpyxl
    except ImportError as exc:
        raise QuoteParseError(
            'XLSX parsing requires openpyxl on the server. Upload CSV or enter quotation manually.'
        ) from exc

    try:
        wb = openpyxl.load_workbook(
            io.BytesIO(raw_bytes), read_only=True, data_only=True, keep_links=False,
        )
    except Exception as exc:
        raise QuoteParseError('Could not open XLSX workbook safely: invalid or corrupted file.') from exc

    try:
        ws = wb.active
        rows = []
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if i >= MAX_ROWS + 20:
                break
            rows.append([sanitize_cell_text(c) if isinstance(c, str) else c for c in row[:MAX_COLS]])
    finally:
        wb.close()

    lines, raw_warnings = _extract_lines_from_rows(rows)
    meta_lines = [w[5:] for w in raw_warnings if w.startswith('META:')]
    warnings = [w for w in raw_warnings if not w.startswith('META:')]
    meta = _extract_metadata_from_text('\n'.join(meta_lines))
    excerpt = '\n'.join(', '.join(str(c or '') for c in r[:10]) for r in rows[:30])
    return {
        'metadata': meta,
        'lines': lines,
        'warnings': warnings,
        'raw_excerpt': excerpt[:4000],
        'parser': 'openpyxl_readonly',
    }


def parse_pdf_bytes(raw_bytes):
    reader_cls = None
    parser_name = ''
    try:
        from pypdf import PdfReader
        reader_cls = PdfReader
        parser_name = 'pypdf'
    except ImportError:
        try:
            from PyPDF2 import PdfReader
            reader_cls = PdfReader
            parser_name = 'PyPDF2'
        except ImportError as exc:
            raise QuoteParseError(
                'PDF parsing requires pypdf or PyPDF2 on the server. Upload CSV/XLSX or enter manually.'
            ) from exc

    try:
        reader = reader_cls(io.BytesIO(raw_bytes))
        if getattr(reader, 'is_encrypted', False):
            raise QuoteParseError('Encrypted PDF files are not supported. Please provide an unlocked file or enter manually.')
        pages = reader.pages[:MAX_PDF_PAGES]
        chunks = [page.extract_text() or '' for page in pages]
        text = '\n'.join(chunks)[:MAX_TEXT_LEN]
    except QuoteParseError:
        raise
    except Exception as exc:
        raise QuoteParseError('Could not extract text from PDF file. The file may be corrupted or unsupported.') from exc

    warnings = []
    if len(getattr(reader, 'pages', [])) > MAX_PDF_PAGES:
        warnings.append(f'PDF exceeded {MAX_PDF_PAGES} pages; only first {MAX_PDF_PAGES} pages were scanned.')
    if not text.strip():
        warnings.append('No selectable text found in PDF (possibly scanned image). Manual review/entry required.')

    meta = _extract_metadata_from_text(text)
    lines = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or re.search(r'^(sub)?total|^tax|^vat|^gst|^shipping|^freight|^page\s+\d', line, re.IGNORECASE):
            continue
        m = PDF_LINE_PATTERN.match(line)
        if m:
            desc = sanitize_cell_text(m.group('desc'))
            qty = _parse_float(m.group('qty'), default=0.0) or 0.0
            price = _parse_float(m.group('price'), default=0.0) or 0.0
            total = _parse_float(m.group('total'), default=round(qty * price, 2)) or 0.0
            uom = sanitize_cell_text(m.group('uom') or '')
            lines.append({
                'vendor_product_ref': '',
                'original_description': desc,
                'original_qty': qty,
                'original_uom': uom,
                'original_price_unit': price,
                'original_discount': 0.0,
                'original_tax_text': '',
                'original_delivery_days': meta.get('lead_time_days') or 0,
                'original_line_total': total,
                'uncertain_fields': ['product_id', 'tax', 'vendor_product_ref'],
                'confidence': 0.55,
            })

    if not lines and text.strip():
        warnings.append('Could not automatically split PDF text into quotation lines. Review excerpt and enter lines manually.')

    return {
        'metadata': meta,
        'lines': lines,
        'warnings': warnings,
        'raw_excerpt': text[:4000],
        'parser': parser_name,
    }


def parse_quote_file(filename, raw_bytes, mimetype=None, max_mb=10):
    """Validate and safely parse a vendor quotation file into untrusted draft dicts."""
    ext = validate_upload(filename, raw_bytes, mimetype=mimetype, max_mb=max_mb)
    file_hash = compute_sha256(raw_bytes)
    if ext == '.csv':
        result = parse_csv_bytes(raw_bytes)
    elif ext == '.xlsx':
        result = parse_xlsx_bytes(raw_bytes)
    elif ext == '.pdf':
        result = parse_pdf_bytes(raw_bytes)
    else:
        raise QuoteParseError('Unsupported file format.')
    result['file_hash'] = file_hash
    result['extension'] = ext
    return result
