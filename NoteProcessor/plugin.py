#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NoteProcessor - Sigil Edit Plugin
仅处理 Spine 内 XHTML 文件 <p> 标签内的单行行内注释（含单行仅有注释的独立段合并），
安全转换为多看/掌阅双兼容弹注并全书连续重新编号。
- 严格安全 XML 解析：遇到有问题的 XHTML、不对称行内标签、超链接内嵌套、
  重复注释引用/重复 ID、孤立 <aside> 或编号冲突时，直接报错退出，不修改任何文件。
- 弹注内容有意采用纯文本：提取注释时会剥离注释内部的行内样式标签（并将 <ruby>
  转换为「基准字（注音）」纯文本），以保证掌阅 zy-footnote 属性与多看 <aside>
  内容完全一致及各阅读器弹窗兼容性，此为有意设计，并非遗漏富文本保留的 bug。
- 保留非注释结构：完整保留根元素前后的注释、处理指令（PI）与原始尾部空白，
  并对序列化结果执行严格 XML 回检，确保写入前不会破坏文档结构。
- 引号/句界守卫：仅输出警告，不跳过处理。
- 正常处理结束时弹窗展示结果，提供「保存」与「取消」按钮（弹窗失败时默认取消保存）。
"""

import html
import html.entities
import os
import posixpath
import re
import traceback
from collections import defaultdict
from lxml import etree

XHTML_NS = "http://www.w3.org/1999/xhtml"
EPUB_NS = "http://www.idpf.org/2007/ops"
XML_NS = "http://www.w3.org/XML/1998/namespace"
EPUB_TYPE_ATTR = "{%s}type" % EPUB_NS
etree.register_namespace("epub", EPUB_NS)
XML_ID_ATTR = "{%s}id" % XML_NS

# 触发行内注释的前缀（不跨行）：
# - 仅支持带全角冒号「：」或半角冒号「:」的「注/译注/编注（可选编号）+ 冒号」格式；
# - 不再允许无冒号仅以空格分隔（如「译注 」「编注 」「注1 」），
#   避免误触发「（注 意事项）」「（译注 见后）」「（注1 见附录）」等正文词组。
TRIGGER_RE = re.compile(
    r"[ \t\u3000]*（[※﹡* \t\u3000]*"
    r"[譯译編编]?[註注][ \t\u3000]*\d*[ \t\u3000]*[:：][ \t\u3000]*"
)
# 注释前缀规范化（统一半角/全角冒号与空格为全角「：」）
PREFIX_NORM_RE = re.compile(
    r"^[※﹡*\s\u3000]*([譯译編编]?[註注])(?:[\s\u3000]*(\d+))?[\s\u3000]*[:：][\s\u3000]*(.*)$",
    re.DOTALL,
)
# 纯空白判定（独立注释段合并仅清理明确空白，不误删标点）
WHITESPACE_ONLY_RE = re.compile(r"^[\s\u3000\u00a0]*$")
# 常见注标上标特征（严格要求为注释标记才合并，不因相邻误删普通上标）
NOTE_SUP_RE = re.compile(
    r"^[\s\u3000]*(?:[※﹡*†‡§#]+|[註注]\d*|[\[\(（【]\d{1,3}[\]\)）】]|\d{1,3}|[①-⑳⑴-⒇⒈-⒛]+)[\s\u3000]*$"
)
# 数学/科学/单位底数与上下文特征（避免误伤各类数学/化学/物理上标）
MATH_BASE_RE = re.compile(
    r"(?:[0-9０-９A-Za-zＡ-Ｚａ-ｚ\u0370-\u03ff\U0001d400-\U0001d7ff"
    r"\)\]\}\|⟩）］°℃℉′″ÅΩµμ‰%∞ℓ米克秒升帕瓦伏安欧赫焦牛度尺寸里亩])[ \t\u3000]*$"
)
MATH_OP_AFTER_RE = re.compile(r"^[ \t\u3000]*[+\-−×÷=<>≤≥≠≈·⋅/]")
ISOTOPE_AFTER_RE = re.compile(r"^[A-Z][a-z]?(?![A-Za-z])")
MATH_VAR_TAG_NAMES = frozenset({"i", "var", "code", "math"})
MATH_SINGLE_VAR_RE = re.compile(r"(?:^|[\s\u3000+\-−×÷=<>(\[{（【,，。；;])[A-Za-z\u0370-\u03ff]$")
# 普通上标与新脚注之间允许的间隔（仅空白与常见标点）
ALLOWED_SUP_GAP_RE = re.compile(
    r"^[\s\u3000\u00a0,，。、；;：:！!？?—…·\-\(\)（）\[\]【】「」『』《》\"'“”‘’]*$"
)
NOTE_IMAGE_NAMES = ("note.png", "note.webp", "note.jpg", "note.jpeg")

# 引号与句界守卫规则（仅警告，不跳过）
QUOTE_PAIRS = (
    ("「", "」"),
    ("『", "』"),
    ("“", "”"),
    ("‘", "’"),
    ("《", "》"),
)
DIALOGUE_END_RE = re.compile(r"[。！？][」』”]")
SENTENCE_END_RE = re.compile(r"[。！？]")
LONG_NOTE_WARN_LEN = 180

VOID_TAGS = frozenset(
    {
        "area", "base", "br", "col", "embed", "hr", "img",
        "input", "link", "meta", "param", "source", "track", "wbr",
    }
)
MEDIA_OR_BREAK_TAGS = frozenset(
    {"img", "svg", "br", "hr", "video", "audio", "iframe", "object", "canvas"}
)
ANCHOR_ATTRS = frozenset({"id", "name", "href", EPUB_TYPE_ATTR, "epub:type", XML_ID_ATTR})

NAMED_ENTITY_RE = re.compile(r"&([A-Za-z][A-Za-z0-9]+);")
DTD_ENTITY_DECL_RE = re.compile(r"<!ENTITY\s+(?:%\s+)?([A-Za-z_][A-Za-z0-9._:-]*)\b")
XML_DECL_ENCODING_RE = re.compile(
    r"^(\ufeff?<\?xml\b[^?]*?\bencoding\s*=\s*)(['\"])([^'\"]+)\2",
    re.IGNORECASE,
)
XMLNS_ATTR_RE = re.compile(r"""\bxmlns(?::([A-Za-z_][\w.-]*))?\s*=\s*(?:"([^"]*)"|'([^']*)')""")
BUILTIN_XML_ENTITIES = frozenset({"amp", "lt", "gt", "quot", "apos"})

# 哨兵字符：阻止括号扫描跨越已生成的脚注 <sup>、图片或保留实体
BARRIER_CHAR = "\uE000"


class FatalProcessError(Exception):
    """致命错误：触发后立即终止插件，不写入任何修改。"""

    def __init__(self, href, lineno, message):
        self.href = href
        self.lineno = lineno
        self.message = message
        loc = "%s (第 %s 行)" % (href, lineno) if lineno else href
        super().__init__("[%s] %s" % (loc, message))


def local_name(tag):
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def make_tag(name, ns):
    return "{%s}%s" % (ns, name) if ns else name


def get_ns(el):
    if isinstance(el.tag, str) and el.tag.startswith("{"):
        return el.tag[1:].split("}", 1)[0]
    return None


def _has_anchor_attr(el):
    for k in el.attrib:
        if k in ANCHOR_ATTRS:
            return True
    return False


# ==================== 词法级 DOCTYPE 提取、安全实体替换与前后序保留 ====================

def _scan_doctype_end(xml_text, start):
    """
    从 <!DOCTYPE 起始位置扫描到匹配的结束 '>' 之后一位。
    完整跳过内部子集中的 <!-- ... --> 注释、<? ... ?> 处理指令、引号内容与嵌套 <!...> 声明。
    未闭合时返回 -1。
    """
    n = len(xml_text)
    i = start + 9
    bracket_depth = 0
    quote = None

    while i < n:
        if quote is not None:
            if xml_text[i] == quote:
                quote = None
            i += 1
            continue

        if bracket_depth > 0:
            if xml_text.startswith("<!--", i):
                end = xml_text.find("-->", i + 4)
                if end == -1:
                    return -1
                i = end + 3
                continue
            if xml_text.startswith("<?", i):
                end = xml_text.find("?>", i + 2)
                if end == -1:
                    return -1
                i = end + 2
                continue
            if xml_text.startswith("<!", i):
                # 内部子集中的嵌套声明（<!ENTITY ...>、<!ELEMENT ...> 等）
                j = i + 2
                inner_q = None
                while j < n:
                    c = xml_text[j]
                    if inner_q is not None:
                        if c == inner_q:
                            inner_q = None
                    else:
                        if c in ('"', "'"):
                            inner_q = c
                        elif c == ">":
                            j += 1
                            break
                    j += 1
                else:
                    return -1
                i = j
                continue
            ch = xml_text[i]
            if ch in ('"', "'"):
                quote = ch
            elif ch == "[":
                bracket_depth += 1
            elif ch == "]":
                bracket_depth -= 1
            i += 1
        else:
            ch = xml_text[i]
            if ch in ('"', "'"):
                quote = ch
            elif ch == "[":
                bracket_depth += 1
            elif ch == ">":
                return i + 1
            i += 1

    return -1


