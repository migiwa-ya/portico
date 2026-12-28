from unittest import TestCase

from lanes import hooks


class DriverTests(TestCase):
    def test_driver_targets(self):
        drivers = {"a": "common", "b": "common"}

        def entry(name, **target):
            return hooks.Registration(name, deploy="fixture.deploy", **target)

        shared = entry("shared", driver="common")
        self.assertEqual(list(hooks.build_registry([shared], drivers)), ["a", "b"])
        local = entry("local", lane="b")
        for entries in ([entry("bad", driver="unknown")], [shared, entry("dup", driver="common")],
                        [shared, local], [local, shared], [entry("both", lane="a", driver="common")]):
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                hooks.build_registry(entries, drivers)
