# -*- coding: utf-8 -*-
#
# This file is part of cepces.
#
# cepces is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# cepces is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with cepces.  If not, see <http://www.gnu.org/licenses/>.
#
import os
from configparser import ConfigParser

import pytest

from cepces.config import Configuration


def _configuration(**options: str) -> Configuration:
    parser = ConfigParser()
    parser["global"] = {
        "endpoint": "https://ca.test/CEP",
        "auth": "Anonymous",
        "type": "Policy",
        "poll_interval": "3600",
        "openssl_ciphers": "",
        **options,
    }
    return Configuration.from_parser(parser)


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, None),
        ({"renewal_key_file": ""}, None),
        (
            {"renewal_key_file": "~/key.pem"},
            os.path.expanduser("~/key.pem"),
        ),
    ],
)
def test_renewal_key_file(options: dict[str, str], expected: str | None):
    """renewal_key_file is optional and expands the home directory."""
    assert _configuration(**options).renewal_key_file == expected