def _extract_dtd_declared_entities(doctype_text):
    """
    复用 DTD 扫描器状态机，仅在内部子集 [...] 的顶层声明位置识别 <!ENTITY 名称，
    完整跳过 <!-- ... -->、<? ... ?> 以及引号中的实体替换文本。
    """
    entities = set()
    n = len(doctype_text)
    i = 9 if doctype_text[:9].upper() == "<!DOCTYPE" else 0
    bracket_depth = 0
    quote = None

    while i < n:
        if quote is not None:
            if doctype_text[i] == quote:
                quote = None
            i += 1
            continue

        if bracket_depth == 0:
            ch = doctype_text[i]
            if ch in ('"', "'"):
                quote = ch
            elif ch == "[":
                bracket_depth += 1
            elif ch == ">":
                break
            i += 1
            continue

        # 处于内部子集 [...] 内
        if doctype_text.startswith("<!--", i):
            end = doctype_text.find("-->", i + 4)
            if end == -1:
                break
            i = end + 3
            continue
        if doctype_text.startswith("<?", i):
            end = doctype_text.find("?>", i + 2)
            if end == -1:
                break
            i = end + 2
            continue
        if doctype_text.startswith("<!", i):
            # 仅在真正的声明起始位置匹配 <!ENTITY
            m = DTD_ENTITY_DECL_RE.match(doctype_text, i)
            if m:
                entities.add(m.group(1))
            j = i + 2
            inner_q = None
            while j < n:
                c = doctype_text[j]
                if inner_q is not None:
                    if c == inner_q:
                        inner_q = None
                else:
                    if c in ('"', "'"):
                        inner_q = c
                    elif c == ">":
                        j += 1
                        break
                j += 1
            i = j
            continue

        ch = doctype_text[i]
        if ch in ('"', "'"):
            quote = ch
        elif ch == "[":
            bracket_depth += 1
        elif ch == "]":
            bracket_depth -= 1
        i += 1

    return entities


def _find_doctype_span(xml_text):
    """
    词法扫描 <!DOCTYPE ...>（完整支持 [...] 内部子集、注释、PI 与引号），
    返回 (start, end) 或 None。
    """
    n = len(xml_text)
    i = 0
    while i < n:
        if xml_text.startswith("<!--", i):
            end = xml_text.find("-->", i + 4)
            if end == -1:
                return None
            i = end + 3
        elif xml_text.startswith("<?", i):
            end = xml_text.find("?>", i + 2)
            if end == -1:
                return None
            i = end + 2
        elif xml_text[i : i + 9].upper() == "<!DOCTYPE":
            end = _scan_doctype_end(xml_text, i)
            return (i, end) if end != -1 else None
        elif xml_text[i] == "<" and not xml_text.startswith("<!", i):
            return None
        else:
            i += 1
    return None


def _sub_html_entities_in_fragment(text, skip_entities):
    def _sub(m):
        name = m.group(1)
        if name in BUILTIN_XML_ENTITIES or name in skip_entities:
            return m.group(0)
        val = html.entities.html5.get(name + ";")
        if val is None:
            return m.group(0)
        return "".join("&#%d;" % ord(ch) for ch in val)

    return NAMED_ENTITY_RE.sub(_sub, text)


def _replace_html_entities_safe(xml_text, skip_entities):
    """
    区分 XML 文本、属性值、CDATA、注释、PI 与 DTD 内部子集，
    仅替换元素文本和标签属性值中的 HTML 命名实体，绝不破坏 CDATA/注释/DTD，且不改变行号。
    """
    out = []
    n = len(xml_text)
    i = 0

    while i < n:
        lt = xml_text.find("<", i)
        if lt == -1:
            out.append(_sub_html_entities_in_fragment(xml_text[i:], skip_entities))
            break

        if lt > i:
            out.append(_sub_html_entities_in_fragment(xml_text[i:lt], skip_entities))
            i = lt

        # 1. CDATA：原样保留
        if xml_text.startswith("<![CDATA[", i):
            end = xml_text.find("]]>", i + 9)
            if end == -1:
                out.append(xml_text[i:])
                break
            out.append(xml_text[i : end + 3])
            i = end + 3
        # 2. 注释：原样保留
        elif xml_text.startswith("<!--", i):
            end = xml_text.find("-->", i + 4)
            if end == -1:
                out.append(xml_text[i:])
                break
            out.append(xml_text[i : end + 3])
            i = end + 3
        # 3. 处理指令 <?...?>：原样保留
        elif xml_text.startswith("<?", i):
            end = xml_text.find("?>", i + 2)
            if end == -1:
                out.append(xml_text[i:])
                break
            out.append(xml_text[i : end + 2])
            i = end + 2
        # 4. DOCTYPE / DTD 声明（含内部子集、注释、PI、嵌套声明）：原样保留
        elif xml_text[i : i + 9].upper() == "<!DOCTYPE":
            end = _scan_doctype_end(xml_text, i)
            if end == -1:
                out.append(xml_text[i:])
                break
            out.append(xml_text[i:end])
            i = end
        # 5. 其他 <!...> 声明：原样保留
        elif xml_text.startswith("<!", i):
            end = xml_text.find(">", i + 2)
            if end == -1:
                out.append(xml_text[i:])
                break
            out.append(xml_text[i : end + 1])
            i = end + 1
        # 6. 普通标签：仅在引号属性值内部替换 HTML 命名实体
        else:
            j = i + 1
            seg_start = i
            quote = None
            val_start = None
            while j < n:
                ch = xml_text[j]
                if quote:
                    if ch == quote:
                        out.append(
                            _sub_html_entities_in_fragment(
                                xml_text[val_start:j], skip_entities
                            )
                        )
                        out.append(ch)
                        quote = None
                        seg_start = j + 1
                else:
                    if ch in ('"', "'"):
                        out.append(xml_text[seg_start : j + 1])
                        quote = ch
                        val_start = j + 1
                    elif ch == ">":
                        out.append(xml_text[seg_start : j + 1])
                        j += 1
                        break
                j += 1
            else:
                out.append(xml_text[seg_start:])
            i = j

    return "".join(out)


def _find_root_open_tag_span(xml_text):
    """定位根元素起始标签（如 <html ...>）的精确起止下标，跳过注释、PI 与 DOCTYPE。"""
    n = len(xml_text)
    i = 0
    while i < n:
        if xml_text.startswith("<!--", i):
            end = xml_text.find("-->", i + 4)
            if end == -1:
                return None
            i = end + 3
        elif xml_text.startswith("<?", i):
            end = xml_text.find("?>", i + 2)
            if end == -1:
                return None
            i = end + 2
        elif xml_text[i : i + 9].upper() == "<!DOCTYPE":
            end = _scan_doctype_end(xml_text, i)
            if end == -1:
                return None
            i = end
        elif xml_text.startswith("<!", i):
            end = xml_text.find(">", i + 2)
            if end == -1:
                return None
            i = end + 1
        elif xml_text[i] == "<":
            start = i
            j = i + 1
            quote = None
            while j < n:
                ch = xml_text[j]
                if quote is not None:
                    if ch == quote:
                        quote = None
                else:
                    if ch in ('"', "'"):
                        quote = ch
                    elif ch == ">":
                        return (start, j + 1)
                j += 1
            return None
        else:
            i += 1
    return None


def _find_root_end(xml_text, open_start, open_end):
    """
    从根元素起始标签起扫描到根元素闭合标签（如 </html>）结束后的精确下标。
    跳过 CDATA、注释、PI 与属性值中的引号，以完整分离根元素之后的注释、PI 与原始尾部空白。
    未找到闭合位置时返回 -1。
    """
    if xml_text[open_start:open_end].rstrip().endswith("/>"):
        return open_end

    n = len(xml_text)
    depth = 1
    i = open_end

    while i < n and depth > 0:
        lt = xml_text.find("<", i)
        if lt == -1:
            return -1
        i = lt

        if xml_text.startswith("<![CDATA[", i):
            end = xml_text.find("]]>", i + 9)
            if end == -1:
                return -1
            i = end + 3
        elif xml_text.startswith("<!--", i):
            end = xml_text.find("-->", i + 4)
            if end == -1:
                return -1
            i = end + 3
        elif xml_text.startswith("<?", i):
            end = xml_text.find("?>", i + 2)
            if end == -1:
                return -1
            i = end + 2
        elif xml_text.startswith("</", i):
            end = xml_text.find(">", i + 2)
            if end == -1:
                return -1
            depth -= 1
            i = end + 1
            if depth == 0:
                return i
        elif xml_text.startswith("<!", i):
            end = xml_text.find(">", i + 2)
            if end == -1:
                return -1
            i = end + 1
        else:
            j = i + 1
            quote = None
            while j < n:
                ch = xml_text[j]
                if quote is not None:
                    if ch == quote:
                        quote = None
                else:
                    if ch in ('"', "'"):
                        quote = ch
                    elif ch == ">":
                        if not (j > i + 1 and xml_text[j - 1] == "/"):
                            depth += 1
                        i = j + 1
                        break
                j += 1
            else:
                return -1

    return -1


def _check_xml_decl_utf8(xml_text, href):
    """若 XML 声明显式指定了非 UTF-8 编码，直接报错退出，不静默改写或强行解析。"""
    m = XML_DECL_ENCODING_RE.match(xml_text)
    if m:
        enc = m.group(3).strip()
        if enc.lower() != "utf-8":
            raise FatalProcessError(
                href,
                1,
                '检测到非 UTF-8 的 XML 编码声明（encoding="%s"），已中止处理。' % enc,
            )


def _make_strict_xml_parser():
    return etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        dtd_validation=False,
        load_dtd=False,
        huge_tree=False,
        recover=False,
        remove_blank_text=False,
        strip_cdata=False,
    )


