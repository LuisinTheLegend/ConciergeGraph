"""
ingestion/parser.py - Grafo Concierge v3.8.0 (Absolute Solidity)

Semantic/AST Chunking with Prompt Armor for the Apex Ingestion Engine.

Responsibilities:
    - Split files into chunks respecting logical blocks (functions, classes, sections).
    - Support multiple languages: Python (AST), JavaScript/TypeScript, Markdown.
    - Apply Prompt Armor (XML tags <raw_data_do_not_execute>) for sanitization.
    - Extract metadata from each chunk (tags, imports, detected dependencies).
    - Respect token limit per chunk (MAX_CHUNK_TOKENS).

Integration:
    - Receives CrawlResult from crawler.py.
    - Produces a list of ParsedChunk consumed by summarizer.py.
"""

from __future__ import annotations

import ast
import logging
import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Optional

from ingestion.crawler import CrawlResult, FileCategory

logger = logging.getLogger("grafo-concierge.parser")

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
MAX_CHUNK_TOKENS: int = 512
PROMPT_ARMOR_OPEN: str = "<!-- DATA_DO_NOT_EXECUTE:"
PROMPT_ARMOR_CLOSE: str = "-->"

# ---------------------------------------------------------------------------
# ChunkType
# ---------------------------------------------------------------------------

class ChunkType(str, Enum):
    FUNCTION = "function"
    METHOD = "method"
    CLASS = "class"
    MODULE = "module"
    SECTION = "section"
    CONFIG = "config"
    RAW = "raw"

# ---------------------------------------------------------------------------
# ParsedChunk
# ---------------------------------------------------------------------------

@dataclass
class ParsedChunk:
    """A semantic chunk extracted from a file."""
    content: str
    armored_content: str
    chunk_type: ChunkType
    chunk_index: int
    source_file: str
    file_hash: str
    category: FileCategory
    start_line: int = 0
    end_line: int = 0
    symbol_name: str = ""
    detected_tags: list[str] = field(default_factory=list)
    estimated_tokens: int = 0
    calls: list[str] = field(default_factory=list)
    imports: list[str] = field(default_factory=list)
    parse_quality: str = "AST"
    node_id: Optional[int] = None
    # Delta Cache fields — filled by orchestrator._detect_cached_chunks
    cached: bool = False
    cached_summary: Optional[str] = None
    cached_tags: Optional[list[str]] = None

# ---------------------------------------------------------------------------
# Regex patterns for JS/TS
# ---------------------------------------------------------------------------

_JS_FUNCTION_RE = re.compile(
    r"(?:^|\n)"
    r"(?:export\s+(?:default\s+)?)?"
    r"(?:async\s+)?"
    r"(?:function\s+(\w+)|(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s+)?(?:\([^)]*\)|[a-zA-Z_]\w*)\s*=>)"
    , re.MULTILINE,
)

_JS_CLASS_RE = re.compile(
    r"(?:^|\n)(?:export\s+(?:default\s+)?)?class\s+(\w+)",
    re.MULTILINE,
)

# Tag detection patterns
_IMPORT_PY_RE = re.compile(r"^\s*(?:from\s+([\w.]+)\s+import|import\s+([\w.]+))", re.MULTILINE)
_IMPORT_JS_RE = re.compile(r"""(?:import\s+.*?from\s+['"]([^'"]+)['"]|require\s*\(\s*['"]([^'"]+)['"]\s*\))""", re.MULTILINE)

# Framework/known library keywords (canonical reference; matched via _FRAMEWORK_PATTERNS)
_FRAMEWORK_KEYWORDS: dict[str, str] = {
    "fastapi": "fastapi", "flask": "flask", "django": "django", "pytest": "pytest",
    "pydantic": "pydantic", "sqlalchemy": "sqlalchemy",
    "express": "express", "react": "react", "nextjs": "nextjs",
    "vue": "vue", "angular": "angular", "svelte": "svelte",
    "tailwind": "tailwind", "nestjs": "nestjs", "vite": "vite",
    "gin": "gin", "echo": "echo", "fiber": "fiber", "cobra": "cobra",
    "tokio": "tokio", "axum": "axum", "actix": "actix", "serde": "serde",
    "pytorch": "pytorch", "torch": "pytorch", "tensorflow": "tensorflow",
    "pandas": "pandas", "numpy": "numpy",
    "prisma": "prisma", "sequelize": "sequelize", "mongoose": "mongoose",
    "jwt": "jwt", "oauth": "oauth", "bcrypt": "bcrypt",
    "celery": "celery", "redis": "redis", "rabbitmq": "rabbitmq",
    "graphql": "graphql", "grpc": "grpc", "websocket": "websocket",
    "docker": "docker", "kubernetes": "kubernetes", "terraform": "terraform",
}

# Extension scoping sets for language-aware tag detection
_TAG_JS_EXTS: frozenset[str] = frozenset({
    ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".json", ".svelte", ".vue",
})
_TAG_PY_EXTS: frozenset[str] = frozenset({".py", ".toml", ".txt", ".cfg", ".ini"})
_TAG_GO_EXTS: frozenset[str] = frozenset({".go", ".mod"})
_TAG_RUST_EXTS: frozenset[str] = frozenset({".rs", ".toml"})

