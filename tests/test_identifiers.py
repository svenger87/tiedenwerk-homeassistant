"""The identifiers that only ever change on purpose.

The integration's display name can change freely; these cannot, because every
existing install has them stored. Changing one is a major version and needs a
migration for existing installs (see migration.py, which moved them from the
previous name). This pins them so it never happens by accident:

- the domain keys each config entry, the services (`tiedenwerk.create_task`)
  and the folder Home Assistant loads the integration from;
- the device name is the entity_id prefix (`sensor.tiedenwerk_next_birthday`),
  which the README, the examples and RFC-001 publish as a contract.

Plain unittest and the standard library only, so it runs without Home
Assistant installed (`python3 -m unittest tests.test_identifiers`) as well
as under pytest.
"""

from __future__ import annotations

import ast
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMPONENT = ROOT / "custom_components" / "tiedenwerk"


def _assigned(path: Path, name: str) -> object:
    """The literal a module assigns to `name`, read without importing it."""
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        target = None
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target, value = node.target.id, node.value
        elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            target, value = node.targets[0].id, node.value
        if target == name and value is not None:
            return ast.literal_eval(value)
    raise AssertionError(f"{name} is not assigned in {path.name}")


class IdentifiersStay(unittest.TestCase):
    def test_domain_is_tiedenwerk(self) -> None:
        self.assertTrue(COMPONENT.is_dir())
        manifest = json.loads((COMPONENT / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["domain"], "tiedenwerk")
        self.assertEqual(_assigned(COMPONENT / "const.py", "DOMAIN"), "tiedenwerk")
        services = (COMPONENT / "services.yaml").read_text(encoding="utf-8")
        self.assertIn("create_task:", services)

    def test_device_name_keeps_entity_ids(self) -> None:
        entity = (COMPONENT / "entity.py").read_text(encoding="utf-8")
        self.assertIn('name="Tiedenwerk",', entity)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("sensor.tiedenwerk_next_birthday", readme)


if __name__ == "__main__":
    unittest.main()
