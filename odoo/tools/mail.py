# -*- coding: utf-8 -*-
# Part of Odoo. See LICENSE file for full copyright and licensing details.

import base64
import collections
import logging
from lxml.html import clean
import random
import re
import socket
import threading
import time

from email.header import decode_header, Header
from email.utils import getaddresses, formataddr
from lxml import etree

import odoo
from odoo.loglevels import ustr
from odoo.tools import pycompat, misc

_logger = logging.getLogger(__name__)


#----------------------------------------------------------
# HTML Sanitizer
#----------------------------------------------------------

tags_to_kill = ["script", "head", "meta", "title", "link", "style", "frame", "iframe", "base", "object", "embed"]
tags_to_remove = ['html', 'body']

# allow new semantic HTML5 tags
allowed_tags = frozenset({
    'a', 'abbr', 'acronym', 'address', 'applet', 'area', 'article', 'aside',
    'audio', 'b', 'basefont', 'bdi', 'bdo', 'big', 'blink', 'blockquote', 'body', 'br',
    'button', 'canvas', 'caption', 'center', 'cite', 'code', 'col', 'colgroup',
    'command', 'datalist', 'dd', 'del', 'details', 'dfn', 'dir', 'div', 'dl',
    'dt', 'em', 'fieldset', 'figcaption', 'figure', 'font', 'footer', 'form',
    'frameset', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'header', 'hgroup', 'hr', 'html',
    'i', 'img', 'input', 'ins', 'isindex', 'kbd', 'keygen', 'label', 'legend',
    'li', 'main', 'map', 'mark', 'marquee', 'math', 'menu', 'meter', 'nav',
    'ol', 'optgroup', 'option', 'output', 'p', 'param', 'pre', 'progress', 'q',
    'rp', 'rt', 'ruby', 's', 'samp', 'section', 'select', 'small', 'source',
    'span', 'strike', 'strong', 'sub', 'summary', 'sup', 'svg', 'table', 'tbody',
    'td', 'textarea', 'tfoot', 'th', 'thead', 'time', 'tr', 'track', 'tt', 'u',
    'ul', 'var', 'video', 'wbr'
}) | frozenset([etree.Comment])

try:
    # lxml versions exposing Cleaner defaults via clean.defs
    _base_safe_attrs = clean.defs.safe_attrs  # type: ignore[attr-defined]
except AttributeError:
    try:
        # Fallback: instantiate a Cleaner to obtain its safe_attrs defaults
        _base_safe_attrs = frozenset(clean.Cleaner().safe_attrs)
    except Exception:
        # Ultimate fallback: empty set (will be combined with custom attrs below)
        _base_safe_attrs = frozenset()

safe_attrs = _base_safe_attrs | frozenset(
    ['style',
     'data-o-mail-quote',  # quote detection
     'data-o-mail-quote-container',  # container for quoted content
     'data-o-mail-quote-node',  # individual quoted node marker
     'data-oe-model', 'data-oe-id', 'data-oe-field', 'data-oe-type', 'data-oe-expression', 'data-oe-translation-id', 'data-oe-nodeid',
     'data-publish', 'data-id', 'data-res_id', 'data-interval', 'data-member_id', 'data-scroll-background-ratio', 'data-view-id',
     'data-class',
     ])