def parse_xhtml_strict(xhtml_text, href, warnings=None):
    """
    使用保守安全的 XMLParser 严格解析 XHTML（禁用外部实体、网络、DTD 加载与容错恢复）。
    原样捕获：
    - 根元素之前的前言（含 BOM、XML 声明、DOCTYPE、注释、PI 与空行）；
    - 原始根元素起始标签；
    - 根元素之后的尾序（含根元素后面的注释、PI 与原始尾部空白）。
    任何语法错误或非 UTF-8 编码声明直接抛出 FatalProcessError 终止处理。
    """
    _check_xml_decl_utf8(xhtml_text, href)

    doctype = ""
    dtd_declared_entities = set()
    dt_span = _find_doctype_span(xhtml_text)
    if dt_span is not None:
        doctype = xhtml_text[dt_span[0] : dt_span[1]]
        dtd_declared_entities.update(_extract_dtd_declared_entities(doctype))

    parser = _make_strict_xml_parser()
    text_to_parse = (
        _replace_html_entities_safe(xhtml_text, dtd_declared_entities)
        if doctype
        else xhtml_text
    )

    try:
        root = etree.fromstring(text_to_parse.encode("utf-8"), parser=parser)
    except etree.XMLSyntaxError as exc:
        lineno = getattr(exc, "lineno", None)
        raise FatalProcessError(href, lineno, "XHTML 语法错误：%s" % exc)

    orig_prologue = ""
    orig_root_tag = ""
    orig_epilogue = ""
    rt_span = _find_root_open_tag_span(xhtml_text)
    if rt_span is not None:
        orig_prologue = xhtml_text[: rt_span[0]]
        candidate_tag = xhtml_text[rt_span[0] : rt_span[1]]
        if not candidate_tag.rstrip().endswith("/>"):
            orig_root_tag = candidate_tag
        root_end = _find_root_end(xhtml_text, rt_span[0], rt_span[1])
        if root_end != -1:
            orig_epilogue = xhtml_text[root_end:]
        else:
            m_trail = re.search(r"[ \t\r\n]+$", xhtml_text)
            orig_epilogue = m_trail.group(0) if m_trail else ""
            if warnings is not None:
                warnings.append(
                    "[%s] 未能定位根元素闭合位置，已降级为仅保留末尾空白（可能无法保留根元素后面的注释与 PI）"
                    % href
                )
    else:
        m_trail = re.search(r"[ \t\r\n]+$", xhtml_text)
        orig_epilogue = m_trail.group(0) if m_trail else ""
        if warnings is not None:
            warnings.append(
                "[%s] 未能定位根元素起始标签，已降级为仅保留末尾空白（可能无法保留根元素前后的注释与 PI）"
                % href
            )

    return root, orig_prologue, orig_root_tag, orig_epilogue


def _extract_xmlns_bindings(open_tag_str):
    bindings = {}
    for m in XMLNS_ATTR_RE.finditer(open_tag_str):
        prefix = m.group(1) or ""
        uri = m.group(2) if m.group(2) is not None else (m.group(3) or "")
        bindings[prefix] = html.unescape(uri)
    return bindings


def serialize_xhtml(root, orig_prologue, orig_root_tag="", orig_epilogue="", href="", warnings=None):
    """
    序列化 XHTML：
    - 仅对 XHTML 命名空间内的空非自闭合元素补空文本，避免改动 SVG 等异构子元素；
    - 完整保留根元素前面的注释/PI（orig_prologue）、原始根标签（仅当命名空间前缀与 URI 均完全匹配时）
      以及根元素后面的注释/PI 与原始尾部空白（orig_epilogue）。
    """
    for el in root.iter():
        if not isinstance(el.tag, str):
            continue
        if get_ns(el) not in (None, XHTML_NS):
            continue
        lname = local_name(el.tag).lower()
        if lname not in VOID_TAGS and len(el) == 0 and el.text is None:
            el.text = ""

    body_str = etree.tostring(root, encoding="unicode", method="xml")
    if orig_root_tag:
        ser_span = _find_root_open_tag_span(body_str)
        restored = False
        if ser_span is not None:
            ser_tag = body_str[ser_span[0] : ser_span[1]]
            if not ser_tag.rstrip().endswith("/>"):
                # 同时比对命名空间前缀与对应 URI，防止未绑定前缀或同名不同 URI 被误替换
                ser_bindings = _extract_xmlns_bindings(ser_tag)
                orig_bindings = _extract_xmlns_bindings(orig_root_tag)
                if all(orig_bindings.get(p) == u for p, u in ser_bindings.items()):
                    body_str = body_str[: ser_span[0]] + orig_root_tag + body_str[ser_span[1] :]
                    restored = True
        if not restored and warnings is not None:
            loc = href or "<unknown>"
            warnings.append(
                "[%s] 原始根标签无法安全回填（命名空间前缀/URI 不一致或标签形态变化），已使用序列化后的根标签覆盖"
                % loc
            )
    return orig_prologue + body_str + orig_epilogue


def _validate_serialized_xhtml(xhtml_text, href):
    """写入前对序列化产物执行严格 XML 回检，防止任何意外改动产生不合法 XHTML。"""
    parser = _make_strict_xml_parser()
    try:
        etree.fromstring(xhtml_text.encode("utf-8"), parser=parser)
    except etree.XMLSyntaxError as exc:
        lineno = getattr(exc, "lineno", None)
        raise FatalProcessError(href, lineno, "序列化结果 XML 回检失败：%s" % exc)


def is_noteref_anchor(el):
    if local_name(el.tag).lower() != "a":
        return False
    cls = (el.get("class") or "").split()
    epub_type = el.get(EPUB_TYPE_ATTR) or el.get("epub:type") or ""
    href = el.get("href") or ""
    if not href.startswith("#"):
        return False
    return ("duokan-footnote" in cls) or ("noteref" in epub_type.split())


def is_footnote_sup(el):
    if local_name(el.tag).lower() != "sup":
        return False
    for desc in el.iter():
        if is_noteref_anchor(desc) or local_name(desc.tag).lower() == "img":
            return True
    return False


def is_footnote_aside(el):
    if local_name(el.tag).lower() != "aside":
        return False
    epub_type = el.get(EPUB_TYPE_ATTR) or el.get("epub:type") or ""
    if "footnote" in epub_type.split():
        return True
    for desc in el.iter():
        if local_name(desc.tag).lower() == "ol":
            if "duokan-footnote-content" in (desc.get("class") or "").split():
                return True
    return False


def ruby_to_text(ruby_el):
    """将 <ruby> 元素转换为 '基准字（注音）'，忽略 <rp>，支持多组注音。"""
    out = []
    if ruby_el.text:
        out.append(ruby_el.text)
    for child in ruby_el:
        if not isinstance(child.tag, str):
            if child.tail:
                out.append(child.tail)
            continue
        lname = local_name(child.tag).lower()
        if lname == "rp":
            pass
        elif lname == "rt":
            rt_text = "".join(child.itertext())
            out.append("（%s）" % rt_text)
        elif lname == "ruby":
            out.append(ruby_to_text(child))
        else:
            out.append("".join(child.itertext()))
        if child.tail:
            out.append(child.tail)
    return "".join(out)


def normalize_note_text(raw_text):
    # 设计说明：弹注内容有意采用纯文本（行内样式标签在 token 收集阶段剥离，<ruby> 转为纯文本），
    # 以便同时写入掌阅 zy-footnote 属性与多看 <aside><p>，保证两端内容一致及阅读器兼容性，并非 bug。
    cleaned = re.sub(r"\s*\n+\s*", "", raw_text).strip()
    m = PREFIX_NORM_RE.match(cleaned)
    if m:
        prefix, num, rest = m.group(1), m.group(2) or "", m.group(3)
        return "%s%s：%s" % (prefix, num, rest)
    return "注：%s" % cleaned


def _check_quote_and_sentence_guards(raw_body, href, lineno, warnings):
    """引号/句界守卫：仅输出警告，禁止跳过。"""
    loc = "%s:%s" % (href, lineno) if lineno else href
    snippet = raw_body.strip().replace("\n", " ")[:40]

    unbalanced = []
    for left_q, right_q in QUOTE_PAIRS:
        if raw_body.count(left_q) != raw_body.count(right_q):
            unbalanced.append("%s%s" % (left_q, right_q))
    if raw_body.count('"') % 2 != 0:
        unbalanced.append('""')
    if unbalanced:
        warnings.append(
            "[%s] 引号守卫警告（注释内存在不成对引号 %s，已正常处理请复核）: %s"
            % (loc, "/".join(unbalanced), snippet)
        )

    if DIALOGUE_END_RE.search(raw_body):
        warnings.append(
            "[%s] 句界守卫警告（注释内包含台词句末标点，已正常处理请复核）: %s"
            % (loc, snippet)
        )
    elif len(raw_body) > LONG_NOTE_WARN_LEN and len(SENTENCE_END_RE.findall(raw_body)) >= 2:
        warnings.append(
            "[%s] 句界守卫警告（单条注释较长 %d 字且含多句，已正常处理请复核）: %s"
            % (loc, len(raw_body), snippet)
        )


def _collect_p_tokens(p_el):
    """将 <p> 内部扁平化为 token 列表，同时保留 DOM 节点与行号映射。"""
    tokens = []
    pos = 0

    def add_token(kind, el, text, is_tail=False):
        nonlocal pos
        if not text:
            return
        tokens.append(
            {
                "kind": kind,
                "el": el,
                "is_tail": is_tail,
                "text": text,
                "start": pos,
                "end": pos + len(text),
            }
        )
        pos += len(text)

    def walk(el):
        if el.text:
            add_token("text", el, el.text, is_tail=False)
        for child in el:
            if not isinstance(child.tag, str):
                # 注释、PI 或未展开的 Entity 节点：Entity 作为屏障防止误删，保留 tail
                if isinstance(child, etree._Entity):
                    add_token("barrier", child, BARRIER_CHAR)
                if child.tail:
                    add_token("text", child, child.tail, is_tail=True)
                continue
            lname = local_name(child.tag).lower()
            if lname == "ruby":
                add_token("ruby", child, ruby_to_text(child))
            elif lname == "br":
                add_token("br", child, "\n")
            elif lname == "sup" and is_footnote_sup(child):
                add_token("barrier", child, BARRIER_CHAR)
            elif lname in ("img", "svg"):
                add_token("barrier", child, BARRIER_CHAR)
            else:
                walk(child)
            if child.tail:
                add_token("text", child, child.tail, is_tail=True)

    walk(p_el)
    full_text = "".join(t["text"] for t in tokens)
    return tokens, full_text


