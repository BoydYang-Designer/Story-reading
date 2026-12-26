from __future__ import annotations

import ast
from collections import Counter, defaultdict
from datetime import datetime
from html.parser import HTMLParser
import os
from pathlib import Path
import posixpath
import re
import traceback
from urllib.parse import urlparse

# === 安全忽略清單（絕不進入或讀取內容） ===
IGNORE_DIRS = {
    '.git', 'node_modules', '__pycache__', '.venv', 'venv',
    '.vscode', '.idea', 'dist', 'build',
    'audio', '_trash', '1-Tiktok 下載', 'archive',
}
IGNORE_FILES = {
    'scan_project_專案檔案總覽.py', 'scan_code_deps_程式關聯報告.py',
    'project_summary.txt', 'code_deps_report.txt',
    'tailwindcss.exe', '.DS_Store', 'Thumbs.db',
}
SCAN_EXTS = {'.html', '.htm', '.js', '.mjs', '.css', '.py', '.bat', '.command'}
# 僅登記檔名與大小（供交叉比對引用），絕不開啟內容
META_ONLY_EXTS = {'.json', '.exe', '.csv', '.txt', '.md', '.pdf'}

MAX_READ_BYTES = 2 * 1024 * 1024  # 單檔超過 2 MB 不讀取內容（安全護欄）
MAX_LIST_ITEMS = 80               # 單檔函式清單上限，避免報告過長
MAX_CLASS_METHODS = 25

# === 敏感字樣遮罩規則（避免註解中的金鑰或密碼外洩） ===
SECRET_RE = re.compile(
    r'(?i)(api[_\-\s]?key|secret|password|passwd|private[_\-\s]?key|'
    r'access[_\-\s]?token|client[_\-\s]?secret|bearer\s+\S+|'
    r'AIza[0-9A-Za-z\-_]+|sk-[0-9A-Za-z\-_]+|ghp_[0-9A-Za-z]+|'
    r'eyJ[0-9A-Za-z\-_]{15,})'
)
LONG_TOKEN_RE = re.compile(r'[A-Za-z0-9+/=_\-]{32,}')

# === JS / CSS / 通用正則 ===
JS_IMPORT_FROM_RE = re.compile(
    r'''\bimport\s+(?:[\s\w{},*$]+?\s+from\s+)?['"]([^'"\n]+)['"]'''
)
JS_DYN_IMPORT_RE = re.compile(r'''\bimport\s*\(\s*['"]?([^'"\)\n]+)['"]?\s*\)''')
JS_REQUIRE_RE = re.compile(r'''\brequire\s*\(\s*['"]([^'"\n]+)['"]\s*\)''')
QUOTED_STR_RE = re.compile(r'''['"`]([^'"`\n]{1,180})['"`]''')
CSS_IMPORT_RE = re.compile(r'''@import\s+(?:url\(\s*)?['"]?([^'")\s;]+)['"]?''', re.IGNORECASE)
CSS_URL_RE = re.compile(r'''url\(\s*['"]?([^'")\s]+)['"]?\s*\)''', re.IGNORECASE)

JS_FUNC_PATTERNS = [
    re.compile(r'\b(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)\s*\('),
    re.compile(r'\b(?:export\s+(?:default\s+)?)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\([^)\n]*\)|[A-Za-z_$][\w$]*)\s*=>'),
    re.compile(r'\b(?:export\s+(?:default\s+)?)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?function\b'),
    re.compile(r'\b(?:export\s+(?:default\s+)?)?class\s+([A-Za-z_$][\w$]*)\b'),
    re.compile(r'\b(?:window|globalThis)\.([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:function\b|\([^)\n]*\)\s*=>)'),
]
JS_KEYWORDS = {
    'if', 'for', 'while', 'switch', 'catch', 'with', 'function',
    'return', 'typeof', 'delete', 'new', 'async', 'await',
}
LOCAL_FILE_TOKEN_RE = re.compile(
    r'^(?:\./|\.\./|/)?[A-Za-z0-9_\-\u4e00-\u9fff.*]+\.'
    r'(?:json|html?|mjs|cjs|js|css|py|bat|command|exe|csv|txt|md|pdf)$',
    re.IGNORECASE,
)
MEDIA_EXT_RE = re.compile(r'\.(?:mp3|wav|ogg|m4a|jpe?g|png|gif|webp|svg|ico|woff2?|ttf)$', re.IGNORECASE)
BAT_FILE_RE = re.compile(
    r'([A-Za-z0-9_\-\u4e00-\u9fff.]+\.(?:py|bat|command|exe|js|css|json|sh))\b',
    re.IGNORECASE,
)
BAT_TOOL_KEYWORDS = ('python', 'py', 'node', 'npm', 'npx', 'ffmpeg', 'tailwindcss', 'git')