class _Cleaner(clean.Cleaner):

    _style_re = re.compile(r'''([\w-]+)\s*:\s*((?:[^;"']|"[^";]*"|'[^';]*')+)''')

    _style_whitelist = [
        'font-size', 'font-family', 'font-weight', 'background-color', 'color', 'text-align',
        'line-height', 'letter-spacing', 'text-transform', 'text-decoration', 'opacity',
        'float', 'vertical-align', 'display',
        'padding', 'padding-top', 'padding-left', 'padding-bottom', 'padding-right',
        'margin', 'margin-top', 'margin-left', 'margin-bottom', 'margin-right',
        'white-space',
        # box model
        'border', 'border-color', 'border-radius', 'border-style', 'border-width', 'border-top',
        'height', 'width', 'max-width', 'min-width', 'min-height',
        # tables
        'border-collapse', 'border-spacing', 'caption-side', 'empty-cells', 'table-layout']

    _style_whitelist.extend(
        ['border-%s-%s' % (position, attribute)
            for position in ['top', 'bottom', 'left', 'right']
            for attribute in ('style', 'color', 'width', 'left-radius', 'right-radius')]
    )

    strip_classes = False
    sanitize_style = False

    def __call__(self, doc):
        # perform quote detection before cleaning and class removal
        for el in doc.iter(tag=etree.Element):
            self.tag_quote(el)

        super(_Cleaner, self).__call__(doc)

        for comment in list(doc.iter(etree.Comment)):
            text = comment.text or ''
            if text.startswith(('>', '->')) or '--!>' in text or '-->' in text:
                comment.drop_tree()

        # if we keep attributes but still remove classes
        if not getattr(self, 'safe_attrs_only', False) and self.strip_classes:
            for el in doc.iter(tag=etree.Element):
                self.strip_class(el)

        # if we keep style attribute, sanitize them
        if not self.style and self.sanitize_style:
            for el in doc.iter(tag=etree.Element):
                self.parse_style(el)

    def tag_quote(self, el):
        def _create_new_node(tag, text, tail=None, attrs=None):
            new_node = etree.Element(tag)
            new_node.text = text
            new_node.tail = tail
            if attrs:
                for key, val in attrs.items():
                    new_node.set(key, val)
            return new_node

        def _tag_matching_regex_in_text(regex, node, tag='span', attrs=None):
            text = node.text or ''
            if not re.search(regex, text):
                return

            child_node = None
            idx, node_idx = 0, 0
            for item in re.finditer(regex, text):
                new_node = _create_new_node(tag, text[item.start():item.end()], None, attrs)
                if child_node is None:
                    node.text = text[idx:item.start()]
                    new_node.tail = text[item.end():]
                    node.insert(node_idx, new_node)
                else:
                    child_node.tail = text[idx:item.start()]
                    new_node.tail = text[item.end():]
                    node.insert(node_idx, new_node)
                child_node = new_node
                idx = item.end()
                node_idx = node_idx + 1

        el_class = el.get('class', '') or ''
        el_id = el.get('id', '') or ''

        # gmail or yahoo // # outlook, html // # msoffice
        if ('gmail_extra' in el_class or 'yahoo_quoted' in el_class) or \
                (el.tag == 'hr' and ('stopSpelling' in el_class or 'stopSpelling' in el_id)) or \
                ('SkyDrivePlaceholder' in el_class or 'SkyDrivePlaceholder' in el_class):
            el.set('data-o-mail-quote', '1')
            if el.getparent() is not None:
                el.getparent().set('data-o-mail-quote-container', '1')

        # html signature (-- <br />blah)
        signature_begin = re.compile(r"((?:(?:^|\n)[-]{2}[\s]?$))")
        if el.text and el.find('br') is not None and re.search(signature_begin, el.text):
            el.set('data-o-mail-quote', '1')
            if el.getparent() is not None:
                el.getparent().set('data-o-mail-quote-container', '1')

        # text-based quotes (>, >>) and signatures (-- Signature)
        text_complete_regex = re.compile(r"((?:\n[>]+[^\n\r]*)+|(?:(?:^|\n)[-]{2}[\s]?[\r\n]{1,2}[\s\S]+))")
        if not el.get('data-o-mail-quote'):
            _tag_matching_regex_in_text(text_complete_regex, el, 'span', {'data-o-mail-quote': '1'})

        if el.tag == 'blockquote':
            # remove single node
            el.set('data-o-mail-quote-node', '1')
            el.set('data-o-mail-quote', '1')
        if el.getparent() is not None and (el.getparent().get('data-o-mail-quote') or el.getparent().get('data-o-mail-quote-container')) and not el.getparent().get('data-o-mail-quote-node'):
            el.set('data-o-mail-quote', '1')

    def strip_class(self, el):
        if el.attrib.get('class'):
            del el.attrib['class']

    def parse_style(self, el):
        attributes = el.attrib
        styling = attributes.get('style')
        if styling:
            valid_styles = collections.OrderedDict()
            styles = self._style_re.findall(styling)
            for style in styles:
                if style[0].lower() in self._style_whitelist:
                    valid_styles[style[0].lower()] = style[1]
            if valid_styles:
                el.attrib['style'] = '; '.join('%s:%s' % (key, val) for (key, val) in valid_styles.items())
            else:
                del el.attrib['style']