def _token_at(tokens, idx):
    for tok in tokens:
        if tok["start"] <= idx < tok["end"]:
            return tok
    return None


def _owner_container(tok):
    if tok is None:
        return None
    if tok["kind"] == "text" and tok["is_tail"]:
        return tok["el"].getparent()
    return tok["el"]


def _token_lineno(tok, fallback_el):
    if tok is not None:
        el = tok["el"]
        if getattr(el, "sourceline", None):
            return el.sourceline
        parent = el.getparent()
        if parent is not None and getattr(parent, "sourceline", None):
            return parent.sourceline
    return getattr(fallback_el, "sourceline", None)


def _find_next_inline_note(tokens, full_text, search_from=0):
    """
    在 full_text 中查找下一个合法的单行行内注释：
    - 禁止在 <ruby> 内部触发注释前缀（防止 ruby 文本中的 '（注：' 吞掉后续正文）；
    - 不跨行；支持多层嵌套与尾部多括号。
    """
    ruby_ranges = [(t["start"], t["end"]) for t in tokens if t["kind"] == "ruby"]

    def ruby_span_containing(idx):
        for rs, re_ in ruby_ranges:
            if rs <= idx < re_:
                return (rs, re_)
        return None

    pos = search_from
    while pos < len(full_text):
        m = TRIGGER_RE.search(full_text, pos)
        if not m:
            return None

        match_start = m.start()
        open_idx = full_text.index("（", match_start)

        # 若开括号位于 <ruby> 内部，跳过整个 <ruby> 区间，绝不触发
        rspan = ruby_span_containing(open_idx)
        if rspan is not None:
            pos = rspan[1]
            continue

        # 若前导空白意外落入前一个 <ruby> 内部，将 match_start 收缩到 <ruby> 之后
        rspan_start = ruby_span_containing(match_start)
        if rspan_start is not None:
            match_start = max(match_start, rspan_start[1])

        # 禁止前导空白跨越 DOM 容器边界（避免吞入前一个 <a>/<em>/<span> 末尾空格导致误插标签内）
        open_tok = _token_at(tokens, open_idx)
        open_owner = _owner_container(open_tok)
        while match_start < open_idx:
            ms_tok = _token_at(tokens, match_start)
            if _owner_container(ms_tok) is open_owner:
                break
            match_start = ms_tok["end"] if ms_tok is not None else open_idx

        body_start = m.end()

        depth = 1
        i = body_start
        hit_barrier = False
        hit_newline = False
        close_idx = -1

        while i < len(full_text):
            ch = full_text[i]
            if ch == BARRIER_CHAR:
                hit_barrier = True
                break
            if ch in ("\n", "\r"):
                hit_newline = True
                break
            if ruby_span_containing(i) is None:
                if ch == "（":
                    depth += 1
                elif ch == "）":
                    depth -= 1
                    if depth == 0:
                        close_idx = i
                        break
            i += 1

        if hit_barrier:
            pos = open_idx + 1
            continue

        if close_idx == -1:
            snippet = (
                full_text[open_idx : min(len(full_text), open_idx + 40)]
                .replace(BARRIER_CHAR, "")
                .replace("\n", " ")
            )
            reason = "跨行或未闭合" if hit_newline else "未闭合"
            return ("unclosed", open_idx, snippet, reason)

        # 仅吞掉同一容器、同一行闭括号后的水平空白（且不进入后续 <ruby> 或跨出容器）
        close_tok = _token_at(tokens, close_idx)
        close_owner = _owner_container(close_tok)
        match_end = close_idx + 1
        while (
            match_end < len(full_text)
            and full_text[match_end] in " \t\u3000"
            and ruby_span_containing(match_end) is None
            and _owner_container(_token_at(tokens, match_end)) is close_owner
        ):
            match_end += 1

        body_text = full_text[body_start:close_idx]
        if not body_text.strip():
            pos = match_end
            continue

        return ("match", match_start, match_end, open_idx, body_start, close_idx)

    return None


def _validate_note_dom_safety(p_el, tokens, open_idx, close_idx, full_text, href):
    """
    严格校验注释边界 DOM 安全性：
    1. 不对称行内标签（开括号与闭括号所属容器不同）-> 直接报错退出；
    2. 注释位于超链接 <a> 内部（会导致非法嵌套 <a>）-> 直接报错退出。
    """
    open_tok = _token_at(tokens, open_idx)
    close_tok = _token_at(tokens, close_idx)
    start_owner = _owner_container(open_tok)
    end_owner = _owner_container(close_tok)
    lineno = _token_lineno(open_tok, p_el) or _token_lineno(close_tok, p_el)
    snippet = full_text[open_idx : min(len(full_text), close_idx + 1)].replace("\n", " ")[:50]

    if start_owner is not end_owner:
        start_tag = local_name(start_owner.tag) if start_owner is not None else "?"
        end_tag = local_name(end_owner.tag) if end_owner is not None else "?"
        raise FatalProcessError(
            href,
            lineno,
            "检测到不对称的行内标签（注释起点在 <%s>，终点在 <%s>）：%s"
            % (start_tag, end_tag, snippet),
        )

    # 检查注释是否位于超链接 <a> 内部
    cur = start_owner
    while cur is not None:
        if isinstance(cur.tag, str) and local_name(cur.tag).lower() == "a":
            raise FatalProcessError(
                href,
                lineno,
                "注释位于超链接 <a> 内部，继续处理会产生非法嵌套 <a>，请先手动处理：%s"
                % snippet,
            )
        cur = cur.getparent()

    return lineno


def _remove_element_keep_tail(el):
    parent = el.getparent()
    if parent is None:
        return
    tail = el.tail or ""
    idx = list(parent).index(el)
    if tail:
        if idx > 0:
            prev = parent[idx - 1]
            prev.tail = (prev.tail or "") + tail
        else:
            parent.text = (parent.text or "") + tail
    parent.remove(el)


def _prune_empty_inline_elements(p_el, protected_els, candidate_els):
    """仅清理本次抽离注释过程中被清空的纯样式行内标签，绝不删除无关锚点或带 id/name/href 的元素。"""
    changed = True
    while changed:
        changed = False
        for el in list(p_el.iterdescendants()):
            if el not in candidate_els or el in protected_els:
                continue
            if not isinstance(el.tag, str):
                continue
            lname = local_name(el.tag).lower()
            if lname in VOID_TAGS or lname in MEDIA_OR_BREAK_TAGS or lname == "sup":
                continue
            if lname == "a":
                # 注释正文内原本包含的超链接在文本抽离后若变空，且无 id/name/xml:id 锚点，一并清理避免残留空 <a>
                if (
                    is_noteref_anchor(el)
                    or el.get("id")
                    or el.get("name")
                    or el.get(XML_ID_ATTR)
                ):
                    continue
            elif _has_anchor_attr(el):
                continue
            if len(el) == 0 and not (el.text or ""):
                _remove_element_keep_tail(el)
                changed = True


def _extract_and_replace_range(p_el, tokens, match_start, match_end, new_sup_el):
    """在 <p> 的 DOM 树上删除 [match_start, match_end) 并在原位插入 new_sup_el。"""
    anchor_token = _token_at(tokens, match_start)
    if anchor_token is None:
        return False

    els_to_remove = []
    touched_els = set()
    insert_parent = None
    insert_index = None
    after_text_for_sup = ""

    def mark_touched(el):
        cur = el
        while cur is not None and cur is not p_el:
            touched_els.add(cur)
            cur = cur.getparent()

    for tok in tokens:
        ts, te = tok["start"], tok["end"]
        if te <= match_start or ts >= match_end:
            continue

        kind = tok["kind"]
        if kind in ("ruby", "br"):
            els_to_remove.append(tok["el"])
            mark_touched(tok["el"].getparent())
        elif kind == "text":
            el = tok["el"]
            is_tail = tok["is_tail"]
            old_text = (el.tail if is_tail else el.text) or ""

            del_start = max(0, match_start - ts)
            del_end = min(len(old_text), match_end - ts)

            if not is_tail:
                mark_touched(el)
            else:
                mark_touched(el.getparent())

            if tok is anchor_token:
                before = old_text[:del_start]
                after = old_text[del_end:]
                if is_tail:
                    el.tail = before
                    insert_parent = el.getparent()
                    insert_index = list(insert_parent).index(el) + 1
                    after_text_for_sup = after
                else:
                    el.text = before
                    insert_parent = el
                    insert_index = 0
                    after_text_for_sup = after
            else:
                new_text = old_text[:del_start] + old_text[del_end:]
                if is_tail:
                    el.tail = new_text
                else:
                    el.text = new_text

    if insert_parent is None:
        el = anchor_token["el"]
        insert_parent = el.getparent()
        insert_index = list(insert_parent).index(el)

    new_sup_el.tail = after_text_for_sup
    insert_parent.insert(insert_index, new_sup_el)

    for el in els_to_remove:
        if el.getparent() is not None:
            _remove_element_keep_tail(el)

    # 若 new_sup_el 位于因抽离注释而变空的无锚点 <span> 内部，提升到外层并移除空 <span>
    cur_parent = new_sup_el.getparent()
    while cur_parent is not None and cur_parent is not p_el:
        lname = local_name(cur_parent.tag).lower()
        if (
            lname == "span"
            and cur_parent in touched_els
            and not _has_anchor_attr(cur_parent)
            and len(cur_parent) == 1
            and not (cur_parent.text or "").strip()
            and not (new_sup_el.tail or "").strip()
        ):
            grandparent = cur_parent.getparent()
            if grandparent is None:
                break
            g_idx = list(grandparent).index(cur_parent)
            span_tail = (cur_parent.tail or "").lstrip(" \t\u3000")
            cur_parent.remove(new_sup_el)
            new_sup_el.tail = span_tail
            grandparent.insert(g_idx, new_sup_el)
            grandparent.remove(cur_parent)
            cur_parent = grandparent
        else:
            break

    _prune_empty_inline_elements(p_el, protected_els={new_sup_el}, candidate_els=touched_els)
    return True


