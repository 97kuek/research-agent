"""全パッケージの依存方向と、外部ライブラリを使う場所を検査する。"""

import ast
import sys
import unittest
from importlib.util import resolve_name
from pathlib import Path

# 同じパッケージ内の依存は許可する。
DEPENDENCIES = {
    "domain": set(),
    "application": {"domain"},
    "settings": {"domain"},
    "storage": {"settings", "domain"},
    "cli": {"settings", "storage", "application", "domain"},
    "slack": {"settings", "storage", "application", "domain"},
    "entrypoints": {"settings", "storage", "cli", "slack", "application", "domain"},
}
EXTERNAL = {"settings": {"dotenv"}, "slack": {"slack_sdk"}, "entrypoints": {"slack_sdk", "slack_bolt"}}


def imports(file, package):
    for node in ast.walk(ast.parse(file.read_text())):
        if isinstance(node, ast.Import):
            yield from (item.name for item in node.names)
        elif isinstance(node, ast.ImportFrom):
            name = resolve_name("." * node.level + (node.module or ""), package)
            if name in {"research_agent", "research_agent.infrastructure"}:
                yield from (f"{name}.{item.name}" for item in node.names)
            else:
                yield name


class DependencyTest(unittest.TestCase):
    def test_imports_follow_package_boundaries(self):
        root = Path(__file__).resolve().parents[1] / "src"
        self.assertTrue((root / "__init__.py").is_file())
        for file in root.rglob("*.py"):
            path = file.relative_to(root)
            if path.parts[0] == "infrastructure":
                if path.name == "__init__.py" and len(path.parts) == 2:
                    continue
                layer = path.parts[1]
            else:
                layer = path.parts[0] if len(path.parts) > 1 else None
                self.assertIn(layer, {None, "domain", "application"})
            package = ".".join(("research_agent", *path.parent.parts))
            with self.subTest(file=str(path)):
                if layer:
                    self.assertIn(layer, DEPENDENCIES)
                allowed = DEPENDENCIES[layer] | {layer} if layer else {"entrypoints"}
                for name in imports(file, package):
                    module, _, child = name.partition(".")
                    if module == "research_agent":
                        if child.startswith("infrastructure."):
                            child = child.removeprefix("infrastructure.")
                        self.assertIn(child.split(".")[0], allowed, name)
                    else:
                        self.assertIn(module, sys.stdlib_module_names | EXTERNAL.get(layer, set()), name)