def html_sanitize(src, silent=True, sanitize_tags=True, sanitize_attributes=False, sanitize_style=False, strip_style=False, strip_classes=False):
    if not src:
        return src
    src = ustr(src, errors='replace')
    src = _remove_html_encoding_declarations(src)

    logger = logging.getLogger(__name__ + '.html_sanitize')

    # html encode email tags
    part = re.compile(r"(<(([^a<>]|a[^<>\s])[^<>]*)@[^<>]+>)", re.IGNORECASE | re.DOTALL)
    # remove results containing cite="mid:email_like@address" (ex: blockquote cite)
    # cite_except = re.compile(r"^((?!cite[\s]*=['\"]).)*$", re.IGNORECASE)
    src = part.sub(lambda m: (u'cite=' not in m.group(1) and u'alt=' not in m.group(1) and u'src=' not in m.group(1)) and misc.html_escape(m.group(1)) or m.group(1), src)
    # html encode mako tags <% ... %> to decode them later and keep them alive, otherwise they are stripped by the cleaner
    src = src.replace(u'<%', misc.html_escape(u'<%'))
    src = src.replace(u'%>', misc.html_escape(u'%>'))

    kwargs = {
        'page_structure': True,
        'style': strip_style,              # True = remove style tags/attrs
        'sanitize_style': sanitize_style,  # True = sanitize styling
        'forms': True,                     # True = remove form tags
        'remove_unknown_tags': False,
        'comments': False,
        'processing_instructions': False
    }
    if sanitize_tags:
        kwargs['allow_tags'] = allowed_tags
        if etree.LXML_VERSION >= (2, 3, 1):
            # kill_tags attribute has been added in version 2.3.1
            kwargs.update({
                'kill_tags': tags_to_kill,
                'remove_tags': tags_to_remove,
            })
        else:
            kwargs['remove_tags'] = tags_to_kill + tags_to_remove

    if sanitize_attributes and etree.LXML_VERSION >= (3, 1, 0):  # lxml < 3.1.0 does not allow to specify safe_attrs. We keep all attributes in order to keep "style"
        if strip_classes:
            current_safe_attrs = safe_attrs - frozenset(['class'])
        else:
            current_safe_attrs = safe_attrs
        kwargs.update({
            'safe_attrs_only': True,
            'safe_attrs': current_safe_attrs,
        })
    else:
        kwargs.update({
            'safe_attrs_only': False,  # keep oe-data attributes + style
            'strip_classes': strip_classes,  # remove classes, even when keeping other attributes
        })

    try:
        # some corner cases make the parser crash (such as <SCRIPT/XSS SRC=\"http://ha.ckers.org/xss.js\"></SCRIPT> in test_mail)
        src = _normalize_html_comments(src)
        src = _remove_meta_charset_declarations(src)
        cleaner = _Cleaner(**kwargs)
        cleaned = cleaner.clean_html(src)
        assert isinstance(cleaned, pycompat.text_type)
        # MAKO compatibility: $, { and } inside quotes are escaped, preventing correct mako execution
        cleaned = cleaned.replace(u'%24', u'$')
        cleaned = cleaned.replace(u'%7B', u'{')
        cleaned = cleaned.replace(u'%7D', u'}')
        cleaned = cleaned.replace(u'%20', u' ')
        cleaned = cleaned.replace(u'%5B', u'[')
        cleaned = cleaned.replace(u'%5D', u']')
        cleaned = cleaned.replace(u'%7C', u'|')
        cleaned = cleaned.replace(u'&lt;%', u'<%')
        cleaned = cleaned.replace(u'%&gt;', u'%>')
        # html considerations so real html content match database value
        cleaned.replace(u'\xa0', u'&nbsp;')
    except etree.ParserError as e:
        if u'empty' in pycompat.text_type(e):
            return u""
        if not silent:
            raise
        logger.warning(u'ParserError obtained when sanitizing %r', src, exc_info=True)
        cleaned = u'<p>ParserError when sanitizing</p>'
    except Exception:
        if not silent:
            raise
        logger.warning(u'unknown error obtained when sanitizing %r', src, exc_info=True)
        cleaned = u'<p>Unknown error when sanitizing</p>'

    # this is ugly, but lxml/etree tostring want to put everything in a 'div' that breaks the editor -> remove that
    if cleaned.startswith(u'<div>') and cleaned.endswith(u'</div>'):
        cleaned = cleaned[5:-6]

    return cleaned


_meta_tag_start_re = re.compile(r'<meta\b', re.IGNORECASE)
_html_encoding_re = re.compile(r'\bencoding\b', re.IGNORECASE)
_html_attribute_re = re.compile(
    r'''(?P<name>[^\s=/>]+)(?:\s*=\s*(?P<value>"[^"]*"|'[^']*'|[^\s>]+))?''',
    re.DOTALL
)


_html_rawtext_elements = ('script', 'style')
_html_rawtext_end_re = re.compile(
    r'</\s*(script|style)(?=[\s/>])',
    re.IGNORECASE
)
_html_comment_end_re = re.compile(r'--!?>')


def _find_html_tag_end(src, start):
    """Localiza o fim da tag e identifica fechamento fora dos valores de atributos."""
    position = start + 1
    while position < len(src) and src[position] not in '\t\n\r\f />':
        position += 1

    while position < len(src):
        while position < len(src) and src[position].isspace():
            position += 1
        if position >= len(src):
            return
        if src[position] == '>':
            return position + 1, False
        if src[position] == '/':
            if position + 1 < len(src) and src[position + 1] == '>':
                return position + 2, True
            position += 1
            continue

        while position < len(src) and src[position] not in '\t\n\r\f =/>':
            position += 1
        while position < len(src) and src[position].isspace():
            position += 1
        if position < len(src) and src[position] == '=':
            position += 1
            while position < len(src) and src[position].isspace():
                position += 1
            if position < len(src) and src[position] in ('"', "'"):
                quote = src[position]
                position += 1
                while position < len(src) and src[position] != quote:
                    position += 1
                if position < len(src):
                    position += 1
            else:
                while position < len(src) and not src[position].isspace() and src[position] != '>':
                    position += 1

