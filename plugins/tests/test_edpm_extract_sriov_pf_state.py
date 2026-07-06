#!/usr/bin/env python3
# Copyright 2026 Red Hat, Inc.
# Licensed under the Apache License, Version 2.0

import importlib.util
import os
import unittest

FILTER_PATH = os.path.abspath(
    os.path.join(
        os.path.dirname(__file__),
        "..",
        "filter",
        "edpm_extract_sriov_pf_state.py",
    )
)


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "edpm_extract_sriov_pf_state", FILTER_PATH
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestExtractSriovPfState(unittest.TestCase):
    def setUp(self):
        self.mod = _load_module()

    def test_empty_or_non_dict(self):
        self.assertEqual(self.mod.extract_sriov_pf_state({}), {"interfaces": []})
        self.assertEqual(self.mod.extract_sriov_pf_state(None), {"interfaces": []})
        self.assertEqual(self.mod.extract_sriov_pf_state([]), {"interfaces": []})

    def test_strips_vfs_and_bonds_keeps_pf_ip_and_dispatch(self):
        dispatch = {
            "post-activation": '/usr/local/bin/edpm-vf-driver-bind --pf "$1"'
        }
        ipv4 = {"enabled": True, "address": [{"ip": "10.0.0.2"}]}
        state = {
            "dns-resolver": {"config": {"server": ["8.8.8.8"]}},
            "interfaces": [
                {
                    "name": "eno1",
                    "type": "ethernet",
                    "state": "up",
                    "mtu": 9000,
                    "ipv4": ipv4,
                    "dispatch": dispatch,
                    "ethernet": {
                        "sr-iov": {
                            "drivers-autoprobe": True,
                            "total-vfs": 2,
                            "vfs": [
                                {"id": 0, "trust": True},
                                {"id": 1, "trust": True},
                            ],
                        }
                    },
                },
                {
                    "name": "bond0",
                    "type": "bond",
                    "state": "up",
                    "link-aggregation": {
                        "mode": "active-backup",
                        "port": ["sriov:eno1:0", "sriov:eno1:1"],
                    },
                },
            ],
        }
        extracted = self.mod.extract_sriov_pf_state(state)
        self.assertEqual(
            extracted,
            {
                "interfaces": [
                    {
                        "name": "eno1",
                        "type": "ethernet",
                        "state": "up",
                        "mtu": 9000,
                        "ethernet": {
                            "sr-iov": {
                                "total-vfs": 2,
                                "drivers-autoprobe": True,
                            }
                        },
                        "ipv4": ipv4,
                        "dispatch": dispatch,
                    }
                ]
            },
        )

    def test_infers_total_vfs_from_vfs_ids(self):
        state = {
            "interfaces": [
                {
                    "name": "nic2",
                    "type": "ethernet",
                    "ethernet": {
                        "sr-iov": {
                            "vfs": [{"id": 0}, {"id": 3}],
                        }
                    },
                }
            ]
        }
        extracted = self.mod.extract_sriov_pf_state(state)
        self.assertEqual(
            extracted["interfaces"][0]["ethernet"]["sr-iov"]["total-vfs"], 4
        )

    def test_skips_zero_total_vfs_and_non_ethernet(self):
        state = {
            "interfaces": [
                {
                    "name": "eno1",
                    "type": "ethernet",
                    "ethernet": {"sr-iov": {"total-vfs": 0}},
                },
                {
                    "name": "br-ex",
                    "type": "ovs-bridge",
                    "ethernet": {"sr-iov": {"total-vfs": 2}},
                },
            ]
        }
        self.assertEqual(self.mod.extract_sriov_pf_state(state), {"interfaces": []})


if __name__ == "__main__":
    unittest.main()