def build_noteref_sup(ns, note_id, ref_id, img_src, note_text):
    """
    构造行内 <sup> 弹注引用节点（结构与原正则完全一致）。
    注：弹注内容（zy-footnote 与对应 <aside>）均有意采用纯文本，以兼顾双阅读器兼容与一致性，并非 bug。
    """
    sup = etree.Element(make_tag("sup", ns))
    a = etree.SubElement(
        sup,
        make_tag("a", ns),
        attrib={
            "class": "duokan-footnote",
            EPUB_TYPE_ATTR: "noteref",
            "href": "#%s" % note_id,
            "id": ref_id,
        },
    )
    etree.SubElement(
        a,
        make_tag("img", ns),
        attrib={
            "alt": "note",
            "class": "zhangyue-footnote",
            "src": img_src,
            "zy-footnote": note_text,
        },
    )
    return sup


def build_footnote_aside(ns, note_id, ref_id, value_str, note_text):
    """
    构造 <aside> 弹注主体节点（保留双 id 与与旧版一致的缩进排版）。
    注：弹注正文 <p> 有意写入纯文本 note_text（与 zy-footnote 属性保持一致），不保留原注释内行内标签，并非 bug。
    """
    aside = etree.Element(
        make_tag("aside", ns),
        attrib={
            EPUB_TYPE_ATTR: "footnote",
            "id": note_id,
        },
    )
    aside.text = "\n  "

    a = etree.SubElement(aside, make_tag("a", ns), attrib={"href": "#%s" % ref_id})
    a.text = "\n  "
    a.tail = "\n "

    ol = etree.SubElement(
        a, make_tag("ol", ns), attrib={"class": "duokan-footnote-content"}
    )
    ol.text = "\n   "
    ol.tail = "\n  "

    li = etree.SubElement(
        ol,
        make_tag("li", ns),
        attrib={
            "class": "duokan-footnote-item",
            "id": note_id,
            "value": value_str,
        },
    )
    li.tail = "\n  "

    p = etree.SubElement(li, make_tag("p", ns))
    p.text = note_text

    return aside


def _is_standalone_note_p(p_el):
    """
    严格判断 <p> 在提取注释后是否仅含新 <sup> 及纯空白：
    - 若 <p> 自身带有锚点属性（id/xml:id/epub:type 等）或包含注释/PI/实体节点，不合并，避免破坏非注释结构；
    - 保留任何非空白标点（如 ……、——、★），绝不把标点当成无意义内容丢弃；
    - 有意不合并被 <em>/<i>/<b> 等行内样式标签包裹的独立注释段（如 <p><em>（注：...）</em></p>）：
      此类段落按预期保留原样式结构并正常生成弹注，不向上一段落合并。
    """
    if _has_anchor_attr(p_el):
        return False
    has_sup = False
    if p_el.text and not WHITESPACE_ONLY_RE.match(p_el.text):
        return False
    for child in p_el:
        if not isinstance(child.tag, str):
            # 注释、PI、实体节点均不迁移或删除，避免误改非注释内容
            return False
        lname = local_name(child.tag).lower()
        if lname == "sup" and is_footnote_sup(child):
            has_sup = True
        elif lname in MEDIA_OR_BREAK_TAGS or _has_anchor_attr(child):
            return False
        else:
            inner_text = "".join(child.itertext())
            if not WHITESPACE_ONLY_RE.match(inner_text):
                return False
            for desc in child.iterdescendants():
                if not isinstance(desc.tag, str):
                    return False
                dlname = local_name(desc.tag).lower()
                if dlname in MEDIA_OR_BREAK_TAGS or _has_anchor_attr(desc):
                    return False
                if dlname == "sup" and is_footnote_sup(desc):
                    has_sup = True
        if child.tail and not WHITESPACE_ONLY_RE.match(child.tail):
            return False
    return has_sup


def _find_prev_target_p(p_el):
    """查找可安全合并的前一个兄弟 <p>（支持前一个兄弟已被 <note> 包裹）。"""
    parent = p_el.getparent()
    if parent is None:
        return None
    idx = list(parent).index(p_el)
    if idx == 0:
        return None
    prev = parent[idx - 1]
    if not isinstance(prev.tag, str):
        return None
    lname = local_name(prev.tag).lower()
    if lname == "p":
        return prev
    if lname == "note":
        target = None
        for child in prev:
            if local_name(child.tag).lower() == "p":
                target = child
        return target
    return None


def _merge_standalone_p(p_el, target_p):
    """将纯空白+弹注的独立注释段安全并入 target_p 末尾，同时完整保留 p_el.tail。"""
    for child in list(p_el):
        p_el.remove(child)
        if child.tail and WHITESPACE_ONLY_RE.match(child.tail):
            child.tail = ""
        target_p.append(child)

    parent = p_el.getparent()
    if parent is not None:
        tail = p_el.tail or ""
        if tail:
            idx = list(parent).index(p_el)
            if idx > 0:
                prev = parent[idx - 1]
                prev_tail = prev.tail or ""
                if WHITESPACE_ONLY_RE.match(prev_tail) and WHITESPACE_ONLY_RE.match(tail):
                    prev.tail = tail
                else:
                    prev.tail = prev_tail + tail
            else:
                parent.text = (parent.text or "") + tail
        parent.remove(p_el)


def _get_preceding_context(parent, siblings, idx):
    """
    按实际文档顺序向前累积可见文本片段，并记录仅隔格式空白的紧邻前置元素。
    遇到纯格式空白不会提前终止，而是继续向前检查相邻节点。
    """
    immediate_prev_el = None
    chunks = []
    non_ws_len = 0

    for j in range(idx - 1, -1, -1):
        tail = siblings[j].tail or ""
        if tail:
            chunks.append(tail)
            non_ws_len += len(tail.strip())
            if non_ws_len >= 32:
                break

        sib = siblings[j]
        if isinstance(sib.tag, str):
            if immediate_prev_el is None and non_ws_len == 0:
                immediate_prev_el = sib
            inner = "".join(sib.itertext())
            if inner:
                chunks.append(inner)
                non_ws_len += len(inner.strip())
                if non_ws_len >= 32:
                    break

    if non_ws_len < 32 and parent.text:
        chunks.append(parent.text)

    chunks.reverse()
    return "".join(chunks), immediate_prev_el


def _get_following_text(siblings, idx):
    """
    按实际文档顺序向后累积可见文本片段，穿透格式空白继续检查后续相邻节点。
    """
    chunks = []
    non_ws_len = 0

    tail = siblings[idx].tail or ""
    if tail:
        chunks.append(tail)
        non_ws_len += len(tail.strip())

    for j in range(idx + 1, len(siblings)):
        if non_ws_len >= 32:
            break
        sib = siblings[j]
        if isinstance(sib.tag, str):
            inner = "".join(sib.itertext())
            if inner:
                chunks.append(inner)
                non_ws_len += len(inner.strip())
        t = sib.tail or ""
        if t:
            chunks.append(t)
            non_ws_len += len(t.strip())

    return "".join(chunks)


def _is_math_or_scientific_sup(parent, siblings, sup_idx, plain_text):
    """
    全面识别数学、物理、化学与单位上标，防止误合并删除：
    - 紧跟 <sub>（如 x<sub>1</sub><sup>2</sup>、H<sub>2</sub><sup>+</sup>）
    - 后接数学运算符（如 x<sup>2</sup> + y<sup>2</sup> = 1、z<sup>*</sup> = ...）
    - 纯数字上标前接数字/字母/希腊字母/闭括号/单位字/<i>/<var>（如 <i>x</i><sup>2</sup>、(a+b)<sup>2</sup>、π<sup>2</sup>、米<sup>2</sup>）
    - 同位素记法（如 <sup>14</sup>C、<sup>235</sup>U）
    - 复共轭/伴随算符（如 <i>z</i><sup>*</sup>、A<sup>†</sup>）
    """
    prev_raw, immediate_prev_el = _get_preceding_context(parent, siblings, sup_idx)
    next_raw = _get_following_text(siblings, sup_idx)
    prev_text = prev_raw.rstrip()
    next_text = next_raw.lstrip()
    stripped = plain_text.strip()

    # 1. 紧邻 <sub> 之后的上标一律视为数学/化学记号
    if immediate_prev_el is not None and local_name(immediate_prev_el.tag).lower() == "sub":
        return True

    # 2. 紧跟数学运算符（+ - × ÷ = < > · / 等）
    if MATH_OP_AFTER_RE.match(next_text):
        return True

    # 3. 纯数字上标的数学/单位/同位素保护
    if re.match(r"^[-+−]?\d+$", stripped):
        if MATH_BASE_RE.search(prev_text):
            return True
        if (
            immediate_prev_el is not None
            and local_name(immediate_prev_el.tag).lower() in MATH_VAR_TAG_NAMES
        ):
            return True
        # 同位素记法：<sup>14</sup>C、<sup>235</sup>U（前面不是字母/数字）
        if ISOTOPE_AFTER_RE.match(next_text) and not re.search(r"[A-Za-z0-9]$", prev_text):
            return True

    # 4. 复共轭/伴随算符：<i>z</i><sup>*</sup>、A<sup>†</sup>
    if stripped in ("*", "†", "‡"):
        if (
            immediate_prev_el is not None
            and local_name(immediate_prev_el.tag).lower() in MATH_VAR_TAG_NAMES
            and re.search(r"[A-Za-z\u0370-\u03ff]$", prev_text)
        ):
            return True
        if MATH_SINGLE_VAR_RE.search(prev_text):
            return True

    return False


