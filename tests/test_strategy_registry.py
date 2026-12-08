import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine.strategies.registry import STRATEGY_FACTORIES, build_strategies, parse_names


class TestStrategyRegistry(unittest.TestCase):
    def test_default_setting_runs_only_confluence(self):
        from config.settings import Settings
        self.assertEqual(Settings.model_fields["ENABLED_STRATEGIES"].default, "Confluence")
        with patch("engine.strategies.registry.settings.ENABLED_STRATEGIES", "Confluence"):
            self.assertEqual([s.name for s in build_strategies()], ["Confluence"])

    def test_all_and_case_insensitive_names(self):
        self.assertEqual(parse_names("all"), list(STRATEGY_FACTORIES))
        self.assertEqual(parse_names(" orderblockfvg, BreakoutRetest ,orderblockfvg"),
                         ["OrderBlockFVG", "BreakoutRetest"])

    def test_unknown_names_ignored_and_empty_falls_back(self):
        self.assertEqual(parse_names("Foo, TrendFollowing"), ["TrendFollowing"])
        with patch("engine.strategies.registry.settings.ENABLED_STRATEGIES", "Foo"):
            self.assertEqual([s.name for s in build_strategies()], ["Confluence"])

    def test_registry_names_match_strategy_names(self):
        for name, factory in STRATEGY_FACTORIES.items():
            self.assertEqual(factory().name, name)


if __name__ == "__main__":
    unittest.main()