def format_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def cap_list(items: list[str], limit: int = MAX_LIST_ITEMS) -> str:
    if not items:
        return "（無）"
    if len(items) <= limit:
        return ", ".join(items)
    return ", ".join(items[:limit]) + f" ...（另有 {len(items) - limit} 項）"


def sanitize_text(text: str, max_len: int = 180) -> str:
    cleaned = " ".join(text.split())
    if not cleaned:
        return ""
    if SECRET_RE.search(cleaned):
        return "[已略過疑似含敏感資訊的註解]"
    cleaned = LONG_TOKEN_RE.sub("[已遮罩長字串]", cleaned)
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len] + "..."
    return cleaned


def read_text_safe(filepath: Path, is_bat: bool = False) -> tuple[str, str]:
    encodings = ('utf-8-sig', 'cp950', 'utf-8') if is_bat else ('utf-8-sig', 'utf-8', 'cp950')
    for enc in encodings:
        try:
            return filepath.read_text(encoding=enc), enc
        except UnicodeDecodeError:
            continue
    return filepath.read_text(encoding='utf-8', errors='replace'), 'utf-8(replace)'


def dedupe_keep_order(items: list[str]) -> list[str]:
    seen = set()
    out = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def strip_js_comments_safe(code: str) -> str:
    """逐行移除註解，單/雙引號每行重置，避免 JS regex literal 誤吞跨行程式。"""
    out_lines = []
    in_block = False
    in_bt = False
    for line in code.splitlines():
        buf = []
        i = 0
        n = len(line)
        in_sq = False
        in_dq = False
        while i < n:
            ch = line[i]
            nxt = line[i + 1] if i + 1 < n else ''
            if in_block:
                if ch == '*' and nxt == '/':
                    in_block = False
                    buf.append(' ')
                    i += 2
                    continue
                i += 1
                continue
            if in_sq:
                buf.append(ch)
                if ch == '\\' and i + 1 < n:
                    buf.append(nxt)
                    i += 2
                    continue
                if ch == "'":
                    in_sq = False
                i += 1
                continue
            if in_dq:
                buf.append(ch)
                if ch == '\\' and i + 1 < n:
                    buf.append(nxt)
                    i += 2
                    continue
                if ch == '"':
                    in_dq = False
                i += 1
                continue
            if in_bt:
                buf.append(ch)
                if ch == '\\' and i + 1 < n:
                    buf.append(nxt)
                    i += 2
                    continue
                if ch == '`':
                    in_bt = False
                i += 1
                continue
            if ch == '/' and nxt == '/' and (i == 0 or line[i - 1] != ':'):
                break
            if ch == '/' and nxt == '*':
                in_block = True
                buf.append(' ')
                i += 2
                continue
            if ch == "'":
                in_sq = True
            elif ch == '"':
                in_dq = True
            elif ch == '`':
                in_bt = True
            buf.append(ch)
            i += 1
        out_lines.append(''.join(buf))
    return '\n'.join(out_lines)


def extract_cstyle_leading_comment(code: str) -> str:
    lines = []
    in_block = False
    for raw in code.splitlines()[:30]:
        s = raw.strip()
        if not s:
            if lines:
                break
            continue
        if s in ("'use strict';", '"use strict";', "'use strict'", '"use strict"'):
            continue
        if in_block:
            if '*/' in s:
                before = s.split('*/', 1)[0].lstrip('* ').strip()
                if before:
                    lines.append(before)
                in_block = False
                break
            piece = s.lstrip('* ').strip()
            if piece:
                lines.append(piece)
            continue
        if s.startswith('//'):
            lines.append(s[2:].strip())
        elif s.startswith('/*'):
            rest = s[2:]
            if '*/' in rest:
                lines.append(rest.split('*/', 1)[0].lstrip('* ').strip())
                break
            piece = rest.lstrip('* ').strip()
            if piece:
                lines.append(piece)
            in_block = True
        else:
            break
        if len(lines) >= 3:
            break
    return sanitize_text(' / '.join(lines))


def extract_py_leading_comment(code: str) -> str:
    lines = []
    for raw in code.splitlines()[:25]:
        s = raw.strip()
        if not s:
            if lines:
                break
            continue
        if s.startswith('#!') or 'coding:' in s or 'coding=' in s:
            continue
        if s.startswith('#'):
            lines.append(s[1:].strip())
            if len(lines) >= 3:
                break
        else:
            break
    return sanitize_text(' / '.join(lines))


def extract_domain(url: str) -> str | None:
    try:
        if url.startswith('//'):
            url = 'https:' + url
        parsed = urlparse(url)
        if parsed.scheme in ('http', 'https') and parsed.netloc:
            return parsed.netloc.lower()
    except Exception:
        return None
    return None