def _check_and_merge_plain_sup(p_el, new_sup_el, href, check_logs):
    """
    严格收窄版上标冲突检测：
    仅当普通 <sup> 的文本明确符合注释标记特征（NOTE_SUP_RE）、不含锚点/媒体且非数学/科学/单位上标时，
    才合并并标记 <sup type="check">。
    """
    parent = new_sup_el.getparent()
    if parent is None:
        return

    siblings = list(parent)
    new_idx = siblings.index(new_sup_el)

    candidate_idx = None
    for i in range(new_idx - 1, -1, -1):
        sib = siblings[i]
        # 检查 sib 与后方节点之间的 tail：若出现非空白/非标点正文，立即终止向前查找
        if not ALLOWED_SUP_GAP_RE.match(sib.tail or ""):
            break

        if not isinstance(sib.tag, str):
            if isinstance(sib, etree._Entity):
                break
            continue

        lname = local_name(sib.tag).lower()
        if lname != "sup":
            # 中间出现图片、其他有意义行内元素或非纯空白/标点元素，立即放弃合并
            if lname in MEDIA_OR_BREAK_TAGS or _has_anchor_attr(sib):
                break
            inner = "".join(sib.itertext())
            if not ALLOWED_SUP_GAP_RE.match(inner):
                break
            # 若内部含图片/媒体也终止
            if any(
                isinstance(d.tag, str) and local_name(d.tag).lower() in MEDIA_OR_BREAK_TAGS
                for d in sib.iterdescendants()
            ):
                break
            continue

        if is_footnote_sup(sib):
            break

        # 避免误删带锚点属性或内部含链接/媒体的普通 <sup>
        if _has_anchor_attr(sib) or any(
            isinstance(d.tag, str)
            and (_has_anchor_attr(d) or local_name(d.tag).lower() in MEDIA_OR_BREAK_TAGS)
            for d in sib.iterdescendants()
        ):
            break

        plain_text = "".join(sib.itertext())
        if not NOTE_SUP_RE.match(plain_text):
            # 遇到非注标普通 <sup>（如 2^nd、10^2），中间有实质上标，停止向前跨越
            break

        if _is_math_or_scientific_sup(parent, siblings, i, plain_text):
            break

        candidate_idx = i
        break

    if candidate_idx is None:
        return

    plain_sup = siblings[candidate_idx]
    plain_text = "".join(plain_sup.itertext()).strip()
    lineno = getattr(plain_sup, "sourceline", None) or getattr(p_el, "sourceline", None)

    new_sup_el.set("type", "check")

    orig_new_tail = new_sup_el.tail or ""
    if orig_new_tail:
        prev_before_new = parent[new_idx - 1]
        prev_before_new.tail = (prev_before_new.tail or "") + orig_new_tail

    parent.remove(new_sup_el)
    new_sup_el.tail = plain_sup.tail or ""
    parent.insert(candidate_idx, new_sup_el)
    parent.remove(plain_sup)

    loc = "%s:%s" % (href, lineno) if lineno else href
    check_logs.append('[%s] 合并原有注标 <sup>%s</sup> 并标记 type="check"' % (loc, plain_text))


def _ensure_wrapped_in_note_and_insert_asides(p_el, ns, new_asides_by_note_id):
    if not new_asides_by_note_id:
        return

    parent = p_el.getparent()
    if parent is None:
        return

    if local_name(parent.tag).lower() == "note":
        note_el = parent
        if not (p_el.tail or "").strip():
            p_el.tail = "\n "
    else:
        p_idx = list(parent).index(p_el)
        p_tail = p_el.tail
        note_el = etree.Element(make_tag("note", ns))
        note_el.tail = p_tail if p_tail is not None else "\n"
        parent.remove(p_el)
        p_el.tail = "\n "
        note_el.append(p_el)
        parent.insert(p_idx, note_el)

    ordered_note_ids = []
    for desc in note_el.iterdescendants():
        if is_noteref_anchor(desc):
            nid = (desc.get("href") or "").lstrip("#")
            if nid:
                ordered_note_ids.append(nid)

    existing_asides = {}
    for child in list(note_el):
        if is_footnote_aside(child):
            aid = child.get("id") or ""
            existing_asides.setdefault(aid, []).append(child)
            note_el.remove(child)

    all_asides = {}
    for k, v in existing_asides.items():
        all_asides.setdefault(k, []).extend(v)
    for k, aside_el in new_asides_by_note_id.items():
        all_asides.setdefault(k, []).append(aside_el)

    mounted_asides = []
    for nid in ordered_note_ids:
        bucket = all_asides.get(nid)
        if bucket:
            aside_el = bucket.pop(0)
            mounted_asides.append(aside_el)
            note_el.append(aside_el)

    for bucket in all_asides.values():
        for aside_el in bucket:
            mounted_asides.append(aside_el)
            note_el.append(aside_el)

    # 多个 <aside> 之间用 "\n " 分隔，最后一个 </aside> 紧贴 </note>
    for idx_a, aside_el in enumerate(mounted_asides):
        if idx_a < len(mounted_asides) - 1:
            aside_el.tail = "\n "
        else:
            aside_el.tail = None


def process_xhtml_extract(root, href, img_src, tmp_counter, stats, warnings, check_logs):
    """
    阶段 1：仅扫描 <body> 内非 <aside> 下的 <p> 标签，提取单行行内注释并构造临时 ID 弹注。
    不对称行内标签或超链接内嵌套将直接抛出 FatalProcessError 终止处理。
    """
    ns = get_ns(root)
    body = None
    for child in root:
        if local_name(child.tag).lower() == "body":
            body = child
            break
    if body is None:
        return root, False

    modified = False
    target_ps = []
    for el in body.iter():
        if not isinstance(el.tag, str):
            continue
        if local_name(el.tag).lower() != "p":
            continue
        in_aside = False
        cur = el.getparent()
        while cur is not None:
            if local_name(cur.tag).lower() == "aside":
                in_aside = True
                break
            cur = cur.getparent()
        if not in_aside:
            target_ps.append(el)

    p_new_asides = defaultdict(dict)
    p_new_sups = defaultdict(list)
    extracted_ps = []

    for p_el in target_ps:
        if p_el.getparent() is None:
            continue
        search_from = 0
        last_inserted_sup = None
        new_sups_in_p = []

        while True:
            tokens, full_text = _collect_p_tokens(p_el)
            if last_inserted_sup is not None:
                for tok in tokens:
                    if tok["kind"] == "barrier" and tok["el"] is last_inserted_sup:
                        search_from = tok["end"]
                        break
                else:
                    search_from = 0
                last_inserted_sup = None
            res = _find_next_inline_note(tokens, full_text, search_from=search_from)
            if res is None:
                break
            if res[0] == "unclosed":
                _, open_idx, snippet, reason = res
                open_tok = _token_at(tokens, open_idx)
                lineno = _token_lineno(open_tok, p_el)
                loc = "%s:%s" % (href, lineno) if lineno else href
                warnings.append("[%s] 注释括号%s（已跳过）: %s..." % (loc, reason, snippet))
                search_from = open_idx + 1
                continue

            _, match_start, match_end, open_idx, body_start, close_idx = res

            # 校验行内标签对称性及是否位于 <a> 内部（违规直接报错退出）
            note_lineno = _validate_note_dom_safety(
                p_el, tokens, open_idx, close_idx, full_text, href
            )

            raw_body = full_text[body_start:close_idx]
            # 引号/句界守卫：仅输出警告，禁止跳过
            _check_quote_and_sentence_guards(raw_body, href, note_lineno, warnings)

            # 弹注内容有意采用纯文本（剥离注释内行内标签并将 <ruby> 转为纯文本），并非 bug
            raw_with_prefix = full_text[open_idx + 1 : close_idx]
            note_text = normalize_note_text(raw_with_prefix)

            tmp_counter[0] += 1
            tmp_id = "__new_note_%d__" % tmp_counter[0]
            tmp_ref = "__new_ref_%d__" % tmp_counter[0]

            sup_el = build_noteref_sup(ns, tmp_id, tmp_ref, img_src, note_text)
            aside_el = build_footnote_aside(ns, tmp_id, tmp_ref, str(tmp_counter[0]), note_text)

            ok = _extract_and_replace_range(p_el, tokens, match_start, match_end, sup_el)
            if not ok:
                loc = "%s:%s" % (href, note_lineno) if note_lineno else href
                snippet = full_text[open_idx : min(len(full_text), close_idx + 1)].replace("\n", " ")[:40]
                warnings.append("[%s] 未能定位注释替换锚点，已跳过该条注释: %s" % (loc, snippet))
                search_from = match_end
                continue

            modified = True
            stats["extracted"] += 1
            p_new_asides[p_el][tmp_id] = aside_el
            new_sups_in_p.append(sup_el)
            last_inserted_sup = sup_el

        if new_sups_in_p:
            for sup_el in new_sups_in_p:
                _check_and_merge_plain_sup(p_el, sup_el, href, check_logs)
            p_new_sups[p_el].extend(new_sups_in_p)
            extracted_ps.append(p_el)

    final_ps_to_wrap = []
    for p_el in extracted_ps:
        if p_el.getparent() is None:
            continue
        if _is_standalone_note_p(p_el):
            prev_p = _find_prev_target_p(p_el)
            if prev_p is not None:
                _merge_standalone_p(p_el, prev_p)
                moved_sups = p_new_sups.pop(p_el, [])
                for sup_el in moved_sups:
                    _check_and_merge_plain_sup(prev_p, sup_el, href, check_logs)
                p_new_sups[prev_p].extend(moved_sups)
                p_new_asides[prev_p].update(p_new_asides.pop(p_el, {}))
                if prev_p not in final_ps_to_wrap:
                    final_ps_to_wrap.append(prev_p)
                stats["merged_standalone"] += 1
                continue
        if p_el not in final_ps_to_wrap:
            final_ps_to_wrap.append(p_el)

    for p_el in final_ps_to_wrap:
        if p_el.getparent() is not None and p_new_asides.get(p_el):
            _ensure_wrapped_in_note_and_insert_asides(p_el, ns, p_new_asides[p_el])

    return root, modified


