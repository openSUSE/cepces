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
"""Signed renewal requests for AD CS.

A renewal is a CMS SignedData whose content is a PKCS#10 request that carries
the certificate being renewed in the szOID_RENEWAL_CERTIFICATE attribute. The
CMS is signed with that certificate's key (MS-WCCE 3.1.1.4.3.2.1).
"""

from typing import cast

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.serialization import pkcs7
from pyasn1.codec.der import decoder, encoder
from pyasn1.type import namedtype, tag, univ

RENEWAL_CERTIFICATE_OID = "1.3.6.1.4.1.311.13.1"

_SHA256_WITH_RSA_OID = "1.2.840.113549.1.1.11"
_Hash = hashes.SHA256 | hashes.SHA384 | hashes.SHA512
# ECDSA hash by curve size, as RFC 5480 recommends.
_ECDSA_HASHES: dict[int, tuple[type[_Hash], str]] = {
    256: (hashes.SHA256, "1.2.840.10045.4.3.2"),
    384: (hashes.SHA384, "1.2.840.10045.4.3.3"),
    521: (hashes.SHA512, "1.2.840.10045.4.3.4"),
}

RenewalKey = rsa.RSAPrivateKey | ec.EllipticCurvePrivateKey


# RFC 2986 structures. Fields copied unchanged from the original request are
# decoded as Any, which pyasn1 encodes back verbatim.
class _Attribute(univ.Sequence):
    componentType = namedtype.NamedTypes(
        namedtype.NamedType("type", univ.ObjectIdentifier()),
        namedtype.NamedType("values", univ.SetOf(componentType=univ.Any())),
    )


class _Attributes(univ.SetOf):
    componentType = _Attribute()
    # pyasn1 stubs don't type tagImplicitly
    tagSet = univ.SetOf.tagSet.tagImplicitly(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        tag.Tag(tag.tagClassContext, tag.tagFormatConstructed, 0)
    )


class _CertificationRequestInfo(univ.Sequence):
    componentType = namedtype.NamedTypes(
        namedtype.NamedType("version", univ.Integer()),
        namedtype.NamedType("subject", univ.Any()),
        namedtype.NamedType("subjectPKInfo", univ.Any()),
        namedtype.NamedType("attributes", _Attributes()),
    )


class _AlgorithmIdentifier(univ.Sequence):
    componentType = namedtype.NamedTypes(
        namedtype.NamedType("algorithm", univ.ObjectIdentifier()),
        namedtype.OptionalNamedType("parameters", univ.Null()),
    )


class _CertificationRequest(univ.Sequence):
    componentType = namedtype.NamedTypes(
        namedtype.NamedType("certificationRequestInfo", univ.Any()),
        namedtype.NamedType("signatureAlgorithm", _AlgorithmIdentifier()),
        namedtype.NamedType("signature", univ.BitString()),
    )


def load_renewal_key(path: str) -> RenewalKey:
    """Load the unencrypted PEM key used to sign renewals.

    :raise ValueError: if the file cannot be read or holds anything other than
                       an unencrypted RSA or EC private key.
    """
    try:
        with open(path, "rb") as key_file:
            key = serialization.load_pem_private_key(key_file.read(), None)
    except (OSError, ValueError, TypeError, UnsupportedAlgorithm) as error:
        raise ValueError(
            f"Cannot load the renewal key {path}: {error}"
        ) from error

    if not isinstance(key, (rsa.RSAPrivateKey, ec.EllipticCurvePrivateKey)):
        raise ValueError(f"The renewal key {path} is not an RSA or EC key.")

    return key


def _spki(key: rsa.RSAPublicKey | ec.EllipticCurvePublicKey) -> bytes:
    return key.public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )


def same_public_key(
    key: RenewalKey,
    item: x509.Certificate | x509.CertificateSigningRequest,
) -> bool:
    """Tell whether a certificate or request belongs to ``key``."""
    public_key = item.public_key()
    if not isinstance(
        public_key, (rsa.RSAPublicKey, ec.EllipticCurvePublicKey)
    ):
        return False
    return _spki(key.public_key()) == _spki(public_key)


def sign_renewal(
    csr: x509.CertificateSigningRequest,
    certificate: x509.Certificate,
    key: RenewalKey,
) -> bytes:
    """Return a DER CMS that renews ``certificate`` with ``csr``.

    ``key`` must belong to both ``certificate`` and ``csr``: it signs the
    request again after the renewal attribute is added, and signs the CMS.
    Use same_public_key() to check this first.
    """
    return (
        pkcs7.PKCS7SignatureBuilder()
        .set_data(_add_renewal_attribute(csr, certificate, key))
        .add_signer(certificate, key, _signature_algorithm(key)[0])
        # Binary keeps the DER content unchanged. Signed attributes are
        # optional, and Windows sends none in its renewal requests.
        .sign(
            serialization.Encoding.DER,
            [pkcs7.PKCS7Options.Binary, pkcs7.PKCS7Options.NoAttributes],
        )
    )


def _add_renewal_attribute(
    csr: x509.CertificateSigningRequest,
    certificate: x509.Certificate,
    key: RenewalKey,
) -> bytes:
    """Return ``csr`` with the renewal attribute added, signed again."""
    # The casts work around untyped pyasn1 stubs.
    info, _ = cast(
        tuple[_CertificationRequestInfo, bytes],
        decoder.decode(
            csr.tbs_certrequest_bytes, asn1Spec=_CertificationRequestInfo()
        ),
    )

    attribute = _Attribute()
    attribute["type"] = univ.ObjectIdentifier(RENEWAL_CERTIFICATE_OID)
    values = cast(univ.SetOf, attribute["values"])
    # AD CS compares this value with the certificate it issued, so it must
    # be the exact DER the CA signed.
    values[0] = univ.Any(certificate.public_bytes(serialization.Encoding.DER))
    attributes = cast(univ.SetOf, info["attributes"])
    attributes[len(attributes)] = attribute
    info_der = _der(info)

    hash_algorithm, oid = _signature_algorithm(key)
    algorithm = _AlgorithmIdentifier()
    algorithm["algorithm"] = univ.ObjectIdentifier(oid)
    if isinstance(key, rsa.RSAPrivateKey):
        algorithm["parameters"] = univ.Null("")
        signature = key.sign(info_der, padding.PKCS1v15(), hash_algorithm)
    else:
        signature = key.sign(info_der, ec.ECDSA(hash_algorithm))

    request = _CertificationRequest()
    request["certificationRequestInfo"] = univ.Any(info_der)
    request["signatureAlgorithm"] = algorithm
    request["signature"] = univ.BitString(hexValue=signature.hex())

    return _der(request)


def _signature_algorithm(key: RenewalKey) -> tuple[_Hash, str]:
    """Return the hash and the signature algorithm OID for ``key``."""
    if isinstance(key, rsa.RSAPrivateKey):
        return hashes.SHA256(), _SHA256_WITH_RSA_OID
    hash_class, oid = _ECDSA_HASHES.get(key.curve.key_size, _ECDSA_HASHES[256])
    return hash_class(), oid


def _der(value: univ.Sequence) -> bytes:
    """DER-encode ``value``; the pyasn1 stubs leave the result untyped."""
    return cast(bytes, encoder.encode(value))
