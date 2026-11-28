"""配方解析与静态校验测试。"""
import unittest

from rbl.errors import RecipeSyntaxError, RecipeValidationError
from rbl.parser import parse_recipe
from rbl.actions import validate_recipe


RECIPE = """
scope station
artifact index = parse(logical vendor_table)
artifact selected = select(index by config.site)
artifact package = collect(selected.files, read("common/readme.txt"))
  when exists("overrides/" + config.site) include read("overrides/" + config.site)
publish station::package
scope backup
artifact package = collect(["common/readme.txt"])
"""


class ParserTest(unittest.TestCase):
    def test_parses_scopes_artifacts_guards_with_lines(self):
        recipe = parse_recipe(RECIPE, "sample.buildspec")
        self.assertEqual([b.name for b in recipe.scopes], ["station", "backup"])
        station = recipe.scopes[0]
        self.assertEqual(station.artifacts[0].line, 3)
        package = station.artifacts[2]
        self.assertEqual(package.op, "collect")
        self.assertEqual(len(package.guards), 1)
        self.assertEqual(package.guards[0].line, 6)
        self.assertEqual(station.publishes[0].ref.scope, "station")
        self.assertEqual(station.publishes[0].ref.name, "package")

    def test_by_clause_inside_call_is_supported(self):
        recipe = parse_recipe("scope s\nartifact a = select(x by config.site)\n", "r")
        decl = recipe.scopes[0].artifacts[0]
        self.assertIsNotNone(decl.by)

    def test_unknown_operation_rejected_with_line(self):
        text = "scope s\nartifact a = shell_out(\"x\")\n"
        recipe = parse_recipe(text, "bad.buildspec")
        with self.assertRaises(RecipeValidationError) as ctx:
            validate_recipe(recipe)
        self.assertEqual(ctx.exception.line, 2)
        self.assertIn("白名单", ctx.exception.message)

    def test_publish_undeclared_artifact_rejected(self):
        text = "scope s\npublish s::ghost\n"
        recipe = parse_recipe(text, "bad.buildspec")
        with self.assertRaises(RecipeValidationError):
            validate_recipe(recipe)

    def test_syntax_error_reports_line(self):
        with self.assertRaises(RecipeSyntaxError) as ctx:
            parse_recipe("scope s\nartifact a = (\n", "bad.buildspec")
        self.assertEqual(ctx.exception.line, 2)

    def test_duplicate_artifact_in_scope_rejected(self):
        text = (
            "scope s\n"
            "artifact a = collect([\"x\"])\n"
            "artifact a = collect([\"y\"])\n"
        )
        recipe = parse_recipe(text, "dup.buildspec")
        with self.assertRaises(RecipeValidationError):
            validate_recipe(recipe)


if __name__ == "__main__":
    unittest.main()
