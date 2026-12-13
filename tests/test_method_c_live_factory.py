from email.message import Message
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from minifish import method_c_live_factory as factory


HTML = b"<!doctype html><title>Example Domain</title>"
RESULT = {"title": "Example Domain", "source_sha256": sha256(HTML).hexdigest()}


class LiveFactoryTests(unittest.TestCase):
    def test_broker_one_fixed_get(self):
        headers = Message()
        headers["Content-Type"] = "text/html; charset=utf-8"
        headers["Content-Length"] = str(len(HTML))
        with patch.object(factory, "HTTPSConnection") as https:
            connection = https.return_value
            response = connection.getresponse.return_value
            response.status = 200
            response.headers = headers
            response.getheader.side_effect = headers.get
            response.read.return_value = HTML
            self.assertEqual(factory._fetch(), HTML)
            self.assertEqual(https.call_args.args, ("example.com",))
            self.assertEqual(connection.request.call_args.args, ("GET", "/"))
            connection.request.assert_called_once()
            connection.close.assert_called_once()

    def test_redirect_holds_without_following(self):
        with patch.object(factory, "HTTPSConnection") as https:
            connection = https.return_value
            response = connection.getresponse.return_value
            response.status = 302
            with self.assertRaisesRegex(factory.FactoryHold, "ORIGIN_RESPONSE_INVALID"):
                factory._fetch()
            connection.request.assert_called_once()
            response.read.assert_not_called()

    def test_independent_parser_rejects_ambiguous_title(self):
        self.assertEqual(factory._title(HTML), "Example Domain")
        with self.assertRaisesRegex(factory.FactoryHold, "HTML_TITLE_INVALID"):
            factory._title(HTML + b"<title>Other</title>")

    def test_recursive_population_is_not_stopped_with_no_direct_pids(self):
        with TemporaryDirectory() as temp:
            group = Path(temp)
            (group / "cgroup.events").write_text("populated 1\nfrozen 0\n")
            (group / "cgroup.procs").write_text("")
            self.assertEqual(factory._kernel_population(group), ("populated", []))

    def test_unconfirmed_systemd_policy_prevents_broker_and_stops_worker(self):
        real_stat = Path.stat
        directory = Path("/run/mf2-live-9001-ffffffffffff")
        cleaned = False

        def root(*argv, **_kwargs):
            nonlocal cleaned
            if argv[0] == "/usr/bin/rmdir":
                cleaned = True
            return SimpleNamespace(stdout=json.dumps(RESULT).encode())

        def stat(path, *args, **kwargs):
            if path == directory and not cleaned:
                return SimpleNamespace(st_uid=0, st_mode=0o40755)
            return real_stat(path, *args, **kwargs)

        fixture = Mock(return_value=HTML)
        manager_states = [{"LoadState": "not-found"}, {"ActiveState": "active", "PrivateNetwork": "no"},
                          {"ActiveState": "inactive", "MainPID": "0"}]
        with (TemporaryDirectory() as temp,
              patch.object(factory, "preflight", return_value={"pid1": "systemd"}),
              patch.object(factory, "uuid4", return_value=SimpleNamespace(hex="f" * 32)),
              patch.object(factory, "_root", side_effect=root) as host,
              patch.object(factory, "_manager", side_effect=manager_states),
              patch.object(factory, "_kernel_population", return_value=("removed", [])),
              patch.object(Path, "stat", new=stat),
              self.assertRaisesRegex(factory.FactoryHold, "FACTORY_SYSTEMD_P2_HOLD")):
            factory.execute(9001, Path(temp), broker_fetch=fixture)
        fixture.assert_not_called()
        host.assert_any_call(factory.CONTROL, "stop", directory.name + ".service", timeout=6)
        self.assertTrue(cleaned)


if __name__ == "__main__":
    unittest.main()
