"""Decode the two national law precedent envelopes without exposing API responses."""
import json
import re
from xml.etree import ElementTree as ET

from .errors import PublicJobError


def _check_message(message):
    # Only inspect API messages or non-data pages. Judgment prose may contain these words.
    text = re.sub(r'\s+', '', message[:8192]).lower()
    if any(term in text for term in ('사용자정보검증에실패', '서버장비의ip주소', '등록된아이피',
                                     '등록된사용자에게만', '인증키가유효하지', '인증에실패')):
        raise PublicJobError(code='law_auth')
    if any(term in text for term in ('webfirewall', 'requestedurlwasrejected', 'accessdenied',
                                     '접근이차단', '비정상적인접근', '접근이제한')):
        raise PublicJobError(code='law_blocked')
    if '필수입력요소검증에실패' in text or '필수입력값이존재하지않' in text:
        raise PublicJobError(code='law_required')
    if any(term in text for term in ('일치하는판례가없', '일치하는헌재결정례가없', '검색결과가없')):
        raise PublicJobError(code='law_missing')


def _check_envelope(data):
    if not isinstance(data, dict):
        raise PublicJobError(code='law_shape')
    messages = [data[k] for k in ('result', 'msg', 'message', 'Law', 'error', 'errorMsg')
                if isinstance(data.get(k), str) and data[k].strip()]
    if messages:
        _check_message(' '.join(messages))
        if not any(k in data for k in ('PrecSearch', 'PrecService', 'prec', 'DetcSearch', 'DetcService',
                                                'detc', 'Detc', 'totalCnt', '판례내용', '전문')):
            raise PublicJobError(code='law_rejected')


def _xml_fields(node):
    result = {}
    for child in node:
        if child.tag in result:
            raise PublicJobError(code='law_shape')
        # DRF returns either CDATA containing escaped line markup or actual break tags.
        if len(child):
            if child.tag not in {'판례내용', '전문'} or any(c.tag.lower() != 'br' or len(c) or c.text for c in child):
                raise PublicJobError(code='law_shape')
            result[child.tag] = (child.text or '') + ''.join('\n' + (c.tail or '') for c in child)
        else:
            result[child.tag] = child.text or ''
    return result


def _xml(text, root):
    # Decode bytes strictly before this check. Never accept DTDs, entities or nested trees.
    if '\x00' in text or '<!DOCTYPE' in text or '<!ENTITY' in text:
        raise PublicJobError(code='law_unsafe_xml')
    if text.count('<') > 50000:
        raise PublicJobError(code='resource_limit')
    try:
        node = ET.fromstring(text)
    except (ValueError, ET.ParseError):
        raise PublicJobError(code='law_malformed') from None
    if node.tag != root:
        _check_message(' '.join(node.itertext()))
        _check_envelope({child.tag: child.text for child in node})
        raise PublicJobError(code='law_shape')
    if root.endswith('Service'):
        return _xml_fields(node)
    tag = 'prec' if root == 'PrecSearch' else 'detc'
    values = {c.tag: c.text or '' for c in node if c.tag.lower() != tag}
    rows = [_xml_fields(c) for c in node if c.tag.lower() == tag]
    if rows:
        values[tag] = rows
    return values


def decode_response(data, root):
    if isinstance(data, bytes):
        try:
            data = data.decode('utf-8-sig')
        except UnicodeDecodeError:
            try:
                data = data.decode('cp949')
            except UnicodeDecodeError:
                raise PublicJobError(code='law_malformed') from None
    text = data.lstrip('\ufeff \t\r\n')
    if not text:
        raise PublicJobError(code='law_empty')
    if text.startswith('<') and re.search(r'<!doctype\s+html|<(?:html|head|body|script)\b', text[:2048], re.I):
        _check_message(text)
        raise PublicJobError(code='law_html')
    if text.startswith('<'):
        value = _xml(text, root)
    else:
        try:
            envelope = json.loads(text)
        except (ValueError, RecursionError):
            _check_message(text)
            raise PublicJobError(code='law_malformed') from None
        _check_envelope(envelope)
        value = envelope.get(root)
    _check_envelope(value)
    if root.endswith('Search'):
        tag = 'prec' if root == 'PrecSearch' else 'detc'
        if tag == 'detc' and 'Detc' in value:
            if tag in value:
                raise PublicJobError(code='law_shape')
            value[tag] = value.pop('Detc')
        if tag not in value and 'totalCnt' not in value:
            raise PublicJobError(code='law_shape')
    elif '사건번호' not in value or (root == 'PrecService' and '법원명' not in value):
        raise PublicJobError(code='law_shape')
    return value
