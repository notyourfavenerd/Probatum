"""Layer rules. A layer may import only the layers listed for it. Add a new folder here before using it."""
import ast
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1] / "probatum"

ALLOWED = {
    "contracts": set(),
    "observability": set(),
    "storage": {"security"},
    "security": set(),
    "ops": {"storage", "security"},
    "kernel": {"contracts", "storage", "security"},
    "tools": {"kernel", "contracts", "security"},
    "capabilities": {"kernel", "contracts", "security"},
    "validators": {"kernel", "capabilities", "security"},
    "agents": {"kernel", "capabilities", "security"},
    "verifiers": {"kernel", "validators", "security"},
    "evaluators": {"kernel", "verifiers", "contracts", "security"},
    "auditors": {"kernel", "orchestration", "security"},
    "compiler": {"contracts", "security"},
    "intent": {"kernel", "contracts", "security"},
    "context": {"kernel", "tools", "contracts", "security", "observability"},
    "reviews": {"kernel", "security"},
    "orchestration": {"kernel", "contracts", "capabilities", "compiler", "agents", "validators", "reviews", "security", "observability"},
    "assurance": {"kernel", "contracts", "agents", "validators", "verifiers", "evaluators", "auditors", "reviews", "security", "observability"},
    "skills": {"kernel", "contracts", "agents", "assurance", "orchestration", "harness", "security"},
    "harness": {"kernel", "agents", "intent", "context", "orchestration", "assurance", "security"},
    "workers": {"kernel", "orchestration", "assurance", "skills", "security", "observability"},
    "api": {"kernel", "contracts", "tools", "intent", "context", "orchestration", "assurance", "skills", "workers", "reviews", "security", "observability"},
}


def imports(source: str) -> list[tuple[str, int]]:
    """Every probatum layer a module imports (also inside functions), plus relative imports as 'RELATIVE'."""
    found = []
    for n in ast.walk(ast.parse(source)):
        if isinstance(n, ast.ImportFrom):
            if n.level:
                found.append(("RELATIVE", n.lineno))
            elif n.module and n.module.split(".")[0] == "probatum" and len(n.module.split(".")) > 1:
                found.append((n.module.split(".")[1], n.lineno))
        elif isinstance(n, ast.Import):
            found += [(a.name.split(".")[1], n.lineno) for a in n.names if a.name.startswith("probatum.")]
    return found


def violations(layer: str, source: str) -> list[str]:
    bad = []
    for target, line in imports(source):
        if target == "RELATIVE":
            bad.append(f"line {line}: relative import (use probatum.<layer>... so layers can be checked)")
        elif target != layer and target not in ALLOWED[layer]:
            bad.append(f"line {line}: {layer} must not import {target}")
    return bad


class Layers(unittest.TestCase):
    def test_every_folder_has_a_rule_and_every_rule_a_folder(self):
        folders = {p.name for p in ROOT.iterdir() if p.is_dir() and p.name != "__pycache__"}
        self.assertEqual(folders, set(ALLOWED))

    def test_no_layer_imports_a_layer_it_should_not(self):
        problems = []
        for layer in ALLOWED:
            for f in (ROOT / layer).rglob("*.py"):
                problems += [f"{f.relative_to(ROOT)}: {v}" for v in violations(layer, f.read_text())]
        self.assertEqual(problems, [])

    def test_the_rules_are_acyclic(self):
        done: set[str] = set()
        while len(done) < len(ALLOWED):
            ready = {k for k, v in ALLOWED.items() if k not in done and v <= done}
            self.assertTrue(ready, "layer rules contain a cycle")
            done |= ready

    def test_the_checker_catches_a_violation(self):
        self.assertEqual(violations("validators", "from probatum.api.app import create_app"), ["line 1: validators must not import api"])
        self.assertEqual(violations("kernel", "def f():\n    from probatum.skills import run_tests"), ["line 2: kernel must not import skills"])
        self.assertEqual(violations("kernel", "from .state import Task"), ["line 1: relative import (use probatum.<layer>... so layers can be checked)"])
        self.assertEqual(violations("agents", "from probatum.agents.schemas import Report\nfrom probatum.kernel.llm import Model"), [])

    def test_capabilities_agents_and_orchestration_cannot_bypass_tool_broker_with_network_clients(self):
        forbidden = {"requests", "httpx", "aiohttp", "urllib.request", "urllib3", "socket"}
        violations_found = []
        for layer in ("capabilities", "agents", "orchestration"):
            for path in (ROOT / layer).rglob("*.py"):
                if "__pycache__" in path.parts:
                    continue
                tree = ast.parse(path.read_text())
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        names = [alias.name for alias in node.names]
                    elif isinstance(node, ast.ImportFrom):
                        names = [node.module or ""]
                    else:
                        continue
                    for name in names:
                        if name in forbidden or any(name.startswith(item + ".") for item in forbidden):
                            violations_found.append(f"{path.relative_to(ROOT)}:{node.lineno}:{name}")
        self.assertEqual(violations_found, [])


if __name__ == "__main__":
    unittest.main()