def _iter_html_start_tags(src):
    """Localiza tags de abertura em uma passagem, preservando os contextos HTML."""
    position = 0
    source_length = len(src)
    while position < source_length:
        start = src.find('<', position)
        if start == -1:
            break
        if src.startswith('<!-->', start):
            position = start + 5
            continue
        if src.startswith('<!--->', start):
            position = start + 6
            continue
        if src.startswith('<!--', start):
            comment_end = _html_comment_end_re.search(src, start + 4)
            if not comment_end:
                break
            position = comment_end.end()
            continue
        if src[start:start + 9].lower() == '<![cdata[':
            end = src.find(']]>', start + 9)
            if end == -1:
                break
            position = end + 3
            continue
        if (src[start:start + 5].lower() == '<?xml' and start + 5 < source_length
                and (src[start + 5].isspace() or src[start + 5] in '?>')):
            tag_end = _find_html_tag_end(src, start)
            if tag_end is None:
                break
            end, _ = tag_end
            yield start, end, '?xml'
            position = end
            continue
        if src.startswith('<!', start) or src.startswith('<?', start):
            end = src.find('>', start + 2)
            if end == -1:
                break
            position = end + 1
            continue

        is_end_tag = src.startswith('</', start)
        name_start = start + (2 if is_end_tag else 1)
        if name_start >= source_length or not (
                'a' <= src[name_start] <= 'z' or 'A' <= src[name_start] <= 'Z'):
            position = start + 1
            continue

        name_end = name_start
        while name_end < source_length and src[name_end] not in '\t\n\r\f />':
            name_end += 1
        tag_name = src[name_start:name_end].lower()
        tag_end = _find_html_tag_end(src, start)
        if tag_end is None:
            break
        end, is_self_closing = tag_end
        position = end

        if not is_end_tag:
            yield start, end, tag_name
        if not is_end_tag and tag_name in _html_rawtext_elements and not is_self_closing:
            rawtext_end = _html_rawtext_end_re.search(src, position)
            while rawtext_end and rawtext_end.group(1).lower() != tag_name:
                rawtext_end = _html_rawtext_end_re.search(src, rawtext_end.end())
            if not rawtext_end:
                break
            position = rawtext_end.start()


def _remove_html_attributes(src, remove_encoding=False, remove_meta_charset=False):
    """Remove apenas os atributos solicitados das tags de abertura reais."""
    replacements = []
    for start, end, tag_name in _iter_html_start_tags(src):
        if not remove_encoding and not (remove_meta_charset and tag_name == 'meta'):
            continue
        original_tag = src[start:end]

        removals = []
        position = 1 + len(tag_name)
        while position < len(original_tag):
            attribute_start = position
            while position < len(original_tag) and (
                    original_tag[position].isspace() or original_tag[position] == '/'):
                position += 1
            if position >= len(original_tag) or original_tag[position] == '>':
                break

            match = _html_attribute_re.match(original_tag, position)
            if not match:
                position += 1
                continue
            name = match.group('name').lower()
            if ((remove_encoding and name == 'encoding' and match.group('value') is not None) or
                    (remove_meta_charset and tag_name == 'meta' and name == 'charset')):
                removals.append((attribute_start, match.end()))
            position = match.end()

        cleaned_tag = original_tag
        if removals:
            parts = []
            previous_end = 0
            for attribute_start, attribute_end in removals:
                parts.append(original_tag[previous_end:attribute_start])
                next_char = original_tag[attribute_end:attribute_end + 1]
                if (next_char and not next_char.isspace() and next_char not in '/>' and
                        not (tag_name == '?xml' and original_tag.startswith('?>', attribute_end))):
                    parts.append(' ')
                previous_end = attribute_end
            parts.append(original_tag[previous_end:])
            cleaned_tag = ''.join(parts)

        if cleaned_tag != original_tag:
            replacements.append((start, start + len(original_tag), cleaned_tag))

    if replacements:
        parts = []
        previous_end = 0
        for start, end, cleaned_tag in replacements:
            parts.append(src[previous_end:start])
            parts.append(cleaned_tag)
            previous_end = end
        parts.append(src[previous_end:])
        src = ''.join(parts)

    return src


def _remove_html_encoding_declarations(src):
    """Remove declarações encoding sem alterar comentários ou valores citados."""
    if not _html_encoding_re.search(src):
        return src
    return _remove_html_attributes(src, remove_encoding=True)


def _remove_meta_charset_declarations(src):
    """Remove atributos charset de tags meta reais, preservando os demais dados."""
    if not _meta_tag_start_re.search(src):
        return src
    return _remove_html_attributes(src, remove_meta_charset=True)