def classify_ref(
    raw: str,
    current_rel: str,
    known_by_rel_lower: dict[str, str],
    known_by_name_lower: dict[str, list[str]],
) -> tuple[str | None, str | None, bool]:
    """回傳 (本地專案檔案相對路徑或文字提示, 外部網域, 是否提及 audio/ 路徑)"""
    s = raw.strip()
    if not s or s.startswith(('data:', 'mailto:', 'tel:', 'javascript:', '#')):
        return None, None, False
    if s.startswith(('http://', 'https://', '//')):
        return None, extract_domain(s), False

    mentions_audio = bool(re.search(r'(?:^|[/\\])audio(?:[/\\]|$)', s, re.IGNORECASE))
    s_clean = s.split('?', 1)[0].split('#', 1)[0].replace('\\', '/').strip()
    if not s_clean:
        return None, None, mentions_audio
    if any(ch in s_clean for ch in ('<', '>', '{', '}', '$', '\n')):
        if re.search(r'\.(?:json|html?|js|css)\b', s_clean, re.IGNORECASE):
            return f"動態路徑({sanitize_text(s_clean, 60)})", None, mentions_audio
        return None, None, mentions_audio

    if MEDIA_EXT_RE.search(s_clean):
        return None, None, mentions_audio

    base_dir = posixpath.dirname(current_rel)
    resolved = posixpath.normpath(posixpath.join(base_dir, s_clean.lstrip('/')))
    if s_clean.startswith('/'):
        resolved = posixpath.normpath(s_clean.lstrip('/'))

    if resolved.lower() in known_by_rel_lower:
        hit = known_by_rel_lower[resolved.lower()]
        return (None if hit == current_rel else hit), None, mentions_audio

    if s_clean.lower() in known_by_rel_lower:
        hit = known_by_rel_lower[s_clean.lower()]
        return (None if hit == current_rel else hit), None, mentions_audio

    base = posixpath.basename(s_clean).lower()
    if base in known_by_name_lower:
        candidates = known_by_name_lower[base]
        hit = candidates[0] if len(candidates) == 1 else resolved
        return (None if hit == current_rel else hit), None, mentions_audio

    if LOCAL_FILE_TOKEN_RE.match(s_clean):
        if s_clean.lower().startswith('audio/'):
            return None, None, True
        return f"外部或未見檔案({s_clean})", None, mentions_audio

    return None, None, mentions_audio


class HtmlScanner(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.in_title = False
        self.title_parts: list[str] = []
        self.in_script = False
        self.in_style = False
        self.script_buf: list[str] = []
        self.inline_script_lines = 0
        self.inline_style_lines = 0
        self.script_srcs: list[str] = []
        self.css_hrefs: list[str] = []
        self.page_links: list[str] = []
        self.other_refs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or '') for k, v in attrs}
        t = tag.lower()
        if t == 'title':
            self.in_title = True
        elif t == 'script':
            src = attr_map.get('src', '').strip()
            stype = attr_map.get('type', '').strip().lower()
            if src:
                self.script_srcs.append(src)
            elif stype not in ('application/ld+json', 'application/json'):
                self.in_script = True
        elif t == 'link':
            rel = attr_map.get('rel', '').lower()
            href = attr_map.get('href', '').strip()
            if href and any(k in rel for k in ('stylesheet', 'modulepreload', 'preload', 'manifest', 'icon')):
                if 'icon' in rel and MEDIA_EXT_RE.search(href.split('?', 1)[0]):
                    return
                self.css_hrefs.append(href)
        elif t == 'a':
            href = attr_map.get('href', '').strip()
            if href:
                self.page_links.append(href)
        elif t in ('iframe', 'form'):
            target = attr_map.get('src' if t == 'iframe' else 'action', '').strip()
            if target:
                self.other_refs.append(target)
        elif t == 'style':
            self.in_style = True

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == 'title':
            self.in_title = False
        elif t == 'script' and self.in_script:
            self.in_script = False
        elif t == 'style' and self.in_style:
            self.in_style = False

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title_parts.append(data)
        elif self.in_script:
            self.script_buf.append(data)
            self.inline_script_lines += data.count('\n') + (1 if data.strip() else 0)
        elif self.in_style:
            self.inline_style_lines += data.count('\n') + (1 if data.strip() else 0)