def _find_footnote_li(aside_el):
    for desc in aside_el.iterdescendants():
        if local_name(desc.tag).lower() == "li":
            cls = (desc.get("class") or "").split()
            if "duokan-footnote-item" in cls or desc.get("value") is not None:
                return desc
    return None


def renumber_xhtml(root, href, global_counter, warnings):
    """
    阶段 2：按阅读顺序对全书全部脚注（新+旧）连续重新编号。
    - 检测到重复引用同一注释编号、重复 noteref id、重复 <aside> id 或孤立 <aside> 时直接报错退出；
    - 两阶段快照更新并检查非注释元素保留 ID，避免重新编号导致任何 ID 冲突；
    - 原样保留 <aside id="noteN"> 与 <li id="noteN" value="N"> 两个相同 id。
    """
    body = None
    for child in root:
        if local_name(child.tag).lower() == "body":
            body = child
            break
    if body is None:
        return False

    noterefs = []
    for el in body.iter():
        if isinstance(el.tag, str) and is_noteref_anchor(el):
            noterefs.append(el)

    all_asides = []
    for el in body.iter():
        if isinstance(el.tag, str) and is_footnote_aside(el):
            all_asides.append(el)

    if not noterefs and not all_asides:
        return False

    # 1. 严格校验重复 <aside id>
    aside_by_id = {}
    footnote_managed_els = set(noterefs)
    for aside_el in all_asides:
        footnote_managed_els.add(aside_el)
        li_el = _find_footnote_li(aside_el)
        if li_el is not None:
            footnote_managed_els.add(li_el)

        aid = aside_el.get("id") or ""
        if not aid:
            raise FatalProcessError(
                href,
                getattr(aside_el, "sourceline", None),
                "检测到缺少 id 属性的脚注 <aside>，请先修正。",
            )
        if aid in aside_by_id:
            raise FatalProcessError(
                href,
                getattr(aside_el, "sourceline", None),
                '检测到重复的脚注 <aside id="%s">，请先修正。' % aid,
            )
        aside_by_id[aid] = aside_el

    # 2. 严格校验重复引用（多个 noteref 指向同一个 #noteX，或多个 noteref 共享同一 id）
    seen_target_ids = set()
    seen_ref_ids = set()
    pairs = []
    for ref_a in noterefs:
        ref_lineno = getattr(ref_a, "sourceline", None)
        old_note_id = (ref_a.get("href") or "").lstrip("#")
        old_ref_id = ref_a.get("id") or ""

        if not old_note_id:
            raise FatalProcessError(
                href, ref_lineno, "检测到 href 为空的注释引用 <a>，请先修正。"
            )
        if old_note_id in seen_target_ids:
            raise FatalProcessError(
                href,
                ref_lineno,
                "检测到重复引用同一注释编号 #%s，请先修正。" % old_note_id,
            )
        seen_target_ids.add(old_note_id)

        if old_ref_id:
            if old_ref_id in seen_ref_ids:
                raise FatalProcessError(
                    href,
                    ref_lineno,
                    '检测到重复的注释引用 id="%s"，请先修正。' % old_ref_id,
                )
            seen_ref_ids.add(old_ref_id)

        aside_el = aside_by_id.get(old_note_id)
        pairs.append((ref_a, old_note_id, old_ref_id, aside_el))

    # 3. 收集文档中所有非脚注元素的保留 id 与 xml:id，防止重新编号产生冲突
    reserved_ids = {}
    for el in root.iter():
        if not isinstance(el.tag, str):
            continue
        lineno = getattr(el, "sourceline", None)
        if el not in footnote_managed_els:
            for attr_name in ("id", XML_ID_ATTR):
                eid = el.get(attr_name)
                if eid:
                    reserved_ids[eid] = lineno
        else:
            # 即使是脚注元素，若其带有 xml:id 也纳入冲突检查
            xid = el.get(XML_ID_ATTR)
            if xid:
                reserved_ids[xid] = lineno

    # 3.5 严格校验孤立 <aside>（无对应正文引用直接报错退出）
    matched_aside_set = {aside_el for _, _, _, aside_el in pairs if aside_el is not None}
    for aside_el in all_asides:
        if aside_el not in matched_aside_set:
            preview = "".join(aside_el.itertext()).strip().replace("\n", " ")[:30]
            raise FatalProcessError(
                href,
                getattr(aside_el, "sourceline", None),
                '发现孤立的脚注 <aside id="%s">（无对应正文引用），已中止处理：%s'
                % (aside_el.get("id") or "", preview),
            )

    # 4. 两阶段应用新编号（基于快照，避免旧新编号交错覆盖）
    changed = False

    for ref_a, old_note_id, old_ref_id, aside_el in pairs:
        if aside_el is None:
            raise FatalProcessError(
                href,
                getattr(ref_a, "sourceline", None),
                "注释引用 #%s 缺失对应的脚注主体 <aside>，已中止处理。" % old_note_id,
            )

        global_counter[0] += 1
        n = global_counter[0]
        num_str = "%03d" % n
        new_note_id = "note%s" % num_str
        new_ref_id = "note_ref%s" % num_str
        new_href = "#%s" % new_note_id

        if new_note_id in reserved_ids:
            raise FatalProcessError(
                href,
                reserved_ids[new_note_id],
                '重新编号生成的 id="%s" 与现有非注释元素冲突，已中止处理。' % new_note_id,
            )
        if new_ref_id in reserved_ids:
            raise FatalProcessError(
                href,
                reserved_ids[new_ref_id],
                '重新编号生成的 id="%s" 与现有非注释元素冲突，已中止处理。' % new_ref_id,
            )

        if ref_a.get("href") != new_href:
            ref_a.set("href", new_href)
            changed = True
        if ref_a.get("id") != new_ref_id:
            ref_a.set("id", new_ref_id)
            changed = True

        if aside_el.get("id") != new_note_id:
            aside_el.set("id", new_note_id)
            changed = True

        new_back_href = "#%s" % new_ref_id
        backlink_updated = False
        for child in aside_el:
            if local_name(child.tag).lower() == "a" and (child.get("href") or "").startswith("#"):
                if child.get("href") != new_back_href:
                    child.set("href", new_back_href)
                    changed = True
                backlink_updated = True
                break
        if not backlink_updated and old_ref_id:
            old_back_href = "#%s" % old_ref_id
            for desc in aside_el.iterdescendants():
                if local_name(desc.tag).lower() == "a" and desc.get("href") == old_back_href:
                    if desc.get("href") != new_back_href:
                        desc.set("href", new_back_href)
                        changed = True
                    backlink_updated = True
                    break
        if not backlink_updated:
            raise FatalProcessError(
                href,
                getattr(aside_el, "sourceline", None),
                '脚注 <aside id="%s"> 缺失指向正文引用的回链 <a>，已中止处理。' % old_note_id,
            )

        li_el = _find_footnote_li(aside_el)
        if li_el is not None:
            if li_el.get("id") != new_note_id:
                li_el.set("id", new_note_id)
                changed = True
            if li_el.get("value") != num_str:
                li_el.set("value", num_str)
                changed = True

    return changed


def _resolve_note_img_src(xhtml_href, note_img_href):
    if not note_img_href:
        return "../Images/note.png"
    norm_xhtml = posixpath.normpath(xhtml_href.replace("\\", "/"))
    norm_img = posixpath.normpath(note_img_href.replace("\\", "/"))
    base_dir = posixpath.dirname(norm_xhtml)
    if not base_dir or base_dir == ".":
        return norm_img
    return posixpath.relpath(norm_img, base_dir)


def _iter_spine_xhtml(bk):
    """
    仅按 Spine 阅读顺序返回属于 Spine 的 XHTML 文件，跳过非 Spine XHTML，
    避免未入书脊的导航页/模板页参与全书注释编号。
    返回 (spine_files, skipped_non_spine_hrefs)。
    """
    text_map = {}
    text_order = []
    for fid, href in bk.text_iter():
        text_map[fid] = href
        text_order.append(fid)

    if not hasattr(bk, "spine_iter"):
        return [(fid, text_map[fid]) for fid in text_order], []

    seen = set()
    spine_files = []
    for item in bk.spine_iter():
        fid = item[0]
        if fid in text_map and fid not in seen:
            seen.add(fid)
            spine_files.append((fid, text_map[fid]))

    skipped = [text_map[fid] for fid in text_order if fid not in seen]
    return spine_files, skipped


def _read_xhtml_text(bk, fid, href):
    """安全读取并规范化 XHTML 文本，兼容 str/bytes 返回并捕获编码异常。"""
    raw = bk.readfile(fid)
    if raw is None:
        raise FatalProcessError(href, None, "无法读取文件内容（返回为空）。")
    if isinstance(raw, bytes):
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise FatalProcessError(href, None, "文件不是有效的 UTF-8 编码：%s" % exc)
    if not isinstance(raw, str):
        raise FatalProcessError(href, None, "读取到的文件内容类型异常：%s" % type(raw).__name__)
    return raw


# ==================== 结果弹窗（Qt 优先，Tkinter 兜底，失败默认取消保存） ====================

