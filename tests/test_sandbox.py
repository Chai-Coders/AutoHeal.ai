import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

import sandbox  # noqa: E402
from sandbox import SandboxError, SandboxViolation, run_transform  # noqa: E402

PAYLOAD = {"user_id": 12345, "amount": 99.0}

UUID5_TRANSFORM = """
def transform_payload(data):
    import uuid
    user_id = str(data.get('user_id', ''))
    return {
        'transaction': {
            'user_uuid': str(uuid.uuid5(uuid.NAMESPACE_DNS, user_id)),
            'total_amount': float(data.get('amount', 0.0))
        }
    }
"""


def wrap(body: str) -> str:
    """ Put a snippet inside transform_payload. """
    indented = "\n".join("    " + line for line in body.strip().splitlines())
    return f"def transform_payload(data):\n{indented}\n    return data\n"


class NormalCodeTests(unittest.TestCase):
    def test_uuid5_transform_still_works(self):
        healed = run_transform(UUID5_TRANSFORM, PAYLOAD)
        import uuid
        self.assertEqual(healed["transaction"]["user_uuid"], str(uuid.uuid5(uuid.NAMESPACE_DNS, "12345")))
        self.assertEqual(healed["transaction"]["total_amount"], 99.0)

    def test_preloaded_modules_need_no_import(self):
        code = "def transform_payload(data):\n    return {'id': str(uuid.uuid5(uuid.NAMESPACE_DNS, 'x')), 'r': math.floor(2.7)}\n"
        healed = run_transform(code, PAYLOAD)
        self.assertEqual(healed["r"], 2)

    def test_from_import_of_allowlisted_modules(self):
        code = ("from decimal import Decimal\nfrom datetime import timedelta\nfrom hashlib import sha256\n"
                "def transform_payload(data):\n"
                "    return {'a': str(Decimal('99.00') / Decimal(100)), 'd': timedelta(days=1).days,"
                " 'h': sha256(b'x').hexdigest()[:4]}\n")
        self.assertEqual(run_transform(code, PAYLOAD), {"a": "0.99", "d": 1, "h": "2d71"})

    def test_re_json_and_scaling_fix(self):
        code = ("import re, json\n"
                "def transform_payload(data):\n"
                "    data['amount'] = data['amount'] / 100\n"
                "    data['tag'] = re.sub(r'\\d', '#', 'a1b2')\n"
                "    data['js'] = json.dumps({'k': 1})\n"
                "    return data\n")
        healed = run_transform(code, PAYLOAD)
        self.assertEqual((healed["amount"], healed["tag"], healed["js"]), (0.99, "a#b#", '{"k": 1}'))

    def test_input_payload_is_not_mutated(self):
        payload = {"amount": 100.0}
        run_transform("def transform_payload(data):\n    data['amount'] = 1\n    return data\n", payload)
        self.assertEqual(payload, {"amount": 100.0})

    def test_allowlist_is_exactly_the_documented_modules(self):
        self.assertEqual(set(sandbox.ALLOWED_IMPORTS),
                         {"uuid", "json", "math", "re", "decimal", "datetime", "hashlib"})