def scan_js_code(
    code: str,
    rel_path: str,
    known_by_rel: dict[str, str],
    known_by_name: dict[str, list[str]],
) -> dict:
    clean = strip_js_comments_safe(code)
    imports = []
    local_refs = []
    ext_domains = []
    mentions_audio = False
    dynamic_loader = bool(re.search(
        r'''createElement\s*\(\s*['"]script['"]\s*\)|\bimport\s*\(|\beval\s*\(|\bnew\s+Function\b''',
        clean,
    ))

    for rx in (JS_IMPORT_FROM_RE, JS_DYN_IMPORT_RE, JS_REQUIRE_RE):
        for m in rx.finditer(clean):
            target = m.group(1).strip()
            if '${' in target:
                imports.append(f"動態匯入({sanitize_text(target, 50)})")
                continue
            ref, dom, aud = classify_ref(target, rel_path, known_by_rel, known_by_name)
            mentions_audio = mentions_audio or aud
            if dom:
                ext_domains.append(dom)
            elif ref:
                imports.append(ref)
                if not ref.startswith(('外部或未見檔案(', '動態路徑(')):
                    local_refs.append(ref)
            else:
                imports.append(target)

    for m in QUOTED_STR_RE.finditer(clean):
        val = m.group(1).strip()
        ref, dom, aud = classify_ref(val, rel_path, known_by_rel, known_by_name)
        mentions_audio = mentions_audio or aud
        if dom:
            ext_domains.append(dom)
        elif ref:
            local_refs.append(ref)

    funcs = []
    for rx in JS_FUNC_PATTERNS:
        for m in rx.finditer(clean):
            name = m.group(1)
            if name not in JS_KEYWORDS:
                funcs.append(name)

    return {
        'imports': dedupe_keep_order(imports),
        'local_refs': dedupe_keep_order(local_refs),
        'ext_domains': dedupe_keep_order(ext_domains),
        'funcs': dedupe_keep_order(funcs),
        'mentions_audio': mentions_audio,
        'dynamic_loader': dynamic_loader,
    }


def scan_html(
    rel_path: str,
    code: str,
    known_by_rel: dict[str, str],
    known_by_name: dict[str, list[str]],
) -> dict:
    parser = HtmlScanner()
    try:
        parser.feed(code)
    except Exception:
        pass

    title = sanitize_text(''.join(parser.title_parts), 100)
    js_refs, css_refs, page_refs, other_refs, ext_domains = [], [], [], [], []
    mentions_audio = False

    for src in parser.script_srcs:
        ref, dom, aud = classify_ref(src, rel_path, known_by_rel, known_by_name)
        mentions_audio = mentions_audio or aud
        if dom:
            ext_domains.append(dom)
        elif ref:
            js_refs.append(ref)

    for href in parser.css_hrefs:
        ref, dom, aud = classify_ref(href, rel_path, known_by_rel, known_by_name)
        mentions_audio = mentions_audio or aud
        if dom:
            ext_domains.append(dom)
        elif ref:
            css_refs.append(ref)

    for href in parser.page_links:
        ref, dom, aud = classify_ref(href, rel_path, known_by_rel, known_by_name)
        mentions_audio = mentions_audio or aud
        if dom:
            ext_domains.append(dom)
        elif ref and ref.lower().endswith(('.html', '.htm')):
            page_refs.append(ref)

    for target in parser.other_refs:
        ref, dom, aud = classify_ref(target, rel_path, known_by_rel, known_by_name)
        mentions_audio = mentions_audio or aud
        if dom:
            ext_domains.append(dom)
        elif ref:
            other_refs.append(ref)

    inline_code = '\n'.join(parser.script_buf)
    inline_info = None
    if inline_code.strip():
        inline_info = scan_js_code(inline_code, rel_path, known_by_rel, known_by_name)
        mentions_audio = mentions_audio or inline_info['mentions_audio']
        ext_domains.extend(inline_info['ext_domains'])

    return {
        'title': title,
        'lines': len(code.splitlines()),
        'js_refs': dedupe_keep_order(js_refs),
        'css_refs': dedupe_keep_order(css_refs),
        'page_refs': dedupe_keep_order(page_refs),
        'other_refs': dedupe_keep_order(other_refs),
        'inline_script_lines': parser.inline_script_lines,
        'inline_style_lines': parser.inline_style_lines,
        'inline_refs': inline_info['local_refs'] if inline_info else [],
        'inline_funcs': inline_info['funcs'] if inline_info else [],
        'dynamic_loader': inline_info['dynamic_loader'] if inline_info else False,
        'ext_domains': dedupe_keep_order(ext_domains),
        'mentions_audio': mentions_audio,
    }


def scan_css(
    rel_path: str,
    code: str,
    size_bytes: int,
    known_by_rel: dict[str, str],
    known_by_name: dict[str, list[str]],
) -> dict:
    lines = len(code.splitlines())
    is_minified = (lines <= 5 and size_bytes >= 10 * 1024) or Path(rel_path).name.lower() == 'tailwind.css'
    if is_minified:
        return {
            'lines': lines,
            'is_minified': True,
            'comment': '疑似編譯／壓縮產出 CSS，略過內容細部解析',
            'local_refs': [],
            'ext_domains': [],
        }
    clean = strip_js_comments_safe(code)
    local_refs, ext_domains = [], []
    for rx in (CSS_IMPORT_RE, CSS_URL_RE):
        for m in rx.finditer(clean):
            ref, dom, _ = classify_ref(m.group(1), rel_path, known_by_rel, known_by_name)
            if dom:
                ext_domains.append(dom)
            elif ref:
                local_refs.append(ref)
    return {
        'lines': lines,
        'is_minified': False,
        'comment': extract_cstyle_leading_comment(code),
        'local_refs': dedupe_keep_order(local_refs),
        'ext_domains': dedupe_keep_order(ext_domains),
    }