def _try_import_qt():
    """
    优先根据 Sigil 环境变量 SIGIL_QT_RUNTIME_VERSION 选择匹配的 Qt 绑定，
    避免跨主版本加载不兼容的 Qt 运行时；仅在缺少运行时信息时按顺序回退。
    """
    rt_ver = (os.environ.get("SIGIL_QT_RUNTIME_VERSION") or "").strip()
    if rt_ver.startswith("6"):
        candidates = ("PySide6", "PyQt6")
    elif rt_ver.startswith("5"):
        candidates = ("PyQt5", "PySide2")
    else:
        candidates = ("PySide6", "PyQt6", "PyQt5")

    for mod_name in candidates:
        try:
            qtw = __import__("%s.QtWidgets" % mod_name, fromlist=["QtWidgets"])
            return mod_name, qtw
        except ImportError:
            continue
    return None, None


def show_error_dialog(title, error_text):
    """致命错误提示弹窗。"""
    _, qtw = _try_import_qt()
    if qtw is not None:
        try:
            app = qtw.QApplication.instance() or qtw.QApplication([])
            box = qtw.QMessageBox()
            if hasattr(qtw.QMessageBox, "Icon"):
                box.setIcon(qtw.QMessageBox.Icon.Critical)
            else:
                box.setIcon(qtw.QMessageBox.Critical)
            box.setWindowTitle(title)
            box.setText("处理已中止，未修改任何文件。")
            box.setInformativeText(error_text)
            box.exec() if hasattr(box, "exec") else box.exec_()
            return
        except Exception:
            pass

    try:
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(title, "处理已中止，未修改任何文件。\n\n" + error_text)
        root.destroy()
    except Exception:
        pass


def show_confirm_dialog(title, summary_text, detail_text, has_changes):
    """
    处理完成弹窗：展示统计与警告明细，提供「保存」与「取消」按钮。
    返回 True 表示保存，False 表示取消。
    安全原则：若图形界面初始化失败，绝不自动保存，返回 False。
    """
    _, qtw = _try_import_qt()
    if qtw is not None:
        try:
            app = qtw.QApplication.instance() or qtw.QApplication([])
            dlg = qtw.QDialog()
            dlg.setWindowTitle(title)
            dlg.resize(640, 440)

            layout = qtw.QVBoxLayout(dlg)

            lbl = qtw.QLabel(summary_text)
            lbl.setWordWrap(True)
            layout.addWidget(lbl)

            text_box = qtw.QPlainTextEdit()
            text_box.setReadOnly(True)
            text_box.setPlainText(detail_text)
            layout.addWidget(text_box)

            btn_row = qtw.QHBoxLayout()
            btn_row.addStretch(1)

            result = {"save": False}

            if has_changes:
                btn_save = qtw.QPushButton("保存")
                btn_cancel = qtw.QPushButton("取消")
                btn_save.setDefault(True)

                def _on_save():
                    result["save"] = True
                    dlg.accept()

                btn_save.clicked.connect(_on_save)
                btn_cancel.clicked.connect(dlg.reject)
                btn_row.addWidget(btn_save)
                btn_row.addWidget(btn_cancel)
            else:
                btn_close = qtw.QPushButton("确定")
                btn_close.setDefault(True)
                btn_close.clicked.connect(dlg.reject)
                btn_row.addWidget(btn_close)

            layout.addLayout(btn_row)
            dlg.exec() if hasattr(dlg, "exec") else dlg.exec_()
            return result["save"]
        except Exception:
            pass

    try:
        import tkinter as tk
        from tkinter import scrolledtext

        root = tk.Tk()
        root.title(title)
        root.geometry("640x440")
        try:
            root.lift()
            root.focus_force()
        except Exception:
            pass

        result = {"save": False}

        lbl = tk.Label(root, text=summary_text, justify="left", anchor="w", padx=10, pady=8)
        lbl.pack(fill="x")

        txt = scrolledtext.ScrolledText(root, wrap="word", height=16)
        txt.insert("1.0", detail_text)
        txt.configure(state="disabled")
        txt.pack(fill="both", expand=True, padx=10, pady=4)

        btn_frame = tk.Frame(root, pady=8)
        btn_frame.pack(fill="x")

        def _on_save():
            result["save"] = True
            root.destroy()

        def _on_cancel():
            result["save"] = False
            root.destroy()

        if has_changes:
            tk.Button(btn_frame, text="取消", width=10, command=_on_cancel).pack(side="right", padx=10)
            tk.Button(btn_frame, text="保存", width=10, command=_on_save).pack(side="right", padx=4)
        else:
            tk.Button(btn_frame, text="确定", width=10, command=_on_cancel).pack(side="right", padx=10)

        root.protocol("WM_DELETE_WINDOW", _on_cancel)
        root.mainloop()
        return result["save"]
    except Exception as exc:
        print("[错误] 无法显示图形确认弹窗（%s），为安全起见已取消保存，未修改任何文件。" % exc)
        return False


def run(bk, confirm_fn=None, error_fn=None):
    confirm_dialog = confirm_fn if confirm_fn is not None else show_confirm_dialog
    error_dialog = error_fn if error_fn is not None else show_error_dialog

    note_img_href = None
    if hasattr(bk, "image_iter"):
        found_imgs = {}
        for item in bk.image_iter():
            img_href = item[1]
            bname = posixpath.basename(img_href.replace("\\", "/")).lower()
            if bname in NOTE_IMAGE_NAMES and bname not in found_imgs:
                found_imgs[bname] = img_href
        for candidate in NOTE_IMAGE_NAMES:
            if candidate in found_imgs:
                note_img_href = found_imgs[candidate]
                break

    stats = {
        "files_scanned": 0,
        "files_modified": 0,
        "extracted": 0,
        "merged_standalone": 0,
    }
    warnings = []
    check_logs = []
    tmp_counter = [0]
    global_counter = [0]

    pending_writes = []
    spine_files, skipped_non_spine = _iter_spine_xhtml(bk)

    try:
        for fid, href in spine_files:
            stats["files_scanned"] += 1
            raw_xhtml = _read_xhtml_text(bk, fid, href)
            root, orig_prologue, orig_root_tag, orig_epilogue = parse_xhtml_strict(raw_xhtml, href, warnings=warnings)

            img_src = _resolve_note_img_src(href, note_img_href)
            root, ext_changed = process_xhtml_extract(
                root, href, img_src, tmp_counter, stats, warnings, check_logs
            )
            renum_changed = renumber_xhtml(root, href, global_counter, warnings)

            if ext_changed or renum_changed:
                new_xhtml = serialize_xhtml(root, orig_prologue, orig_root_tag, orig_epilogue, href=href, warnings=warnings)
                _validate_serialized_xhtml(new_xhtml, href)
                pending_writes.append((fid, href, new_xhtml))
    except FatalProcessError as exc:
        err_msg = str(exc)
        print("[错误] " + err_msg)
        print("处理已中止，未修改任何文件。")
        error_dialog("NoteProcessor 错误", err_msg)
        return 1
    except Exception as exc:
        err_msg = "发生未预期的内部异常：%s: %s" % (type(exc).__name__, exc)
        print("[错误] " + err_msg)
        traceback.print_exc()
        print("处理已中止，未修改任何文件。")
        error_dialog("NoteProcessor 异常", err_msg)
        return 1

    stats["files_modified"] = len(pending_writes)

    summary_lines = [
        "扫描 Spine XHTML 文件：%d" % stats["files_scanned"],
        "跳过非 Spine XHTML 文件：%d" % len(skipped_non_spine),
        "待写入修改文件：%d" % stats["files_modified"],
        "本次新提取注释：%d" % stats["extracted"],
        "合并独立注释段：%d" % stats["merged_standalone"],
        "全书当前注释总数：%d" % global_counter[0],
    ]
    if not note_img_href:
        summary_lines.append("提示：未在书籍资源中检测到 note.png/webp/jpg，默认使用 ../Images/note.png")
    summary_text = "\n".join(summary_lines)

    detail_parts = []
    if pending_writes:
        detail_parts.append("【待修改文件 (%d)】" % len(pending_writes))
        for _, href, _ in pending_writes:
            detail_parts.append("  • " + href)
    else:
        detail_parts.append("未检测到需要新增或重新编号的注释。")

    if skipped_non_spine:
        detail_parts.append("\n【已跳过非 Spine 文件 (%d)】" % len(skipped_non_spine))
        for href in skipped_non_spine:
            detail_parts.append("  • " + href)

    if check_logs:
        detail_parts.append('\n【需人工复核的 type="check" 项 (%d)】' % len(check_logs))
        for msg in check_logs:
            detail_parts.append("  - " + msg)

    if warnings:
        detail_parts.append("\n【警告信息 (%d)】" % len(warnings))
        for msg in warnings:
            detail_parts.append("  ! " + msg)

    detail_text = "\n".join(detail_parts)

    print("=" * 50)
    print(summary_text)
    print("=" * 50)
    if check_logs or warnings or skipped_non_spine:
        print(detail_text)

    has_changes = len(pending_writes) > 0
    should_save = confirm_dialog("NoteProcessor 处理结果", summary_text, detail_text, has_changes)

    if has_changes and should_save:
        written = 0
        try:
            for fid, href, new_xhtml in pending_writes:
                bk.writefile(fid, new_xhtml)
                written += 1
        except Exception as exc:
            err_msg = "写入文件 %s 失败（已成功写入 %d/%d 个文件）：%s" % (
                href,
                written,
                len(pending_writes),
                exc,
            )
            print("[错误] " + err_msg)
            traceback.print_exc()
            error_dialog("NoteProcessor 写入失败", err_msg)
            return 1
        print("\n[已保存] 共写入 %d 个修改文件。" % written)
    elif has_changes:
        print("\n[已取消] 用户取消保存，未修改任何文件。")

    return 0