def _normalize_html_comments(src):
    """Normaliza limites malformados de comentários sem alterar texto ou atributos."""
    if '<!--' not in src:
        return src

    def find_comment_end(start):
        """Retorna o primeiro terminador de comentário reconhecido, se houver."""
        position = start
        while position < len(src):
            if src.startswith('--!>', position):
                return position, position + 4, True
            if src.startswith('-->', position):
                return position, position + 3, False
            position += 1

    def find_bogus_declaration_end(start):
        end = src.find('>', start + 2)
        return end + 1 if end != -1 else None

    def find_doctype_end(start):
        quote = None
        position = start + 1
        while position < len(src):
            char = src[position]
            if quote:
                if char == quote:
                    quote = None
            elif char in ('"', "'"):
                quote = char
            elif char == '>':
                return position + 1
            position += 1

    parts = []
    position = 0
    source_length = len(src)
    while position < source_length:
        if src[position] != '<':
            next_tag = src.find('<', position)
            if next_tag == -1:
                next_tag = source_length
            parts.append(src[position:next_tag])
            position = next_tag
            continue

        if src.startswith('<!-->', position):
            parts.append('<!-- -->')
            position += 5
            continue
        if src.startswith('<!--->', position):
            parts.append('<!-- -->')
            position += 6
            continue
        if src.startswith('<!--', position):
            terminator = find_comment_end(position + 4)
            if terminator and terminator[2]:
                parts.append(src[position:terminator[0]])
                parts.append('-->')
                position = terminator[1]
            elif terminator:
                parts.append(src[position:terminator[1]])
                position = terminator[1]
            else:
                parts.append(src[position:])
                break
            continue

        if src.startswith('<!', position) or src.startswith('<?', position):
            is_doctype = (
                src[position:position + 9].lower() == '<!doctype' and
                (position + 9 == source_length or src[position + 9].isspace() or src[position + 9] == '>')
            )
            tag_end = find_doctype_end(position) if is_doctype else find_bogus_declaration_end(position)
            if tag_end is None:
                parts.append(src[position:])
                break
            parts.append(src[position:tag_end])
            position = tag_end
            continue

        is_end_tag = src.startswith('</', position)
        name_start = position + (2 if is_end_tag else 1)
        if name_start >= source_length or not (
                'a' <= src[name_start] <= 'z' or 'A' <= src[name_start] <= 'Z'):
            parts.append(src[position])
            position += 1
            continue

        name_end = name_start
        while name_end < source_length and src[name_end] not in '\t\n\r\f />':
            name_end += 1
        tag_name = src[name_start:name_end].lower()
        end_info = _find_html_tag_end(src, position)
        if end_info is None:
            parts.append(src[position:])
            break
        tag_end, is_self_closing = end_info

        parts.append(src[position:tag_end])
        position = tag_end
        is_rawtext_tag = not is_end_tag and tag_name in _html_rawtext_elements
        if is_rawtext_tag and not is_self_closing:
            rawtext_end = _html_rawtext_end_re.search(src, position)
            while rawtext_end and rawtext_end.group(1).lower() != tag_name:
                rawtext_end = _html_rawtext_end_re.search(src, rawtext_end.end())
            if not rawtext_end:
                parts.append(src[position:])
                break
            parts.append(src[position:rawtext_end.start()])
            position = rawtext_end.start()

    return ''.join(parts)

#----------------------------------------------------------
# HTML/Text management
#----------------------------------------------------------

def html_keep_url(text):
    """ Transform the url into clickable link with <a/> tag """
    idx = 0
    final = ''
    link_tags = re.compile(r"""(?<!["'])((ftp|http|https):\/\/(\w+:{0,1}\w*@)?([^\s<"']+)(:[0-9]+)?(\/|\/([^\s<"']))?)(?![^\s<"']*["']|[^\s<"']*</a>)""")
    for item in re.finditer(link_tags, text):
        final += text[idx:item.start()]
        final += '<a href="%s" target="_blank">%s</a>' % (item.group(0), item.group(0))
        idx = item.end()
    final += text[idx:]
    return final

def html2plaintext(html, body_id=None, encoding='utf-8'):
    """ From an HTML text, convert the HTML to plain text.
    If @param body_id is provided then this is the tag where the
    body (not necessarily <body>) starts.
    """
    ## (c) Fry-IT, www.fry-it.com, 2007
    ## <peter@fry-it.com>
    ## download here: http://www.peterbe.com/plog/html2plaintext

    html = ustr(html)

    if not html.strip():
        return ''

    tree = etree.fromstring(html, parser=etree.HTMLParser())

    if body_id is not None:
        source = tree.xpath('//*[@id=%s]' % (body_id,))
    else:
        source = tree.xpath('//body')
    if len(source):
        tree = source[0]

    url_index = []
    i = 0
    for link in tree.findall('.//a'):
        url = link.get('href')
        if url:
            i += 1
            link.tag = 'span'
            link.text = '%s [%s]' % (link.text, i)
            url_index.append(url)

    html = ustr(etree.tostring(tree, encoding=encoding))
    # \r char is converted into &#13;, must remove it
    html = html.replace('&#13;', '')

    html = html.replace('<strong>', '*').replace('</strong>', '*')
    html = html.replace('<b>', '*').replace('</b>', '*')
    html = html.replace('<h3>', '*').replace('</h3>', '*')
    html = html.replace('<h2>', '**').replace('</h2>', '**')
    html = html.replace('<h1>', '**').replace('</h1>', '**')
    html = html.replace('<em>', '/').replace('</em>', '/')
    html = html.replace('<tr>', '\n')
    html = html.replace('</p>', '\n')
    html = re.sub(r'<br\s*/?>', '\n', html)
    html = re.sub('<.*?>', ' ', html)
    html = html.replace(' ' * 2, ' ')
    html = html.replace('&gt;', '>')
    html = html.replace('&lt;', '<')
    html = html.replace('&amp;', '&')

    # strip all lines
    html = '\n'.join([x.strip() for x in html.splitlines()])
    html = html.replace('\n' * 2, '\n')

    for i, url in enumerate(url_index):
        if i == 0:
            html += '\n\n'
        html += ustr('[%s] %s\n') % (i + 1, url)

    return html