def scan_py(
    rel_path: str,
    code: str,
    py_stems: dict[str, str],
    known_by_rel: dict[str, str],
    known_by_name: dict[str, list[str]],
) -> dict:
    lines = len(code.splitlines())
    lead_comment = extract_py_leading_comment(code)
    info = {
        'lines': lines,
        'summary': lead_comment,
        'local_imports': [],
        'ext_imports': [],
        'classes': [],
        'funcs': [],
        'file_refs': [],
        'mentions_audio': False,
        'has_main': False,
        'flags': [],
        'parse_error': None,
    }
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        info['parse_error'] = f"SyntaxError: line {exc.lineno}"
        return info

    doc = ast.get_docstring(tree)
    if doc:
        first_line = sanitize_text(doc.splitlines()[0], 180)
        info['summary'] = first_line or lead_comment

    # 收集 docstring 節點 id，避免把說明文字誤認為檔案引用
    doc_ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant):
                if isinstance(node.body[0].value.value, str):
                    doc_ids.add(id(node.body[0].value))

    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            info['funcs'].append(stmt.name)
        elif isinstance(stmt, ast.ClassDef):
            methods = [
                m.name for m in stmt.body
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
            ]
            if len(methods) > MAX_CLASS_METHODS:
                m_str = ", ".join(methods[:MAX_CLASS_METHODS]) + f", +{len(methods) - MAX_CLASS_METHODS}"
            else:
                m_str = ", ".join(methods)
            info['classes'].append(f"{stmt.name}({m_str})" if methods else stmt.name)
        elif isinstance(stmt, ast.If):
            test = stmt.test
            if (
                isinstance(test, ast.Compare)
                and isinstance(test.left, ast.Name)
                and test.left.id == '__name__'
                and any(isinstance(c, ast.Constant) and c.value == '__main__' for c in test.comparators)
            ):
                info['has_main'] = True

    local_imps, ext_imps, file_refs = [], [], []
    flags = set()
    mentions_audio = False

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split('.')[0]
                if top in py_stems and py_stems[top] != rel_path:
                    local_imps.append(py_stems[top])
                else:
                    ext_imps.append(top)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ''
            top = mod.split('.')[0] if mod else ''
            if node.level > 0:
                local_imps.append('.' * node.level + mod)
            elif top and top in py_stems and py_stems[top] != rel_path:
                local_imps.append(py_stems[top])
            elif not top:
                for alias in node.names:
                    if alias.name in py_stems and py_stems[alias.name] != rel_path:
                        local_imps.append(py_stems[alias.name])
            else:
                ext_imps.append(top)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in doc_ids:
            val = node.value.strip()
            if 0 < len(val) <= 180 and '\n' not in val:
                ref, _, aud = classify_ref(val, rel_path, known_by_rel, known_by_name)
                mentions_audio = mentions_audio or aud
                if ref and not ref.startswith('動態路徑('):
                    file_refs.append(ref)
        elif isinstance(node, ast.JoinedStr):
            joined = ''.join(p.value for p in node.values if isinstance(p, ast.Constant) and isinstance(p.value, str))
            if re.search(r'(?:^|[/\\])audio(?:[/\\]|$)', joined, re.IGNORECASE):
                mentions_audio = True
            m = re.search(r'([A-Za-z0-9_\-\u4e00-\u9fff]*)\.(json|html?|js|css|py)\b', joined, re.IGNORECASE)
            if m:
                file_refs.append(f"動態組裝(*{m.group(0)})")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr in ('system', 'popen'):
                flags.add('shell指令')
            elif isinstance(node.func, ast.Name) and node.func.id == '__import__':
                flags.add('動態import')

    ext_imps = dedupe_keep_order(ext_imps)
    ext_lower = {x.lower() for x in ext_imps}
    if any(k in ext_lower for k in ('tkinter', 'customtkinter', 'pyqt5', 'pyqt6', 'pyside6')):
        flags.add('GUI視窗')
    if 'subprocess' in ext_lower:
        flags.add('呼叫外部程式(subprocess)')
    if 'importlib' in ext_lower:
        flags.add('動態import')
    if any(k in ext_lower for k in ('argparse',)):
        flags.add('CLI參數')
    if any(k in ext_lower for k in ('azure', 'openai', 'google', 'requests', 'httpx', 'kokoro', 'edge_tts')):
        flags.add('API/語音/網路模組')
    if any(k in ext_lower for k in ('pydub', 'mutagen', 'wave', 'soundfile', 'scipy', 'numpy')):
        flags.add('音訊處理')
    if any(k in ext_lower for k in ('pandas', 'openpyxl')):
        flags.add('表格處理')
    if info['has_main']:
        flags.add('可獨立執行(__main__)')

    info['local_imports'] = dedupe_keep_order(local_imps)
    info['ext_imports'] = ext_imps
    info['funcs'] = dedupe_keep_order(info['funcs'])
    info['file_refs'] = dedupe_keep_order(file_refs)
    info['mentions_audio'] = mentions_audio
    info['flags'] = sorted(flags)
    return info