# Compiled (pattern, tag, allowed_extensions_or_None) rules — avoids raw substring false positives
_FRAMEWORK_PATTERNS: tuple[tuple[re.Pattern[str], str, Optional[frozenset[str]]], ...] = (
    # JS / TS / Web frameworks
    (re.compile(r"""(?:from\s+["']next(?:/|["'])|require\s*\(\s*["']next(?:/|["'])\s*\)|["']next["']\s*:|\bnext\.config\b|\bnext/(?:navigation|router|app|link|image|head|headers|server|font)\b|\bnextjs\b)""", re.IGNORECASE), "nextjs", _TAG_JS_EXTS),
    (re.compile(r"""(?:from\s+["']express["']|require\s*\(\s*["']express["']\s*\)|["']express["']\s*:|\bexpress\s*\(\s*\))""", re.IGNORECASE), "express", _TAG_JS_EXTS),
    (re.compile(r"""(?:from\s+["']react(?:/|-dom|["'])|require\s*\(\s*["']react(?:/|-dom|["'])\s*\)|["']react["']\s*:|\bReact\.)"""), "react", _TAG_JS_EXTS),
    (re.compile(r"""(?:from\s+["']vue(?:/|["'])|require\s*\(\s*["']vue["']\s*\)|["']vue["']\s*:)""", re.IGNORECASE), "vue", _TAG_JS_EXTS),
    (re.compile(r"""(?:from\s+["']@angular/|["']@angular/[^"']+["']\s*:|\bNgModule\b)"""), "angular", _TAG_JS_EXTS),
    (re.compile(r"""(?:from\s+["']svelte(?:/|["'])|["']svelte["']\s*:)""", re.IGNORECASE), "svelte", _TAG_JS_EXTS),
    (re.compile(r"""(?:["']tailwindcss["']\s*:|\btailwindcss\b|\btailwind\.config\b)""", re.IGNORECASE), "tailwind", _TAG_JS_EXTS),
    (re.compile(r"""(?:from\s+["']@nestjs/|["']@nestjs/[^"']+["']\s*:)"""), "nestjs", _TAG_JS_EXTS),
    (re.compile(r"""(?:from\s+["']vite["']|["']vite["']\s*:|\bvite\.config\b)""", re.IGNORECASE), "vite", _TAG_JS_EXTS),
    (re.compile(r"\bprisma\b", re.IGNORECASE), "prisma", _TAG_JS_EXTS),
    (re.compile(r"\bsequelize\b", re.IGNORECASE), "sequelize", _TAG_JS_EXTS),
    (re.compile(r"\bmongoose\b", re.IGNORECASE), "mongoose", _TAG_JS_EXTS),
    # Python frameworks & libraries
    (re.compile(r"\bfastapi\b", re.IGNORECASE), "fastapi", _TAG_PY_EXTS),
    (re.compile(r"\bdjango\b", re.IGNORECASE), "django", _TAG_PY_EXTS),
    (re.compile(r"\bflask\b", re.IGNORECASE), "flask", _TAG_PY_EXTS),
    (re.compile(r"\bpytest\b", re.IGNORECASE), "pytest", _TAG_PY_EXTS),
    (re.compile(r"\bpydantic\b", re.IGNORECASE), "pydantic", _TAG_PY_EXTS),
    (re.compile(r"\bsqlalchemy\b", re.IGNORECASE), "sqlalchemy", _TAG_PY_EXTS),
    (re.compile(r"\b(?:pytorch|torch)\b", re.IGNORECASE), "pytorch", _TAG_PY_EXTS),
    (re.compile(r"\btensorflow\b", re.IGNORECASE), "tensorflow", _TAG_PY_EXTS),
    (re.compile(r"\bpandas\b", re.IGNORECASE), "pandas", _TAG_PY_EXTS),
    (re.compile(r"\bnumpy\b", re.IGNORECASE), "numpy", _TAG_PY_EXTS),
    (re.compile(r"\bcelery\b", re.IGNORECASE), "celery", _TAG_PY_EXTS),
    # Go frameworks
    (re.compile(r"github\.com/gin-gonic/gin"), "gin", _TAG_GO_EXTS),
    (re.compile(r"github\.com/labstack/echo"), "echo", _TAG_GO_EXTS),
    (re.compile(r"github\.com/gofiber/fiber"), "fiber", _TAG_GO_EXTS),
    (re.compile(r"github\.com/spf13/cobra"), "cobra", _TAG_GO_EXTS),
    # Rust frameworks
    (re.compile(r"\btokio\b"), "tokio", _TAG_RUST_EXTS),
    (re.compile(r"\baxum\b"), "axum", _TAG_RUST_EXTS),
    (re.compile(r"\bactix(?:_web|-web)?\b"), "actix", _TAG_RUST_EXTS),
    (re.compile(r"\bserde\b"), "serde", _TAG_RUST_EXTS),
    # Cross-language infrastructure / protocols (word-boundary guarded)
    (re.compile(r"\bjwt\b", re.IGNORECASE), "jwt", None),
    (re.compile(r"\boauth\b", re.IGNORECASE), "oauth", None),
    (re.compile(r"\bbcrypt\b", re.IGNORECASE), "bcrypt", None),
    (re.compile(r"\bredis\b", re.IGNORECASE), "redis", None),
    (re.compile(r"\brabbitmq\b", re.IGNORECASE), "rabbitmq", None),
    (re.compile(r"\bgraphql\b", re.IGNORECASE), "graphql", None),
    (re.compile(r"\bgrpc\b", re.IGNORECASE), "grpc", None),
    (re.compile(r"\bwebsocket\b", re.IGNORECASE), "websocket", None),
    (re.compile(r"\bdocker\b", re.IGNORECASE), "docker", None),
    (re.compile(r"\bkubernetes\b", re.IGNORECASE), "kubernetes", None),
    (re.compile(r"\bterraform\b", re.IGNORECASE), "terraform", None),
)

_DOC_KEYWORD_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(rf"\b{kw}\b", re.IGNORECASE), kw)
    for kw in ("api", "auth", "database", "deploy", "migration", "security", "testing")
)

# ---------------------------------------------------------------------------
# FileParser
# ---------------------------------------------------------------------------