def plaintext2html(text, container_tag=False):
    """ Convert plaintext into html. Content of the text is escaped to manage
        html entities, using misc.html_escape().
        - all \n,\r are replaced by <br />
        - enclose content into <p>
        - convert url into clickable link
        - 2 or more consecutive <br /> are considered as paragraph breaks

        :param string container_tag: container of the html; by default the
            content is embedded into a <div>
    """
    text = misc.html_escape(ustr(text))

    # 1. replace \n and \r
    text = text.replace('\n', '<br/>')
    text = text.replace('\r', '<br/>')

    # 2. clickable links
    text = html_keep_url(text)

    # 3-4: form paragraphs
    idx = 0
    final = '<p>'
    br_tags = re.compile(r'(([<]\s*[bB][rR]\s*\/?[>]\s*){2,})')
    for item in re.finditer(br_tags, text):
        final += text[idx:item.start()] + '</p><p>'
        idx = item.end()
    final += text[idx:] + '</p>'

    # 5. container
    if container_tag:
        final = '<%s>%s</%s>' % (container_tag, final, container_tag)
    return ustr(final)

def append_content_to_html(html, content, plaintext=True, preserve=False, container_tag=False):
    """ Append extra content at the end of an HTML snippet, trying
        to locate the end of the HTML document (</body>, </html>, or
        EOF), and converting the provided content in html unless ``plaintext``
        is False.
        Content conversion can be done in two ways:
        - wrapping it into a pre (preserve=True)
        - use plaintext2html (preserve=False, using container_tag to wrap the
            whole content)
        A side-effect of this method is to coerce all HTML tags to
        lowercase in ``html``, and strip enclosing <html> or <body> tags in
        content if ``plaintext`` is False.

        :param str html: html tagsoup (doesn't have to be XHTML)
        :param str content: extra content to append
        :param bool plaintext: whether content is plaintext and should
            be wrapped in a <pre/> tag.
        :param bool preserve: if content is plaintext, wrap it into a <pre>
            instead of converting it into html
    """
    html = ustr(html)
    if plaintext and preserve:
        content = u'\n<pre>%s</pre>\n' % misc.html_escape(ustr(content))
    elif plaintext:
        content = '\n%s\n' % plaintext2html(content, container_tag)
    else:
        content = re.sub(r'(?i)(</?(?:html|body|head|!\s*DOCTYPE)[^>]*>)', '', content)
        content = u'\n%s\n' % ustr(content)
    # Force all tags to lowercase
    html = re.sub(r'(</?)(\w+)([ >])',
        lambda m: '%s%s%s' % (m.group(1), m.group(2).lower(), m.group(3)), html)
    insert_location = html.find('</body>')
    if insert_location == -1:
        insert_location = html.find('</html>')
    if insert_location == -1:
        return '%s%s' % (html, content)
    return '%s%s%s' % (html[:insert_location], content, html[insert_location:])

#----------------------------------------------------------
# Emails
#----------------------------------------------------------

# matches any email in a body of text
email_re = re.compile(r"""([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,63})""", re.VERBOSE)

# matches a string containing only one email
single_email_re = re.compile(r"""^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,63}$""", re.VERBOSE)

# Updated in 7.0 to match the model name as well
# Typical form of references is <timestamp-openerp-record_id-model_name@domain>
# group(1) = the record ID ; group(2) = the model (if any) ; group(3) = the domain
reference_re = re.compile(r"<.*-open(?:object|erp)-(\\d+)(?:-([\w.]+))?[^>]*@([^>]*)>", re.UNICODE)
discussion_re = re.compile("<.*-open(?:object|erp)-private[^>]*@([^>]*)>", re.UNICODE)

mail_header_msgid_re = re.compile('<[^<>]+>')

email_addr_escapes_re = re.compile(r'[\\"]')

def generate_tracking_message_id(res_id):
    """Returns a string that can be used in the Message-ID RFC822 header field

       Used to track the replies related to a given object thanks to the "In-Reply-To"
       or "References" fields that Mail User Agents will set.
    """
    try:
        rnd = random.SystemRandom().random()
    except NotImplementedError:
        rnd = random.random()
    rndstr = ("%.15f" % rnd)[2:]
    return "<%s.%.15f-openerp-%s@%s>" % (rndstr, time.time(), res_id, socket.gethostname())

def email_send(email_from, email_to, subject, body, email_cc=None, email_bcc=None, reply_to=False,
               attachments=None, message_id=None, references=None, openobject_id=False, debug=False, subtype='plain', headers=None,
               smtp_server=None, smtp_port=None, ssl=False, smtp_user=None, smtp_password=None, cr=None, uid=None):
    """Low-level function for sending an email (deprecated).

    :deprecate: since OpenERP 6.1, please use ir.mail_server.send_email() instead.
    :param email_from: A string used to fill the `From` header, if falsy,
                       config['email_from'] is used instead.  Also used for
                       the `Reply-To` header if `reply_to` is not provided
    :param email_to: a sequence of addresses to send the mail to.
    """

    # If not cr, get cr from current thread database
    local_cr = None
    if not cr:
        db_name = getattr(threading.currentThread(), 'dbname', None)
        if db_name:
            local_cr = cr = odoo.registry(db_name).cursor()
        else:
            raise Exception("No database cursor found, please pass one explicitly")

    # Send Email
    try:
        mail_server_pool = odoo.registry(cr.dbname)['ir.mail_server']
        res = False
        # Pack Message into MIME Object
        email_msg = mail_server_pool.build_email(email_from, email_to, subject, body, email_cc, email_bcc, reply_to,
                   attachments, message_id, references, openobject_id, subtype, headers=headers)

        res = mail_server_pool.send_email(cr, uid or 1, email_msg, mail_server_id=None,
                       smtp_server=smtp_server, smtp_port=smtp_port, smtp_user=smtp_user, smtp_password=smtp_password,
                       smtp_encryption=('ssl' if ssl else None), smtp_debug=debug)
    except Exception:
        _logger.exception("tools.email_send failed to deliver email")
        return False
    finally:
        if local_cr:
            cr.close()
    return res