def scan_bat_or_cmd(
    rel_path: str,
    code: str,
    known_by_rel: dict[str, str],
    known_by_name: dict[str, list[str]],
) -> dict:
    comments = []
    called_files = []
    tools = []
    for raw in code.splitlines():
        s = raw.strip()
        if not s:
            continue
        low = s.lower()
        if low.startswith(('rem ', '::', '#')) and not low.startswith('#!'):
            if len(comments) < 2:
                comments.append(sanitize_text(re.sub(r'^(?i:rem\s+|::|#\s*)', '', s)))
            continue
        # 嚴格跳過 set 環境變數賦值行，防止秘密外洩
        if low.startswith(('set ', 'export ', '@echo', 'chcp ', 'pause', 'cd ', 'pushd', 'popd')):
            continue
        for m in BAT_FILE_RE.finditer(s):
            ref, _, _ = classify_ref(m.group(1), rel_path, known_by_rel, known_by_name)
            if ref:
                called_files.append(ref)
        for kw in BAT_TOOL_KEYWORDS:
            if re.search(rf'(?:^|\s){re.escape(kw)}(?:\.exe)?(?:\s|$)', low):
                tools.append(kw)
    return {
        'lines': len(code.splitlines()),
        'comment': sanitize_text(' / '.join(comments)),
        'called_files': dedupe_keep_order(called_files),
        'tools': dedupe_keep_order(tools),
    }


