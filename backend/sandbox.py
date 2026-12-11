"""
Restricted execution of generated transform_payload() code (agent Node 2).

Defence in depth, in three layers:
  1. AST pre-check: rejects dunder/introspection attribute access, dangerous
     builtins (eval, exec, open, getattr, ...) and imports outside the allowlist,
     before any code runs.
  2. Restricted builtins: only a small set of safe builtins; __import__ is an
     allowlisted importer.
  3. Module proxies: allowlisted modules are exposed as namespaces holding only
     their public API. The real modules leak others (uuid.os, uuid.sys,
     json.decoder, re.functools, ...), so the real objects are never handed out.

This is NOT an OS-level sandbox. The code still runs inside the host Python
process: it cannot be forcibly stopped (an infinite loop or huge allocation will
hang or exhaust it), and a flaw in the checks above would give it full access.
Treat generated code as untrusted and keep a human in the loop (the risk gate does).
"""
import ast
import copy
import datetime
import decimal
import hashlib
import json
import math
import re
import types
import uuid

ALLOWED_IMPORTS = ("uuid", "json", "math", "re", "decimal", "datetime", "hashlib")

FORBIDDEN_NAMES = frozenset({
    "eval", "exec", "compile", "open", "getattr", "setattr", "delattr", "hasattr",
    "globals", "locals", "vars", "dir", "breakpoint", "input", "exit", "quit", "help",
    "memoryview", "type", "super", "object", "classmethod", "staticmethod", "property",
})

# Attribute names that reach interpreter internals without being dunders.
FORBIDDEN_ATTRS = frozenset({
    "gi_frame", "gi_code", "gi_yieldfrom", "cr_frame", "cr_code", "cr_await", "ag_frame", "ag_code",
    "f_globals", "f_locals", "f_builtins", "f_back", "f_code", "tb_frame", "tb_next",
    "func_globals", "func_code", "mro",
})

SAFE_BUILTIN_NAMES = (
    "str", "int", "float", "dict", "list", "tuple", "set", "frozenset", "bool", "len", "range",
    "print", "isinstance", "round", "abs", "min", "max", "sorted", "reversed", "enumerate", "zip",
    "map", "filter", "sum", "any", "all", "divmod", "pow",
    "Exception", "ValueError", "KeyError", "TypeError",
)

# Public API exposed per module (None = every public callable/constant of a module with no leaks).
_PROXY_NAMES = {
    "uuid": ("UUID", "uuid1", "uuid3", "uuid4", "uuid5",
             "NAMESPACE_DNS", "NAMESPACE_URL", "NAMESPACE_OID", "NAMESPACE_X500"),
    "json": ("dumps", "loads", "JSONDecodeError"),
    "math": None,
    "re": ("compile", "match", "fullmatch", "search", "sub", "subn", "split", "findall", "finditer",
           "escape", "IGNORECASE", "MULTILINE", "DOTALL", "VERBOSE", "I", "M", "S", "X", "error"),
    "decimal": ("Decimal", "InvalidOperation", "ROUND_HALF_UP", "ROUND_HALF_EVEN", "ROUND_DOWN",
                "ROUND_UP", "ROUND_FLOOR", "ROUND_CEILING"),
    "datetime": ("date", "datetime", "time", "timedelta", "timezone", "MINYEAR", "MAXYEAR"),
    "hashlib": ("md5", "sha1", "sha224", "sha256", "sha384", "sha512", "blake2b", "blake2s",
                "sha3_256", "sha3_512", "new"),
}
_REAL_MODULES = {
    "uuid": uuid, "json": json, "math": math, "re": re,
    "decimal": decimal, "datetime": datetime, "hashlib": hashlib,
}


class SandboxError(Exception):
    """ Generated code could not be run safely or failed while running. """


class SandboxViolation(SandboxError):
    """ Generated code was rejected by the sandbox. """


def _make_proxy(name: str):
    module = _REAL_MODULES[name]
    names = _PROXY_NAMES[name]
    if names is None:
        names = [n for n in dir(module) if not n.startswith("_") and not isinstance(getattr(module, n), types.ModuleType)]
    proxy = types.SimpleNamespace(**{n: getattr(module, n) for n in names})
    proxy.__name__ = name
    return proxy


MODULE_PROXIES = {name: _make_proxy(name) for name in ALLOWED_IMPORTS}


def safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    """ Allowlisted replacement for __import__: only top-level allowlisted modules, as proxies. """
    if level != 0 or name not in MODULE_PROXIES:
        raise SandboxViolation(f"import of {name!r} is not allowed (allowed: {', '.join(ALLOWED_IMPORTS)})")
    return MODULE_PROXIES[name]


def check_code(source: str):
    """ Reject unsafe generated code before it runs. Raises SandboxViolation. """
    try:
        tree = ast.parse(source)
    except SyntaxError as e:
        raise SandboxViolation(f"syntax error: {e}") from e

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            if node.attr.startswith("__") or node.attr in FORBIDDEN_ATTRS:
                raise SandboxViolation(f"attribute access '.{node.attr}' is not allowed")
        elif isinstance(node, ast.Name):
            if node.id in FORBIDDEN_NAMES or node.id.startswith("__"):
                raise SandboxViolation(f"use of '{node.id}' is not allowed")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in MODULE_PROXIES:
                    raise SandboxViolation(f"import of {alias.name!r} is not allowed")
        elif isinstance(node, ast.ImportFrom):
            if node.level != 0 or node.module not in MODULE_PROXIES:
                raise SandboxViolation(f"import from {node.module!r} is not allowed")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and "__" in node.value:
            # blocks str.format("{0.__class__}") style attribute walks
            raise SandboxViolation("string constants containing '__' are not allowed")
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            raise SandboxViolation("global/nonlocal statements are not allowed")


def _restricted_globals() -> dict:
    import builtins
    safe_builtins = {n: getattr(builtins, n) for n in SAFE_BUILTIN_NAMES}
    safe_builtins["__import__"] = safe_import
    scope = {"__builtins__": safe_builtins}
    scope.update(MODULE_PROXIES)
    return scope


def run_transform(source: str, payload: dict) -> dict:
    """
    Run generated code defining transform_payload(data) on a copy of payload.
    Raises SandboxError (SandboxViolation if rejected) on any failure.
    """
    check_code(source)
    scope = _restricted_globals()
    try:
        # one namespace, so module-level imports and helpers are visible inside functions
        exec(source, scope)
        transform = scope.get("transform_payload")
        if not callable(transform):
            raise SandboxError("generated code does not define transform_payload(data)")
        healed = transform(copy.deepcopy(payload))
    except SandboxError:
        raise
    except Exception as e:
        raise SandboxError(f"{type(e).__name__}: {e}") from e
    if not isinstance(healed, dict):
        raise SandboxError(f"transform_payload returned {type(healed).__name__}, expected a dict")
    return healed