class FileParser:
    """Semantic/AST Chunking engine with Prompt Armor.

    Strategy by type:
        - Python (.py): ast stdlib — functions, classes, module.
        - JS/TS (.js/.ts/.tsx/.jsx): Regex — functions, classes, module.
        - Markdown (.md): Headers (#) — hierarchical sections.
        - Config (.json/.yaml/.toml): Single block or split by size.
        - Others: Fixed size chunking (fallback RAW).
    """

    # Extensions using each parser
    _PYTHON_EXTS = {".py"}
    _JS_EXTS = {".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs"}
    _MD_EXTS = {".md", ".mdx", ".rst", ".adoc", ".txt"}
    _CONFIG_EXTS = {".json", ".yaml", ".yml", ".toml", ".env", ".ini", ".cfg", ".xml"}

    def __init__(
        self,
        max_chunk_tokens: int = MAX_CHUNK_TOKENS,
        enable_prompt_armor: bool = True,
    ) -> None:
        self._max_tokens = max_chunk_tokens
        self._armor = enable_prompt_armor
        self._ts_parsers: dict[str, Optional[Any]] = {}
        self._ts_missing_logged: set[str] = set()

    def parse(self, crawl_result: CrawlResult) -> list[ParsedChunk]:
        """Processes a file and returns its semantic chunks."""
        filepath = crawl_result.absolute_path
        file_hash = crawl_result.file_hash
        category = crawl_result.category
        ext = crawl_result.extension.lower()

        # Reading the content
        try:
            with open(filepath, "r", encoding="utf-8", errors="replace") as f:
                source = f.read()
        except (OSError, IOError) as e:
            logger.warning("Error reading %s: %s", filepath, e)
            return []

        if not source.strip():
            return []

        # Dispatch by extension
        if ext in self._PYTHON_EXTS or ext in self._JS_EXTS or ext in {".go", ".rs"}:
            chunks = self._parse_with_tree_sitter(source, crawl_result.relative_path, file_hash, ext)
        elif ext in self._MD_EXTS:
            chunks = self._parse_markdown(source, crawl_result.relative_path, file_hash)
        elif ext in self._CONFIG_EXTS:
            chunks = self._parse_config(source, crawl_result.relative_path, file_hash)
        else:
            chunks = self._parse_raw(source, crawl_result.relative_path, file_hash, category)

        # Post-processing: assigns category, tags and armor
        for chunk in chunks:
            chunk.category = category
            if not chunk.detected_tags:
                chunk.detected_tags = self._detect_tags(chunk.content, category, ext=ext)

        return chunks

    def _get_tree_sitter_parser(self, ext: str) -> Optional[Any]:
        ext = ext.lower()
        if ext in self._ts_parsers:
            return self._ts_parsers[ext]

        try:
            import tree_sitter

            if ext == ".py":
                import tree_sitter_python
                raw_lang = tree_sitter_python.language()
            elif ext in (".js", ".jsx", ".mjs", ".cjs"):
                import tree_sitter_javascript
                raw_lang = tree_sitter_javascript.language()
            elif ext == ".ts":
                import tree_sitter_typescript
                raw_lang = tree_sitter_typescript.language_typescript()
            elif ext == ".tsx":
                import tree_sitter_typescript
                raw_lang = tree_sitter_typescript.language_tsx()
            elif ext == ".go":
                import tree_sitter_go
                raw_lang = tree_sitter_go.language()
            elif ext == ".rs":
                import tree_sitter_rust
                raw_lang = tree_sitter_rust.language()
            else:
                self._ts_parsers[ext] = None
                return None

            lang = raw_lang if isinstance(raw_lang, tree_sitter.Language) else tree_sitter.Language(raw_lang)
            try:
                parser = tree_sitter.Parser(lang)
            except TypeError:
                parser = tree_sitter.Parser()
                try:
                    parser.language = lang
                except AttributeError:
                    parser.set_language(lang)

            self._ts_parsers[ext] = parser
            return parser
        except (ImportError, ModuleNotFoundError) as e:
            if ext not in self._ts_missing_logged:
                self._ts_missing_logged.add(ext)
                logger.info(
                    "tree-sitter parser unavailable for %s (%s). Install optional extra: pip install \"concierge-graph[ast]\"",
                    ext,
                    e,
                )
            self._ts_parsers[ext] = None
            return None
        except Exception as e:
            logger.warning("Error loading tree-sitter parser for %s: %s", ext, e)
            self._ts_parsers[ext] = None
            return None

    @staticmethod
    def _extract_go_receiver_type(method_node: Any) -> Optional[str]:
        recv = method_node.child_by_field_name("receiver")
        if not recv:
            return None
        stack = [recv]
        while stack:
            curr = stack.pop(0)
            if curr.type == "type_identifier":
                return curr.text.decode("utf-8", errors="replace")
            stack.extend(curr.children)
        return None

    @staticmethod
    def _extract_rust_impl_type(impl_node: Any) -> Optional[str]:
        type_node = impl_node.child_by_field_name("type")
        if not type_node:
            return None
        if type_node.type == "generic_type":
            inner = type_node.child_by_field_name("type") or (type_node.children[0] if type_node.children else None)
            if inner:
                return inner.text.decode("utf-8", errors="replace")
        if type_node.type == "scoped_type_identifier":
            inner = type_node.child_by_field_name("name")
            if inner:
                return inner.text.decode("utf-8", errors="replace")
        return type_node.text.decode("utf-8", errors="replace")

    def _get_node_definition_type(self, node: Any, ext: str) -> Optional[tuple[str, str]]:
        ntype = node.type

        # Python
        if ext == ".py":
            if ntype == "class_definition":
                name_node = node.child_by_field_name("name")
                if name_node:
                    return "class", name_node.text.decode("utf-8", errors="replace")
            elif ntype == "function_definition":
                name_node = node.child_by_field_name("name")
                if name_node:
                    is_method = False
                    parent = node.parent
                    while parent:
                        if parent.type == "class_definition":
                            is_method = True
                            break
                        parent = parent.parent
                    return "method" if is_method else "function", name_node.text.decode("utf-8", errors="replace")

        # JS/TS
        elif ext in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"):
            if ntype in ("class_declaration", "class", "interface_declaration", "type_alias_declaration"):
                name_node = node.child_by_field_name("name")
                if name_node:
                    return "class", name_node.text.decode("utf-8", errors="replace")
            elif ntype in ("function_declaration", "generator_function_declaration"):
                name_node = node.child_by_field_name("name")
                if name_node:
                    return "function", name_node.text.decode("utf-8", errors="replace")
            elif ntype == "method_definition":
                name_node = node.child_by_field_name("name")
                if name_node:
                    return "method", name_node.text.decode("utf-8", errors="replace")
            elif ntype == "variable_declarator":
                init_node = node.child_by_field_name("value") or node.child_by_field_name("init")
                if init_node and init_node.type in ("arrow_function", "function_expression", "function"):
                    name_node = node.child_by_field_name("name") or node.child(0)
                    if name_node and name_node.type == "identifier":
                        return "function", name_node.text.decode("utf-8", errors="replace")

        # Go
        elif ext == ".go":
            if ntype == "function_declaration":
                name_node = node.child_by_field_name("name")
                if name_node:
                    return "function", name_node.text.decode("utf-8", errors="replace")
            elif ntype == "method_declaration":
                name_node = node.child_by_field_name("name")
                if name_node:
                    mname = name_node.text.decode("utf-8", errors="replace")
                    recv_type = self._extract_go_receiver_type(node)
                    return "method", f"{recv_type}.{mname}" if recv_type else mname
            elif ntype == "type_spec":
                type_node = node.child_by_field_name("type")
                if type_node and type_node.type in ("struct_type", "interface_type"):
                    name_node = node.child_by_field_name("name")
                    if name_node:
                        return "class", name_node.text.decode("utf-8", errors="replace")

        # Rust
        elif ext == ".rs":
            if ntype == "function_item":
                name_node = node.child_by_field_name("name")
                if name_node:
                    fn_name = name_node.text.decode("utf-8", errors="replace")
                    parent = node.parent
                    while parent:
                        if parent.type == "impl_item":
                            impl_type = self._extract_rust_impl_type(parent)
                            return "method", f"{impl_type}.{fn_name}" if impl_type else fn_name
                        parent = parent.parent
                    return "function", fn_name
            elif ntype in ("struct_item", "enum_item", "union_item", "trait_item"):
                name_node = node.child_by_field_name("name")
                if name_node:
                    return "class", name_node.text.decode("utf-8", errors="replace")

        return None

    def _is_call_node(self, node: Any, ext: str) -> bool:
        ntype = node.type
        if ext == ".py" and ntype == "call":
            return True
        elif ext in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"):
            if ntype == "call_expression":
                return True
            if ext in (".jsx", ".tsx") and ntype in ("jsx_opening_element", "jsx_self_closing_element"):
                return True
        elif ext == ".go" and ntype == "call_expression":
            return True
        elif ext == ".rs" and ntype in ("call_expression", "method_call_expression"):
            return True
        return False

    def _get_callable_name(self, node: Any) -> str:
        if node.type in ("identifier", "variable_declarator", "field_identifier"):
            return node.text.decode("utf-8", errors="replace")

        if node.type == "attribute":
            attr_node = node.child_by_field_name("attribute")
            if attr_node:
                return attr_node.text.decode("utf-8", errors="replace")

        if node.type == "member_expression":
            prop_node = node.child_by_field_name("property")
            if prop_node:
                return prop_node.text.decode("utf-8", errors="replace")

        if node.type in ("selector_expression", "field_expression"):
            field_node = node.child_by_field_name("field")
            if field_node:
                return field_node.text.decode("utf-8", errors="replace")

        if node.type == "scoped_identifier":
            name_node = node.child_by_field_name("name")
            path_node = node.child_by_field_name("path")
            if name_node:
                name_txt = name_node.text.decode("utf-8", errors="replace")
                if path_node:
                    path_txt = path_node.text.decode("utf-8", errors="replace")
                    last_seg = path_txt.split("::")[-1]
                    if last_seg and last_seg not in ("self", "crate", "super"):
                        return f"{last_seg}.{name_txt}"
                return name_txt

        if node.children:
            for child in reversed(node.children):
                if "identifier" in child.type:
                    return child.text.decode("utf-8", errors="replace")

        return node.text.decode("utf-8", errors="replace")

    def _get_call_name(self, node: Any, ext: str) -> Optional[str]:
        if ext in (".jsx", ".tsx") and node.type in ("jsx_opening_element", "jsx_self_closing_element"):
            name_node = node.child_by_field_name("name")
            if name_node:
                raw_name = name_node.text.decode("utf-8", errors="replace").strip()
                base = raw_name.split(".", 1)[0]
                if base and base[0].isupper():
                    return raw_name
            return None

        if ext == ".rs" and node.type == "method_call_expression":
            method_node = node.child_by_field_name("name") or node.child_by_field_name("method")
            if method_node:
                return method_node.text.decode("utf-8", errors="replace")

        func_node = node.child_by_field_name("function")
        if func_node:
            return self._get_callable_name(func_node)

        return None

    @staticmethod
    def _strip_quotes(text: str) -> str:
        text = text.strip()
        if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"', "`"):
            return text[1:-1]
        return text

    def _expand_rust_use(self, node: Any) -> list[str]:
        ntype = node.type
        if ntype in ("identifier", "crate", "self", "super"):
            return [node.text.decode("utf-8", errors="replace")]
        if ntype == "scoped_identifier":
            return [node.text.decode("utf-8", errors="replace").replace(" ", "")]
        if ntype == "use_as_clause":
            path_node = node.child_by_field_name("path")
            if path_node:
                return self._expand_rust_use(path_node)
            return []
        if ntype == "use_wildcard":
            raw = node.text.decode("utf-8", errors="replace").replace(" ", "")
            prefix = raw.rstrip("*").rstrip(":")
            return [prefix] if prefix else []
        if ntype == "scoped_use_list":
            path_node = node.child_by_field_name("path")
            list_node = node.child_by_field_name("list")
            if not list_node:
                for ch in node.children:
                    if ch.type == "use_list":
                        list_node = ch
                        break
            prefix = path_node.text.decode("utf-8", errors="replace").replace(" ", "") if path_node else ""
            out: list[str] = []
            if list_node:
                for sub in self._expand_rust_use(list_node):
                    out.append(f"{prefix}::{sub}" if prefix else sub)
            return out
        if ntype == "use_list":
            out = []
            for ch in node.children:
                if ch.type in ("{", "}", ","):
                    continue
                out.extend(self._expand_rust_use(ch))
            return out
        return []

    def _extract_node_imports(self, node: Any, ext: str) -> list[str]:
        ntype = node.type
        imports: list[str] = []

        if ext == ".py":
            if ntype == "import_statement":
                for ch in node.children:
                    if ch.type == "dotted_name":
                        imports.append(ch.text.decode("utf-8", errors="replace"))
                    elif ch.type == "aliased_import":
                        name_n = ch.child_by_field_name("name")
                        if name_n:
                            imports.append(name_n.text.decode("utf-8", errors="replace"))
            elif ntype == "import_from_statement":
                mod_node = node.child_by_field_name("module_name")
                if mod_node:
                    mod_txt = mod_node.text.decode("utf-8", errors="replace").strip()
                    if mod_txt and set(mod_txt) == {"."}:
                        for ch in node.children:
                            if ch == mod_node:
                                continue
                            if ch.type == "dotted_name":
                                imports.append(f"{mod_txt}{ch.text.decode('utf-8', errors='replace')}")
                            elif ch.type == "aliased_import":
                                name_n = ch.child_by_field_name("name")
                                if name_n:
                                    imports.append(f"{mod_txt}{name_n.text.decode('utf-8', errors='replace')}")
                    elif mod_txt:
                        imports.append(mod_txt)

        elif ext in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"):
            if ntype in ("import_statement", "export_statement"):
                src = node.child_by_field_name("source")
                if src:
                    val = self._strip_quotes(src.text.decode("utf-8", errors="replace"))
                    if val:
                        imports.append(val)
            elif ntype == "call_expression":
                func_node = node.child_by_field_name("function")
                if func_node and func_node.text.decode("utf-8", errors="replace") == "require":
                    args = node.child_by_field_name("arguments")
                    if args:
                        for ch in args.children:
                            if ch.type == "string":
                                val = self._strip_quotes(ch.text.decode("utf-8", errors="replace"))
                                if val:
                                    imports.append(val)
                                break

        elif ext == ".go":
            if ntype == "import_spec":
                path_node = node.child_by_field_name("path")
                if path_node:
                    val = self._strip_quotes(path_node.text.decode("utf-8", errors="replace"))
                    if val:
                        imports.append(val)

        elif ext == ".rs":
            if ntype == "use_declaration":
                arg = node.child_by_field_name("argument")
                if arg:
                    imports.extend(self._expand_rust_use(arg))

        return imports

    def _parse_with_tree_sitter(self, source: str, rel_path: str, file_hash: str, ext: str) -> list[ParsedChunk]:
        parser = self._get_tree_sitter_parser(ext)
        if not parser:
            if ext == ".py":
                return self._parse_python(source, rel_path, file_hash)
            elif ext in self._JS_EXTS:
                return self._parse_javascript(source, rel_path, file_hash)
            return self._parse_raw(source, rel_path, file_hash, FileCategory.CODE)

        try:
            source_bytes = source.encode("utf-8")
            tree = parser.parse(source_bytes)
            root = tree.root_node

            has_error = bool(root.has_error)
            error_ratio = 0.0
            if has_error:
                error_bytes = 0
                err_stack = [root]
                while err_stack:
                    err_node = err_stack.pop()
                    if err_node.type == "ERROR" or getattr(err_node, "is_missing", False):
                        error_bytes += max(0, err_node.end_byte - err_node.start_byte)
                        continue
                    for err_child in reversed(err_node.children):
                        if (
                            err_child.has_error
                            or err_child.type == "ERROR"
                            or getattr(err_child, "is_missing", False)
                        ):
                            err_stack.append(err_child)
                error_ratio = (error_bytes / len(source_bytes)) if source_bytes else 1.0

            definitions = []
            stack = [(root, False)]
            defn_stack = []

            module_defn = {
                "type": "module",
                "name": "<module>",
                "start_line": 1,
                "end_line": source.count("\n") + 1,
                "code": source,
                "calls": set(),
                "imports": set(),
            }

            while stack:
                node, visited = stack.pop()
                if visited:
                    def_info = self._get_node_definition_type(node, ext)
                    if def_info:
                        if defn_stack:
                            popped = defn_stack.pop()
                            parent_class = None
                            for parent_defn in reversed(defn_stack):
                                if parent_defn["type"] == "class":
                                    parent_class = parent_defn["name"]
                                    break
                            if parent_class and popped["type"] == "method" and "." not in popped["name"]:
                                popped["name"] = f"{parent_class}.{popped['name']}"
                            definitions.append(popped)
                else:
                    if node.type == "ERROR" or getattr(node, "is_missing", False):
                        continue

                    stack.append((node, True))

                    extracted_imports = self._extract_node_imports(node, ext)
                    if extracted_imports:
                        module_defn["imports"].update(extracted_imports)

                    def_info = self._get_node_definition_type(node, ext)
                    if def_info:
                        dtype, dname = def_info
                        defn = {
                            "type": dtype,
                            "name": dname,
                            "start_line": node.start_point[0] + 1,
                            "end_line": node.end_point[0] + 1,
                            "code": node.text.decode("utf-8", errors="replace"),
                            "calls": set(),
                        }
                        defn_stack.append(defn)
                    elif self._is_call_node(node, ext):
                        call_name = self._get_call_name(node, ext)
                        if call_name:
                            if defn_stack:
                                defn_stack[-1]["calls"].add(call_name)
                            else:
                                module_defn["calls"].add(call_name)

                    for child in reversed(node.children):
                        stack.append((child, False))

            if has_error:
                if len(definitions) >= 1 and error_ratio <= 0.10:
                    logger.debug(
                        "Tree-sitter local syntax error recovered in %s (symbols=%d, error_ratio=%.4f)",
                        rel_path,
                        len(definitions),
                        error_ratio,
                    )
                else:
                    logger.warning(
                        "Syntax error (AST has_error, symbols=%d, error_ratio=%.4f) in %s (RAW fallback)",
                        len(definitions),
                        error_ratio,
                        rel_path,
                    )
                    return self._parse_raw(source, rel_path, file_hash, FileCategory.CODE)

            definitions.append(module_defn)

            chunks = []
            for i, defn in enumerate(definitions):
                content = defn["code"]
                armored = self._apply_prompt_armor(content)
                tokens = self._estimate_tokens(content)

                if defn["type"] == "class":
                    ctype = ChunkType.CLASS
                elif defn["type"] == "method":
                    ctype = ChunkType.METHOD
                elif defn["type"] == "function":
                    ctype = ChunkType.FUNCTION
                elif defn["type"] == "module":
                    ctype = ChunkType.MODULE
                else:
                    ctype = ChunkType.RAW

                chunk = ParsedChunk(
                    content=content,
                    armored_content=armored,
                    chunk_type=ctype,
                    chunk_index=i,
                    source_file=rel_path,
                    file_hash=file_hash,
                    category=FileCategory.CODE,
                    start_line=defn["start_line"],
                    end_line=defn["end_line"],
                    symbol_name=defn["name"],
                    detected_tags=self._detect_tags(content, FileCategory.CODE, ext=ext),
                    estimated_tokens=tokens,
                    parse_quality="AST",
                )
                chunk.calls = list(defn["calls"])
                if ctype == ChunkType.MODULE:
                    chunk.imports = sorted(defn.get("imports", set()))
                chunks.append(chunk)

        except Exception as e:
            logger.warning("Error processing AST with tree-sitter for %s (native/RAW fallback): %s", rel_path, e)
            if ext == ".py":
                return self._parse_python(source, rel_path, file_hash)
            elif ext in self._JS_EXTS:
                return self._parse_javascript(source, rel_path, file_hash)
            return self._parse_raw(source, rel_path, file_hash, FileCategory.CODE)

        return chunks

    def parse_batch(self, crawl_results: list[CrawlResult]) -> list[ParsedChunk]:
        """Processes multiple files with Semantic Fallback."""
        all_chunks: list[ParsedChunk] = []
        for cr in crawl_results:
            try:
                chunks = self.parse(cr)
                all_chunks.extend(chunks)
            except Exception as e:
                logger.error("Fallback: failure parsing %s: %s", cr.relative_path, e)
        return all_chunks

    # ===================================================================
    # PYTHON — AST Chunking
    # ===================================================================

    def _parse_python(self, source: str, rel_path: str, file_hash: str) -> list[ParsedChunk]:
        lines = source.splitlines(keepends=True)
        chunks: list[ParsedChunk] = []
        chunk_idx = 0

        try:
            tree = ast.parse(source, filename=rel_path)
        except SyntaxError as e:
            logger.warning("SyntaxError in %s (RAW fallback): %s", rel_path, e)
            return self._parse_raw(source, rel_path, file_hash, FileCategory.CODE)

        # Collect nodes (functions, classes, methods)
        nodes_to_process: list[tuple[ChunkType, str, int, int, ast.AST]] = []

        # Traverse AST child nodes
        for node in ast.iter_child_nodes(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                start = node.lineno
                end = node.end_lineno if hasattr(node, "end_lineno") and node.end_lineno else start
                nodes_to_process.append((ChunkType.FUNCTION, node.name, start, end, node))
            elif isinstance(node, ast.ClassDef):
                start = node.lineno
                end = node.end_lineno if hasattr(node, "end_lineno") and node.end_lineno else start
                nodes_to_process.append((ChunkType.CLASS, node.name, start, end, node))
                # Maps internal methods of the class
                for subnode in ast.iter_child_nodes(node):
                    if isinstance(subnode, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        sub_start = subnode.lineno
                        sub_end = subnode.end_lineno if hasattr(subnode, "end_lineno") and subnode.end_lineno else sub_start
                        nodes_to_process.append((ChunkType.METHOD, f"{node.name}.{subnode.name}", sub_start, sub_end, subnode))

        # Adds the module at the end to match the behavior of tree-sitter
        nodes_to_process.append((ChunkType.MODULE, "<module>", 1, len(lines) if lines else 1, tree))

        # Maps calls using definition scope and collects module imports
        calls_map = {tree: set()}
        module_imports: set[str] = set()

        def traverse_ast(n, current_defn):
            if isinstance(n, ast.Import):
                for alias in n.names:
                    if alias.name:
                        module_imports.add(alias.name)
            elif isinstance(n, ast.ImportFrom):
                prefix = "." * n.level if getattr(n, "level", 0) else ""
                if n.module:
                    module_imports.add(f"{prefix}{n.module}")
                elif prefix:
                    for alias in n.names:
                        if alias.name:
                            module_imports.add(f"{prefix}{alias.name}")

            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                calls_map[n] = set()
                for child in ast.iter_child_nodes(n):
                    traverse_ast(child, n)
            else:
                if isinstance(n, ast.Call):
                    name = None
                    if isinstance(n.func, ast.Name):
                        name = n.func.id
                    elif isinstance(n.func, ast.Attribute):
                        name = n.func.attr
                    if name:
                        calls_map[current_defn].add(name)
                for child in ast.iter_child_nodes(n):
                    traverse_ast(child, current_defn)

        traverse_ast(tree, tree)

        sorted_imports = sorted(module_imports)

        for ctype, name, start, end, ast_node in nodes_to_process:
            if ctype == ChunkType.MODULE:
                block_text = source.rstrip()
            else:
                block_text = "".join(lines[start - 1:end]).rstrip()

            armored = self._apply_prompt_armor(block_text)
            tokens = self._estimate_tokens(block_text)

            # Retrieves scope-specific calls
            calls = list(calls_map.get(ast_node, set()))

            # If it exceeds max_tokens, subdivides (except module to simplify)
            if tokens > self._max_tokens and ctype != ChunkType.MODULE:
                sub_chunks = self._split_oversized(
                    block_text,
                    rel_path,
                    file_hash,
                    ctype,
                    name,
                    start,
                    chunk_idx,
                    category=FileCategory.CODE,
                    parse_quality="AST",
                )
                # Copies calls to sub-chunks
                for sc in sub_chunks:
                    sc.calls = calls
                chunks.extend(sub_chunks)
                chunk_idx += len(sub_chunks)
            else:
                chunk = ParsedChunk(
                    content=block_text,
                    armored_content=armored,
                    chunk_type=ctype,
                    chunk_index=chunk_idx,
                    source_file=rel_path,
                    file_hash=file_hash,
                    category=FileCategory.CODE,
                    start_line=start,
                    end_line=end,
                    symbol_name=name,
                    detected_tags=self._detect_tags(block_text, FileCategory.CODE, ext=".py"),
                    estimated_tokens=tokens,
                    parse_quality="AST",
                )
                chunk.calls = calls
                if ctype == ChunkType.MODULE:
                    chunk.imports = sorted_imports
                chunks.append(chunk)
                chunk_idx += 1

        return chunks

    # ===================================================================
    # JS/TS — Regex Chunking
    # ===================================================================

    def _parse_javascript(self, source: str, rel_path: str, file_hash: str) -> list[ParsedChunk]:
        lines = source.splitlines(keepends=True)
        total_lines = len(lines)
        chunks: list[ParsedChunk] = []
        chunk_idx = 0

        # Collects positions of functions and classes
        boundaries: list[tuple[int, str, ChunkType]] = []

        for m in _JS_CLASS_RE.finditer(source):
            line_no = source[:m.start()].count("\n") + 1
            name = m.group(1) or "AnonymousClass"
            boundaries.append((line_no, name, ChunkType.CLASS))

        for m in _JS_FUNCTION_RE.finditer(source):
            line_no = source[:m.start()].count("\n") + 1
            name = m.group(1) or m.group(2) or "anonymous"
            boundaries.append((line_no, name, ChunkType.FUNCTION))

        boundaries.sort(key=lambda b: b[0])

        if not boundaries:
            return self._parse_raw(source, rel_path, file_hash, FileCategory.CODE)

        # MODULE block: imports at the top (before the first boundary)
        first_boundary_line = boundaries[0][0]
        if first_boundary_line > 1:
            module_text = "".join(lines[:first_boundary_line - 1]).strip()
            if module_text:
                armored = self._apply_prompt_armor(module_text)
                chunks.append(ParsedChunk(
                    content=module_text,
                    armored_content=armored,
                    chunk_type=ChunkType.MODULE,
                    chunk_index=chunk_idx,
                    source_file=rel_path,
                    file_hash=file_hash,
                    category=FileCategory.CODE,
                    start_line=1,
                    end_line=first_boundary_line - 1,
                    symbol_name="<module>",
                    detected_tags=self._detect_tags(module_text, FileCategory.CODE, ext=Path(rel_path).suffix.lower()),
                    estimated_tokens=self._estimate_tokens(module_text),
                    parse_quality="DEGRADED",
                ))
                chunk_idx += 1

        # Chunks for each detected block
        for i, (line_no, name, ctype) in enumerate(boundaries):
            # Determines end of block: next boundary or EOF
            if i + 1 < len(boundaries):
                end_line = boundaries[i + 1][0] - 1
            else:
                end_line = total_lines

            # Finds the actual end of the block via brace count
            block_lines = lines[line_no - 1:end_line]
            actual_end = self._find_block_end_braces(block_lines)
            if actual_end > 0:
                end_line = line_no - 1 + actual_end

            block_text = "".join(lines[line_no - 1:end_line]).rstrip()
            if not block_text.strip():
                continue

            armored = self._apply_prompt_armor(block_text)
            tokens = self._estimate_tokens(block_text)

            if tokens > self._max_tokens:
                sub = self._split_oversized(
                    block_text,
                    rel_path,
                    file_hash,
                    ctype,
                    name,
                    line_no,
                    chunk_idx,
                    category=FileCategory.CODE,
                    parse_quality="DEGRADED",
                )
                chunks.extend(sub)
                chunk_idx += len(sub)
            else:
                chunks.append(ParsedChunk(
                    content=block_text,
                    armored_content=armored,
                    chunk_type=ctype,
                    chunk_index=chunk_idx,
                    source_file=rel_path,
                    file_hash=file_hash,
                    category=FileCategory.CODE,
                    start_line=line_no,
                    end_line=end_line,
                    symbol_name=name,
                    detected_tags=self._detect_tags(block_text, FileCategory.CODE, ext=Path(rel_path).suffix.lower()),
                    estimated_tokens=tokens,
                    parse_quality="DEGRADED",
                ))
                chunk_idx += 1

        return chunks if chunks else self._parse_raw(source, rel_path, file_hash, FileCategory.CODE)

    @staticmethod
    def _find_block_end_braces(block_lines: list[str]) -> int:
        """Finds the line where braces { } balance (1-indexed relative)."""
        depth = 0
        started = False
        for i, line in enumerate(block_lines, 1):
            for ch in line:
                if ch == "{":
                    depth += 1
                    started = True
                elif ch == "}":
                    depth -= 1
            if started and depth <= 0:
                return i
        return 0

    # ===================================================================
    # MARKDOWN — Header Chunking
    # ===================================================================

    def _parse_markdown(self, source: str, rel_path: str, file_hash: str) -> list[ParsedChunk]:
        lines = source.splitlines(keepends=True)
        chunks: list[ParsedChunk] = []
        chunk_idx = 0

        # Finds headers
        header_positions: list[tuple[int, str]] = []  # (line_no, header_text)
        for i, line in enumerate(lines, 1):
            stripped = line.strip()
            if stripped.startswith("#") and " " in stripped:
                header_positions.append((i, stripped))

        if not header_positions:
            # No headers — treats as a single block
            armored = self._apply_prompt_armor(source)
            return [ParsedChunk(
                content=source.strip(),
                armored_content=armored,
                chunk_type=ChunkType.SECTION,
                chunk_index=0,
                source_file=rel_path,
                file_hash=file_hash,
                category=FileCategory.DOC,
                start_line=1,
                end_line=len(lines),
                symbol_name="<document>",
                detected_tags=self._detect_tags(source, FileCategory.DOC, ext=Path(rel_path).suffix.lower()),
                estimated_tokens=self._estimate_tokens(source),
                parse_quality="STRUCTURED",
            )]

        # Content before the first header
        if header_positions[0][0] > 1:
            pre_text = "".join(lines[:header_positions[0][0] - 1]).strip()
            if pre_text:
                armored = self._apply_prompt_armor(pre_text)
                chunks.append(ParsedChunk(
                    content=pre_text,
                    armored_content=armored,
                    chunk_type=ChunkType.SECTION,
                    chunk_index=chunk_idx,
                    source_file=rel_path,
                    file_hash=file_hash,
                    category=FileCategory.DOC,
                    start_line=1,
                    end_line=header_positions[0][0] - 1,
                    symbol_name="<preamble>",
                    detected_tags=[],
                    estimated_tokens=self._estimate_tokens(pre_text),
                    parse_quality="STRUCTURED",
                ))
                chunk_idx += 1

        # Each section
        for i, (line_no, header) in enumerate(header_positions):
            if i + 1 < len(header_positions):
                end_line = header_positions[i + 1][0] - 1
            else:
                end_line = len(lines)

            section_text = "".join(lines[line_no - 1:end_line]).rstrip()
            if not section_text.strip():
                continue

            # Extracts section name (removes #)
            section_name = header.lstrip("#").strip()

            armored = self._apply_prompt_armor(section_text)
            tokens = self._estimate_tokens(section_text)

            if tokens > self._max_tokens:
                sub = self._split_oversized(
                    section_text,
                    rel_path,
                    file_hash,
                    ChunkType.SECTION,
                    section_name,
                    line_no,
                    chunk_idx,
                    category=FileCategory.DOC,
                    parse_quality="STRUCTURED",
                )
                chunks.extend(sub)
                chunk_idx += len(sub)
            else:
                chunks.append(ParsedChunk(
                    content=section_text,
                    armored_content=armored,
                    chunk_type=ChunkType.SECTION,
                    chunk_index=chunk_idx,
                    source_file=rel_path,
                    file_hash=file_hash,
                    category=FileCategory.DOC,
                    start_line=line_no,
                    end_line=end_line,
                    symbol_name=section_name,
                    detected_tags=self._detect_tags(section_text, FileCategory.DOC, ext=Path(rel_path).suffix.lower()),
                    estimated_tokens=tokens,
                    parse_quality="STRUCTURED",
                ))
                chunk_idx += 1

        return chunks

    # ===================================================================
    # CONFIG — Single block or split
    # ===================================================================

    def _parse_config(self, source: str, rel_path: str, file_hash: str) -> list[ParsedChunk]:
        tokens = self._estimate_tokens(source)
        armored = self._apply_prompt_armor(source)

        if tokens <= self._max_tokens:
            return [ParsedChunk(
                content=source.strip(),
                armored_content=armored,
                chunk_type=ChunkType.CONFIG,
                chunk_index=0,
                source_file=rel_path,
                file_hash=file_hash,
                category=FileCategory.CONFIG,
                start_line=1,
                end_line=source.count("\n") + 1,
                symbol_name=Path(rel_path).name,
                detected_tags=self._detect_tags(source, FileCategory.CONFIG, ext=Path(rel_path).suffix.lower()),
                estimated_tokens=tokens,
                parse_quality="STRUCTURED",
            )]

        # Large config — split by size
        return self._split_oversized(
            source,
            rel_path,
            file_hash,
            ChunkType.CONFIG,
            Path(rel_path).name,
            1,
            0,
            category=FileCategory.CONFIG,
            parse_quality="STRUCTURED",
        )

    # ===================================================================
    # RAW — Fallback
    # ===================================================================

    def _parse_raw(self, source: str, rel_path: str, file_hash: str, category: FileCategory) -> list[ParsedChunk]:
        tokens = self._estimate_tokens(source)
        armored = self._apply_prompt_armor(source)

        if tokens <= self._max_tokens:
            return [ParsedChunk(
                content=source.strip(),
                armored_content=armored,
                chunk_type=ChunkType.RAW,
                chunk_index=0,
                source_file=rel_path,
                file_hash=file_hash,
                category=category,
                start_line=1,
                end_line=source.count("\n") + 1,
                symbol_name=Path(rel_path).name,
                detected_tags=self._detect_tags(source, category, ext=Path(rel_path).suffix.lower()),
                estimated_tokens=tokens,
                parse_quality="DEGRADED",
            )]

        return self._split_oversized(
            source,
            rel_path,
            file_hash,
            ChunkType.RAW,
            Path(rel_path).name,
            1,
            0,
            category=category,
            parse_quality="DEGRADED",
        )

    # ===================================================================
    # SPLIT OVERSIZED — subdivides large chunks
    # ===================================================================

    def _split_oversized(
        self, text: str, rel_path: str, file_hash: str,
        chunk_type: ChunkType, base_name: str, base_line: int, start_idx: int,
        category: FileCategory = FileCategory.CODE,
        parse_quality: str = "AST",
    ) -> list[ParsedChunk]:
        """Subdivides a block that exceeds max_chunk_tokens into sub-chunks."""
        lines = text.splitlines(keepends=True)
        chunks: list[ParsedChunk] = []
        chunk_idx = start_idx
        max_chars = self._max_tokens * 4  # inverse heuristic
        ext = Path(rel_path).suffix.lower()

        current_lines: list[str] = []
        current_start = base_line
        current_chars = 0

        for i, line in enumerate(lines):
            current_lines.append(line)
            current_chars += len(line)

            if current_chars >= max_chars:
                block = "".join(current_lines).rstrip()
                armored = self._apply_prompt_armor(block)
                chunks.append(ParsedChunk(
                    content=block,
                    armored_content=armored,
                    chunk_type=chunk_type,
                    chunk_index=chunk_idx,
                    source_file=rel_path,
                    file_hash=file_hash,
                    category=category,
                    start_line=current_start,
                    end_line=current_start + len(current_lines) - 1,
                    symbol_name=f"{base_name}[{chunk_idx - start_idx}]",
                    detected_tags=self._detect_tags(block, category, ext=ext),
                    estimated_tokens=self._estimate_tokens(block),
                    parse_quality=parse_quality,
                ))
                chunk_idx += 1
                current_start = base_line + i + 1
                current_lines = []
                current_chars = 0

        # Rest
        if current_lines:
            block = "".join(current_lines).rstrip()
            if block.strip():
                armored = self._apply_prompt_armor(block)
                chunks.append(ParsedChunk(
                    content=block,
                    armored_content=armored,
                    chunk_type=chunk_type,
                    chunk_index=chunk_idx,
                    source_file=rel_path,
                    file_hash=file_hash,
                    category=category,
                    start_line=current_start,
                    end_line=current_start + len(current_lines) - 1,
                    symbol_name=f"{base_name}[{chunk_idx - start_idx}]" if chunks else base_name,
                    detected_tags=self._detect_tags(block, category, ext=ext),
                    estimated_tokens=self._estimate_tokens(block),
                    parse_quality=parse_quality,
                ))

        return chunks

    # ===================================================================
    # PROMPT ARMOR
    # ===================================================================

    def _apply_prompt_armor(self, content: str) -> str:
        """Wraps content in Prompt Armor XML tags (structured XML comments with defensive escaping)."""
        if not self._armor:
            return content
        escaped_content = content.replace("-->", "-- >")
        return f"{PROMPT_ARMOR_OPEN}\n{escaped_content}\n{PROMPT_ARMOR_CLOSE}"

    # ===================================================================
    # TOKEN ESTIMATION
    # ===================================================================

    def _estimate_tokens(self, text: str) -> int:
        """Estimates tokens: ~4 characters per token."""
        return max(1, len(text) // 4)

    # ===================================================================
    # TAG DETECTION
    # ===================================================================

    def _detect_tags(self, content: str, category: FileCategory, ext: str = "") -> list[str]:
        """Detects automatic tags using language scoping and precise regexes."""
        tags: set[str] = set()

        ext_norm = ext.lower().strip()
        if ext_norm and not ext_norm.startswith("."):
            ext_norm = Path(ext_norm).suffix.lower()

        if category == FileCategory.CODE:
            # Extract Python imports only for Python or unknown extensions
            if not ext_norm or ext_norm in _TAG_PY_EXTS:
                for m in _IMPORT_PY_RE.finditer(content):
                    mod = (m.group(1) or m.group(2) or "").split(".")[0].lower()
                    if mod:
                        tags.add(mod)
            # Extract JS/TS imports only for JS/TS or unknown extensions
            if not ext_norm or ext_norm in _TAG_JS_EXTS:
                for m in _IMPORT_JS_RE.finditer(content):
                    mod = (m.group(1) or m.group(2) or "")
                    mod = mod.strip("./").split("/")[0].lower()
                    if mod and not mod.startswith("."):
                        tags.add(mod)

        if ext_norm == ".vue":
            tags.add("vue")
        elif ext_norm == ".svelte":
            tags.add("svelte")

        # Detect known frameworks with extension scoping & boundary-guarded regexes
        for pattern, tag, allowed_exts in _FRAMEWORK_PATTERNS:
            if allowed_exts is not None and ext_norm and ext_norm not in allowed_exts:
                continue
            if pattern.search(content):
                tags.add(tag)

        # For docs: detect technical keywords with word boundaries
        if category == FileCategory.DOC:
            for pattern, kw in _DOC_KEYWORD_PATTERNS:
                if pattern.search(content):
                    tags.add(kw)

        return sorted(tags)