def main() -> None:
    root_dir = Path(__file__).resolve().parent
    output_path = root_dir / 'code_deps_report.txt'

    meta_files: list[tuple[str, int, str]] = []
    source_files: list[tuple[str, Path, int, str]] = []
    known_by_rel: dict[str, str] = {}
    known_by_name: dict[str, list[str]] = defaultdict(list)
    py_stems: dict[str, str] = {}
    ext_counter: Counter[str] = Counter()
    skipped_large: list[str] = []

    for cur_root, dirs, files in os.walk(root_dir):
        dirs[:] = sorted([d for d in dirs if d not in IGNORE_DIRS])
        for filename in sorted(files):
            if filename in IGNORE_FILES:
                continue
            fpath = Path(cur_root) / filename
            rel = fpath.relative_to(root_dir).as_posix()
            ext = fpath.suffix.lower()
            try:
                size = fpath.stat().st_size
            except OSError:
                size = 0

            ext_counter[ext or '(無副檔名)'] += 1
            if ext in SCAN_EXTS or ext in META_ONLY_EXTS:
                known_by_rel[rel.lower()] = rel
                known_by_name[filename.lower()].append(rel)
            if ext == '.py':
                py_stems[fpath.stem] = rel
            if ext in SCAN_EXTS:
                if size > MAX_READ_BYTES:
                    skipped_large.append(f"{rel} ({format_size(size)})")
                else:
                    source_files.append((rel, fpath, size, ext))
            elif ext in META_ONLY_EXTS:
                meta_files.append((rel, size, ext))

    html_results: dict[str, dict] = {}
    js_results: dict[str, dict] = {}
    css_results: dict[str, dict] = {}
    py_results: dict[str, dict] = {}
    bat_results: dict[str, dict] = {}
    file_sizes: dict[str, int] = {}

    for rel, fpath, size, ext in source_files:
        file_sizes[rel] = size
        code, enc = read_text_safe(fpath, is_bat=(ext == '.bat'))
        if ext in ('.html', '.htm'):
            html_results[rel] = scan_html(rel, code, known_by_rel, known_by_name)
        elif ext in ('.js', '.mjs'):
            info = scan_js_code(code, rel, known_by_rel, known_by_name)
            info['lines'] = len(code.splitlines())
            info['comment'] = extract_cstyle_leading_comment(code)
            js_results[rel] = info
        elif ext == '.css':
            css_results[rel] = scan_css(rel, code, size, known_by_rel, known_by_name)
        elif ext == '.py':
            py_results[rel] = scan_py(rel, code, py_stems, known_by_rel, known_by_name)
        elif ext in ('.bat', '.command'):
            info = scan_bat_or_cmd(rel, code, known_by_rel, known_by_name)
            info['encoding'] = enc
            bat_results[rel] = info

    # 建立反向引用表（誰引用了誰）
    used_by: dict[str, set[str]] = defaultdict(set)

    def add_use(target: str, src: str) -> None:
        if target in known_by_rel.values():
            used_by[target].add(src)

    for h, info in html_results.items():
        for ref in info['js_refs'] + info['css_refs'] + info['page_refs'] + info['other_refs'] + info['inline_refs']:
            add_use(ref, h)
    for j, info in js_results.items():
        for ref in info['local_refs']:
            add_use(ref, j)
    for c, info in css_results.items():
        for ref in info['local_refs']:
            add_use(ref, c)
    for p, info in py_results.items():
        for ref in info['local_imports'] + info['file_refs']:
            add_use(ref, p)
    for b, info in bat_results.items():
        for ref in info['called_files']:
            add_use(ref, b)

    # 組裝報告
    out: list[str] = []
    out.append("=== TOEIC 專案程式碼關聯與函式掃描報告 ===")
    out.append(f"掃描時間：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    out.append(f"掃描根目錄名稱：{root_dir.name}/")
    out.append(f"已忽略資料夾：{', '.join(sorted(IGNORE_DIRS))}")
    out.append(f"已忽略檔案：{', '.join(sorted(IGNORE_FILES))}")
    out.append(
        f"深度掃描程式檔：{len(source_files)} 個 "
        f"(HTML {len(html_results)}, JS {len(js_results)}, CSS {len(css_results)}, "
        f"PY {len(py_results)}, BAT/CMD {len(bat_results)})"
    )
    if skipped_large:
        out.append(f"超過大小上限未讀取內容：{', '.join(skipped_large)}")
    out.append("")

    # Section 1: 僅登記檔名的非程式資料檔（未開啟內容）
    out.append("=== 一、專案內資料檔／其他檔名清單（僅統計檔名與大小，未讀取內容） ===")
    for rel, size, ext in sorted(meta_files, key=lambda x: (x[2], x[0])):
        out.append(f"  - {rel} ({format_size(size)})")
    out.append("")

    # Section 2: 反向引用與疑似未引用檢查
    out.append("=== 二、跨檔案反向引用總覽（快速抓疑似廢檔） ===")
    dyn_loaders = [h for h, info in html_results.items() if info['dynamic_loader']] + [
        j for j, info in js_results.items() if info['dynamic_loader']
    ]
    if dyn_loaders:
        out.append(f"  [注意] 偵測到動態載入／eval 模式，請勿單憑「未被引用」直接刪檔：{', '.join(dyn_loaders)}")

    out.append("\n[JS 檔被引用狀態]")
    for j in sorted(js_results):
        refs = sorted(used_by.get(j, set()))
        if refs:
            out.append(f"  - {j}  ←  {', '.join(refs)}")
        elif j.lower() == 'tailwind.config.js':
            out.append(f"  - {j}  ←  [Tailwind 編譯設定檔，由 build-css / tailwindcss.exe 使用]")
        else:
            out.append(f"  - {j}  ←  [疑似未被引用／需人工確認]")

    out.append("\n[CSS 檔被引用狀態]")
    for c in sorted(css_results):
        refs = sorted(used_by.get(c, set()))
        tag = ', '.join(refs) if refs else '[疑似未被引用／需人工確認]'
        out.append(f"  - {c}  ←  {tag}")

    out.append("\n[PY 檔被呼叫／import 狀態]")
    for p in sorted(py_results):
        refs = sorted(used_by.get(p, set()))
        tag = ', '.join(refs) if refs else '[無其他程式呼叫（可能是獨立雙擊工具或舊 patch 檔）]'
        out.append(f"  - {p}  ←  {tag}")

    out.append("\n[HTML 頁面被連結狀態]")
    for h in sorted(html_results):
        refs = sorted(used_by.get(h, set()))
        tag = ', '.join(refs) if refs else '[無其他頁面連入（可能是首頁或獨立分頁）]'
        out.append(f"  - {h}  ←  {tag}")
    out.append("")

    # Section 3: HTML 詳情
    out.append("=== 三、HTML 頁面詳情 ===")
    for h in sorted(html_results):
        info = html_results[h]
        out.append(f"\n[{h}] ({format_size(file_sizes[h])}, {info['lines']} 行)")
        if info['title']:
            out.append(f"  Title: {info['title']}")
        out.append(f"  載入 CSS: {cap_list(info['css_refs'], 30)}")
        out.append(f"  載入 JS: {cap_list(info['js_refs'], 30)}")
        if info['page_refs']:
            out.append(f"  連往 HTML: {cap_list(info['page_refs'], 30)}")
        if info['other_refs']:
            out.append(f"  其他本地引用: {cap_list(info['other_refs'], 20)}")
        if info['inline_script_lines'] or info['inline_style_lines']:
            out.append(f"  Inline 區塊: <script> {info['inline_script_lines']} 行 / <style> {info['inline_style_lines']} 行")
        if info['inline_refs']:
            out.append(f"  Inline <script> 引用: {cap_list(info['inline_refs'], 25)}")
        if info['inline_funcs']:
            out.append(f"  Inline 函式: {cap_list(info['inline_funcs'], 30)}")
        if info['ext_domains']:
            out.append(f"  外部網域: {cap_list(info['ext_domains'], 15)}")
        if info['mentions_audio']:
            out.append("  備註: 提及 audio/ 路徑")
    out.append("")

    # Section 4: JS 詳情
    out.append("=== 四、JS 檔案詳情 ===")
    for j in sorted(js_results):
        info = js_results[j]
        out.append(f"\n[{j}] ({format_size(file_sizes[j])}, {info['lines']} 行)")
        if info['comment']:
            out.append(f"  開頭註解: {info['comment']}")
        if info['imports']:
            out.append(f"  import/require: {cap_list(info['imports'], 25)}")
        if info['local_refs']:
            out.append(f"  提及專案檔案: {cap_list(info['local_refs'], 30)}")
        if info['ext_domains']:
            out.append(f"  外部網域: {cap_list(info['ext_domains'], 15)}")
        tags = []
        if info['mentions_audio']:
            tags.append('提及 audio/')
        if info['dynamic_loader']:
            tags.append('含動態載入')
        if tags:
            out.append(f"  標記: {', '.join(tags)}")
        out.append(f"  函式／類別 ({len(info['funcs'])}): {cap_list(info['funcs'])}")
    out.append("")

    # Section 5: CSS 詳情
    out.append("=== 五、CSS 檔案詳情 ===")
    for c in sorted(css_results):
        info = css_results[c]
        out.append(f"\n[{c}] ({format_size(file_sizes[c])}, {info['lines']} 行)")
        if info['comment']:
            out.append(f"  備註: {info['comment']}")
        if info['local_refs']:
            out.append(f"  本地引用: {cap_list(info['local_refs'], 20)}")
        if info['ext_domains']:
            out.append(f"  外部網域: {cap_list(info['ext_domains'], 10)}")
    out.append("")

    # Section 6: Python 詳情
    out.append("=== 六、Python 工具詳情 ===")
    for p in sorted(py_results):
        info = py_results[p]
        out.append(f"\n[{p}] ({format_size(file_sizes[p])}, {info['lines']} 行)")
        if info['parse_error']:
            out.append(f"  警告: {info['parse_error']}")
        if info['summary']:
            out.append(f"  說明／開頭註解: {info['summary']}")
        if info['flags']:
            out.append(f"  特徵: {', '.join(info['flags'])}")
        if info['local_imports']:
            out.append(f"  本地 import: {cap_list(info['local_imports'], 20)}")
        if info['ext_imports']:
            out.append(f"  標準/第三方 import: {cap_list(info['ext_imports'], 30)}")
        if info['file_refs']:
            out.append(f"  提及專案檔案: {cap_list(info['file_refs'], 30)}")
        if info['mentions_audio']:
            out.append("  備註: 提及 audio/ 路徑")
        if info['classes']:
            out.append(f"  類別 ({len(info['classes'])}): {cap_list(info['classes'], 25)}")
        out.append(f"  頂層函式 ({len(info['funcs'])}): {cap_list(info['funcs'])}")
    out.append("")

    # Section 7: BAT / COMMAND 詳情
    out.append("=== 七、批次檔／腳本檔詳情 (.bat / .command) ===")
    for b in sorted(bat_results):
        info = bat_results[b]
        out.append(f"\n[{b}] ({format_size(file_sizes[b])}, {info['lines']} 行, 編碼 {info['encoding']})")
        if info['comment']:
            out.append(f"  說明註解: {info['comment']}")
        if info['tools']:
            out.append(f"  使用工具: {', '.join(info['tools'])}")
        out.append(f"  呼叫檔案: {cap_list(info['called_files'], 25)}")
    out.append("")

    report_text = "\n".join(out)
    output_path.write_text(report_text, encoding='utf-8')
    print(f"[完成] 共掃描 {len(source_files)} 個程式檔，未讀取任何音檔或大型 .json。")
    print(f"[輸出] {output_path} ({format_size(len(report_text.encode('utf-8')))})")


if __name__ == '__main__':
    try:
        main()
    except Exception:
        traceback.print_exc()
    input("\n請按 Enter 鍵關閉視窗...")