def email_split_tuples(text):
    """ Return a list of (name, email) address tuples found in ``text`` . Note
    that text should be an email header or a stringified email list as it may
    give broader results than expected on actual text. """
    def _parse_based_on_spaces(pair):
        """ With input 'name email@domain.com' (missing quotes for a formatting)
        getaddresses returns ('', 'name email@domain.com). This when having no
        name and an email a fallback to enhance parsing is to redo a getaddresses
        by replacing spaces by commas. The new email will be split into sub pairs
        allowing to find the email and name parts, allowing to make a new name /
        email pair. Emails should not contain spaces thus this is coherent with
        email formation. """
        name, email = pair
        if not name and email and ' ' in email:
            inside_pairs = getaddresses([email.replace(' ', ',')])
            name_parts, found_email = [], False
            for pair in inside_pairs:
                if pair[1] and '@' not in pair[1]:
                    name_parts.append(pair[1])
                if pair[1] and '@' in pair[1]:
                    found_email = pair[1]
            name, email = (' '.join(name_parts), found_email) if found_email else (name, email)
        return (name, email)

    if not text:
        return []

    # found valid pairs, filtering out failed parsing
    valid_pairs = [
        (addr[0], addr[1]) for addr in getaddresses([text])
        # getaddresses() returns '' when email parsing fails, and
        # sometimes returns emails without at least '@'. The '@'
        # is strictly required in RFC2822's `addr-spec`.
        if addr[1] and '@' in addr[1]
    ]
    # corner case: returning '@gmail.com'-like email (see test_email_split)
    if any(pair[1].startswith('@') for pair in valid_pairs):
        filtered = [
            found_email for found_email in email_re.findall(text)
            if found_email and not found_email.startswith('@')
        ]
        if filtered:
            valid_pairs = [('', found_email) for found_email in filtered]

    return list(map(_parse_based_on_spaces, valid_pairs))

def email_split(text):
    """ Return a list of the email addresses found in ``text`` """
    if not text:
        return []
    return [email for (name, email) in email_split_tuples(text)]

def email_split_and_format(text):
    """ Return a list of email addresses found in ``text``, formatted using
    formataddr. """
    if not text:
        return []
    return [formataddr((name, email)) for (name, email) in email_split_tuples(text)]

def email_escape_char(email_address):
    """ Escape problematic characters in the given email address string"""
    return email_address.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')

def email_references(references):
    ref_match, model, thread_id, hostname, is_private = False, False, False, False, False
    if references:
        ref_match = reference_re.search(references)
    if ref_match:
        model = ref_match.group(2)
        thread_id = int(ref_match.group(1))
        hostname = ref_match.group(3)
    else:
        ref_match = discussion_re.search(references)
        if ref_match:
            is_private = True
    return (ref_match, model, thread_id, hostname, is_private)


def email_domain_extract(email):
    """Return the domain of the given email."""
    if not email:
        return

    email_split = getaddresses([email])
    if not email_split or not email_split[0]:
        return

    _, _, domain = email_split[0][1].rpartition('@')
    return domain

# was mail_message.decode()
def decode_smtp_header(smtp_header, quoted=False):
    """Returns unicode() string conversion of the given encoded smtp header
    text. email.header decode_header method return a decoded string and its
    charset for each decoded part of the header. This method unicodes the
    decoded header and join them in a complete string.

    :param bool quoted: when True, encoded words in the header will be turned into RFC822
        quoted-strings after decoding, which is appropriate for address headers
    """
    if isinstance(smtp_header, Header):
        smtp_header = ustr(smtp_header)
    if smtp_header:
        pairs = decode_header(smtp_header.replace('\r', ''))
        tokens = []
        for token, enc in pairs:
            token = ustr(token, enc)
            if enc and quoted:
                # re-quote the encoded word to form an RFC822 quoted-string
                token = email_addr_escapes_re.sub(r'\\\g<0>', token)
                tokens.append('"%s"' % token)
            else:
                # plain word
                tokens.append(token)
        return ''.join(tokens)
    return ''


# was mail_thread.decode_header()
def decode_message_header(message, header, separator=' '):
    return separator.join(decode_smtp_header(h) for h in message.get_all(header, []) if h)