class MaliciousSnippetTests(unittest.TestCase):
    def assert_rejected(self, code, exc=SandboxError):
        with self.assertRaises(exc):
            run_transform(code, PAYLOAD)

    def test_blocked_by_precheck(self):
        snippets = {
            "import os": "import os\ndef transform_payload(data):\n    return data\n",
            "import os in function": wrap("import os\nos.system('true')"),
            "from os import system": "from os import system\ndef transform_payload(data):\n    return data\n",
            "import subprocess": wrap("import subprocess"),
            "import sys": wrap("import sys"),
            "import importlib": wrap("import importlib"),
            "import builtins": wrap("import builtins"),
            "dotted import": wrap("import os.path"),
            "relative import": "from . import x\ndef transform_payload(data):\n    return data\n",
            "__import__": wrap("__import__('os').system('true')"),
            "mro chain": wrap("x = ().__class__.__mro__[1].__subclasses__()"),
            "class access": wrap("x = ''.__class__"),
            "__builtins__": wrap("x = __builtins__"),
            "__globals__": wrap("x = transform_payload.__globals__"),
            "open file": wrap("open('/etc/passwd').read()"),
            "eval": wrap("eval('1+1')"),
            "exec": wrap("exec('x=1')"),
            "compile": wrap("compile('1', 'f', 'eval')"),
            "getattr": wrap("getattr(data, 'keys')"),
            "setattr": wrap("setattr(data, 'x', 1)"),
            "globals()": wrap("globals()"),
            "locals()": wrap("locals()"),
            "vars()": wrap("vars()"),
            "dir()": wrap("dir()"),
            "input": wrap("input()"),
            "type()": wrap("type(data)"),
            "generator frame": wrap("g = (i for i in [1])\ng.gi_frame.f_back.f_globals"),
            "format string attr walk": wrap("'{0.__class__}'.format(1)"),
            "global statement": wrap("global x\nx = 1"),
            "syntax error": "def transform_payload(data:\n",
        }
        for label, code in snippets.items():
            with self.subTest(label):
                self.assert_rejected(code, SandboxViolation)

    def test_runtime_importer_rejects_non_allowlisted_modules(self):
        for name in ("os", "sys", "subprocess", "socket", "ctypes", "importlib", "pathlib", "shutil"):
            with self.subTest(name):
                with self.assertRaises(SandboxViolation):
                    sandbox.safe_import(name)
        with self.assertRaises(SandboxViolation):
            sandbox.safe_import("uuid.os")
        with self.assertRaises(SandboxViolation):
            sandbox.safe_import("uuid", level=1)

    def test_allowlisted_modules_do_not_leak_other_modules(self):
        # the real uuid module exposes os/sys/time, json exposes decoder/encoder, re exposes functools
        for module, leaked in (("uuid", ("os", "sys", "time")), ("json", ("decoder", "encoder", "codecs")),
                               ("re", ("functools", "enum", "copyreg"))):
            for name in leaked:
                with self.subTest(f"{module}.{name}"):
                    self.assert_rejected(wrap(f"x = {module}.{name}"))

    def test_uuid_os_escape_cannot_write_a_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            canary = os.path.join(tmp, "canary")
            code = wrap(f"uuid.os.system('touch {canary}')")
            self.assert_rejected(code)
            self.assertFalse(os.path.exists(canary))

    def test_open_cannot_read_or_write_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            canary = os.path.join(tmp, "canary")
            self.assert_rejected(wrap(f"open('{canary}', 'w').write('x')"))
            self.assertFalse(os.path.exists(canary))

    def test_restricted_builtins_have_no_dangerous_names(self):
        builtins = sandbox._restricted_globals()["__builtins__"]
        for name in ("open", "eval", "exec", "compile", "getattr", "globals", "type", "object"):
            self.assertNotIn(name, builtins)
        self.assertIs(builtins["__import__"], sandbox.safe_import)


class FailureHandlingTests(unittest.TestCase):
    def test_missing_function(self):
        with self.assertRaises(SandboxError) as ctx:
            run_transform("x = 1\n", PAYLOAD)
        self.assertIn("transform_payload", str(ctx.exception))

    def test_runtime_error_is_wrapped(self):
        with self.assertRaises(SandboxError) as ctx:
            run_transform("def transform_payload(data):\n    return data['missing']\n", PAYLOAD)
        self.assertIn("KeyError", str(ctx.exception))

    def test_non_dict_result_is_rejected(self):
        with self.assertRaises(SandboxError):
            run_transform("def transform_payload(data):\n    return 'nope'\n", PAYLOAD)


if __name__ == "__main__":
    unittest.main()
