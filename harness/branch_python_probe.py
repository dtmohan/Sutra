"""Fixed unittest program staged by the branch-check host, run only in Seatbelt."""
import hashlib
import importlib
import json
from pathlib import Path
import resource
import sys
import unittest


class ObserveBranch(unittest.TestCase):
    def test_two_concrete_calls(self):
        # Bound CPU and scratch file size in addition to the outer wall timeout.
        for key, ceiling in ((resource.RLIMIT_CPU, 2), (resource.RLIMIT_FSIZE, 1024**2)):
            soft, hard = resource.getrlimit(key)
            limit = min([ceiling] + [n for n in (soft, hard) if n != resource.RLIM_INFINITY])
            resource.setrlimit(key, (limit, limit))
        root = Path(__file__).resolve().parents[1]
        # The packet is a JSON comment so the existing Python manifest binds its exact bytes.
        packet_bytes = (root / 'branch_packet.py').read_bytes()
        packet = json.loads(packet_bytes.decode('utf-8')[1:])
        for path, digest in packet['source_sha256'].items():
            self.assertEqual(hashlib.sha256((root / path).read_bytes()).hexdigest(), digest)

        def function(role):
            path, name = packet[role]
            module = importlib.import_module(Path(path).stem)
            self.assertEqual(Path(module.__file__).resolve(), root / path)
            value = getattr(module, name)
            self.assertEqual(Path(value.__code__.co_filename).resolve(), root / path)
            return value

        leaf_code = function('leaf').__code__
        caller = function('caller')
        observations = []
        for args in packet['inputs']:
            calls = 0

            def profile(frame, event, unused):
                nonlocal calls
                if event == 'call' and frame.f_code is leaf_code:
                    calls += 1

            sys.setprofile(profile)
            try:
                value = caller(*args)
            finally:
                sys.setprofile(None)
            self.assertIs(type(value), int)
            self.assertLessEqual(value.bit_length(), 128)
            observations.append({'calls': calls, 'return': value})

        print('SUTRA_BRANCH_OBSERVATION ' + json.dumps({
            'packet_sha256': hashlib.sha256(packet_bytes).hexdigest(),
            'inputs_observed': observations,
        }, sort_keys=True))