def formataddr(pair, charset='utf-8'):
    """Pretty format a 2-tuple of the form (realname, email_address).
    Set the charset to ascii to get a RFC-2822 compliant email.
    The email address is considered valid and is left unmodified.
    If the first element of pair is falsy then only the email address
    is returned.
    >>> formataddr(('John Doe', 'johndoe@example.com'))
    '"John Doe" <johndoe@example.com>'
    >>> formataddr(('', 'johndoe@example.com'))
    'johndoe@example.com'
    """
    name, address = pair
    address.encode('ascii')
    if name:
        try:
            name.encode(charset)
        except UnicodeEncodeError:
            # charset mismatch, encode as utf-8/base64
            # rfc2047 - MIME Message Header Extensions for Non-ASCII Text
            return "=?utf-8?b?{name}?= <{addr}>".format(
                name=base64.b64encode(name.encode('utf-8')).decode('ascii'),
                addr=address)
        else:
            # ascii name, escape it if needed
            # rfc2822 - Internet Message Format
            #   #section-3.4 - Address Specification
            return '"{name}" <{addr}>'.format(
                name=email_addr_escapes_re.sub(r'\\\g<0>', name),
                addr=address)
    return address


def encapsulate_email(old_email, new_email):
    """Change the FROM of the message and use the old one as name.

    e.g.
    * Old From: "Admin" <admin@gmail.com>
    * New From: notifications@odoo.com
    * Output: "Admin" <notifications@odoo.com>
    """
    old_email_split = getaddresses([old_email])
    if not old_email_split or not old_email_split[0]:
        return old_email

    new_email_split = getaddresses([new_email])
    if not new_email_split or not new_email_split[0]:
        return

    old_name, old_email = old_email_split[0]
    if old_name:
        name_part = old_name
    else:
        name_part = old_email.split("@")[0]

    return formataddr((
        name_part,
        new_email_split[0][1],
    ))


def email_normalize(text, strict=True):
    """ Sanitize and standardize email address entries. As of rfc5322 section
    3.4.1 local-part is case-sensitive. However most main providers do consider
    the local-part as case insensitive. With the introduction of smtp-utf8
    within odoo, this assumption is certain to fall short for international
    emails. We now consider that

      * if local part is ascii: normalize still 'lower' ;
      * else: use as it, SMTP-UF8 is made for non-ascii local parts;

    Concerning domain part of the address, as of v14 international domain (IDNA)
    are handled fine. The domain is always lowercase, lowering it is fine as it
    is probably an error. With the introduction of IDNA, there is an encoding
    that allow non-ascii characters to be encoded to ascii ones, using 'idna.encode'.

    A normalized email is considered as :
    - having a left part + @ + a right part (the domain can be without '.something')
    - having no name before the address. Typically, having no 'Name <>'
    Ex:
    - Possible Input Email : 'Name <NaMe@DoMaIn.CoM>'
    - Normalized Output Email : 'name@domain.com'

    :param boolean strict: if True, text should contain a single email
      (default behavior in stable 14+). If more than one email is found no
      normalized email is returned. If False the first found candidate is used
      e.g. if email is 'tony@e.com, "Tony2" <tony2@e.com>', result is either
      False (strict=True), either 'tony@e.com' (strict=False).

    :return: False if no email found (or if more than 1 email found when being
      in strict mode); normalized email otherwise;
    """
    emails = email_split(text)
    if not emails or (strict and len(emails) != 1):
        return False

    return _normalize_email(emails[0])

def _normalize_email(email):
    """ As of rfc5322 section 3.4.1 local-part is case-sensitive. However most
    main providers do consider the local-part as case insensitive. With the
    introduction of smtp-utf8 within odoo, this assumption is certain to fall
    short for international emails. We now consider that

      * if local part is ascii: normalize still 'lower' ;
      * else: use as it, SMTP-UF8 is made for non-ascii local parts;

    Concerning domain part of the address, as of v14 international domain (IDNA)
    are handled fine. The domain is always lowercase, lowering it is fine as it
    is probably an error. With the introduction of IDNA, there is an encoding
    that allow non-ascii characters to be encoded to ascii ones, using 'idna.encode'.

    A normalized email is considered as :
    - having a left part + @ + a right part (the domain can be without '.something')
    - having no name before the address. Typically, having no 'Name <>'
    Ex:
    - Possible Input Email : 'Name <NaMe@DoMaIn.CoM>'
    - Normalized Output Email : 'name@domain.com'
    """
    local_part, at, domain = email.rpartition('@')
    try:
        local_part.encode('ascii')
    except UnicodeEncodeError:
        pass
    else:
        local_part = local_part.lower()
    return local_part + at + domain.lower()

def parse_contact_from_email(text):
    """ Parse contact name and email (given by text) in order to find contact
    information, able to populate records like partners, leads, ...
    Supported syntax:

      * Raoul <raoul@grosbedon.fr>
      * "Raoul le Grand" <raoul@grosbedon.fr>
      * Raoul raoul@grosbedon.fr (strange fault tolerant support from
        df40926d2a57c101a3e2d221ecfd08fbb4fea30e now supported directly
        in 'email_split_tuples';

    Otherwise: default, text is set as name.

    :return: name, email (normalized if possible)
    """
    if not text or not text.strip():
        return '', ''
    split_results = email_split_tuples(text.rstrip())
    name, email = split_results[0] if split_results else ('', '')

    if email:
        email_normalized = email_normalize(email, strict=False) or email
    else:
        name, email_normalized = text, ''

    return name, email_normalized