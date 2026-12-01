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
import datetime
from collections.abc import Callable
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
from cryptography.hazmat.primitives.serialization import pkcs7
from cryptography.x509.oid import NameOID

from cepces.renewal import (
    RENEWAL_CERTIFICATE_OID,
    RenewalKey,
    _add_renewal_attribute,
    load_renewal_key,
    sign_renewal,
)

CHALLENGE_OID = x509.ObjectIdentifier("1.2.840.113549.1.9.7")


def _rsa_key() -> RenewalKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _ec_key() -> RenewalKey:
    return ec.generate_private_key(ec.SECP256R1())


def _ec384_key() -> RenewalKey:
    return ec.generate_private_key(ec.SECP384R1())


def _certificate(key: RenewalKey) -> x509.Certificate:
    """Return a certificate with CDP URIs as AD CS issues them."""
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "host.test")])
    start = datetime.datetime(2026, 1, 1)
    cdp = x509.CRLDistributionPoints(
        [
            x509.DistributionPoint(
                [
                    x509.UniformResourceIdentifier(
                        "ldap:///CN=TEST-CA,CN=HOST,CN=CDP"
                    ),
                    x509.UniformResourceIdentifier("http://HOST.test/ca.crl"),
                ],
                None,
                None,
                None,
            )
        ]
    )
    return (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(42)
        .not_valid_before(start)
        .not_valid_after(start + datetime.timedelta(days=30))
        .add_extension(cdp, critical=False)
        .sign(key, hashes.SHA256())
    )


def _csr(key: RenewalKey) -> x509.CertificateSigningRequest:
    return (
        x509.CertificateSigningRequestBuilder()
        .subject_name(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "host.test")])
        )
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("host.test")]),
            critical=False,
        )
        .add_attribute(CHALLENGE_OID, b"secret")
        .sign(key, hashes.SHA256())
    )


def _carries_certificate(
    csr: x509.CertificateSigningRequest, certificate: x509.Certificate
) -> bool:
    """Tell whether ``csr`` carries ``certificate`` byte for byte."""
    oid = x509.ObjectIdentifier(RENEWAL_CERTIFICATE_OID)
    csr.attributes.get_attribute_for_oid(oid)  # raises if absent
    # cryptography returns a SEQUENCE value without its tag and length, so
    # look for the complete DER in the signed request info instead.
    certificate_der = certificate.public_bytes(serialization.Encoding.DER)
    return csr.tbs_certrequest_bytes.count(certificate_der) == 1


@pytest.mark.parametrize(
    ("make_key", "hash_name"),
    [(_rsa_key, "sha256"), (_ec_key, "sha256"), (_ec384_key, "sha384")],
)
def test_add_renewal_attribute(
    make_key: Callable[[], RenewalKey], hash_name: str
) -> None:
    key = make_key()
    certificate = _certificate(key)
    csr = _csr(key)

    renewed = x509.load_der_x509_csr(
        _add_renewal_attribute(csr, certificate, key)
    )

    assert renewed.is_signature_valid
    assert renewed.signature_hash_algorithm is not None
    assert renewed.signature_hash_algorithm.name == hash_name
    assert renewed.subject == csr.subject
    assert list(renewed.extensions) == list(csr.extensions)
    assert renewed.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ) == csr.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    assert (
        renewed.attributes.get_attribute_for_oid(CHALLENGE_OID).value
        == b"secret"
    )
    assert _carries_certificate(renewed, certificate)


def test_sign_renewal() -> None:
    key = _rsa_key()
    certificate = _certificate(key)
    csr = _csr(key)

    renewal = sign_renewal(csr, certificate, key)

    assert pkcs7.load_der_pkcs7_certificates(renewal) == [certificate]
    # RSA signatures are deterministic, so the attributed request can be
    # rebuilt and found unchanged in the CMS content.
    assert _add_renewal_attribute(csr, certificate, key) in renewal


def test_load_renewal_key_errors(tmp_path: Path) -> None:
    encrypted = tmp_path / "encrypted.pem"
    encrypted.write_bytes(
        _rsa_key().private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(b"pin"),
        )
    )
    unsupported = tmp_path / "ed25519.pem"
    unsupported.write_bytes(
        ed25519.Ed25519PrivateKey.generate().private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )

    for path in (tmp_path / "missing.pem", encrypted, unsupported):
        with pytest.raises(ValueError):
            load_renewal_key(str(path))
