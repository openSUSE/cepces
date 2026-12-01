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
import base64
import datetime
import unittest
import logging
from pathlib import Path
from xml.etree import ElementTree
from unittest.mock import Mock, patch, PropertyMock
import pytest
import requests.exceptions
from cryptography import x509
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs7
from cryptography.x509.oid import AuthorityInformationAccessOID, NameOID
from cepces import Base
from cepces.core import RenewalConfigurationError, Service
from cepces.soap import auth as SOAPAuth
from cepces.soap.service import SOAPFault
from cepces.soap.types import Envelope
from cepces.wstep import NS_WST_SECEXT, PKCS7_VALUE_TYPE
from cepces.wstep.service import Service as WSTEPService
from cepces.xcep.types import GetPoliciesResponse

# GetPoliciesResponse with nil policies and CAs (no enrollment available)
GET_POLICIES_NIL_POLICIES_XML = b'<ns0:GetPoliciesResponse xmlns:ns0="http://schemas.microsoft.com/windows/pki/2009/01/enrollmentpolicy" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"><ns0:response><ns0:policyID>{F803BF1A-EB36-42A4-973C-AF4555EB8782}</ns0:policyID><ns0:policyFriendlyName>My PKI</ns0:policyFriendlyName><ns0:nextUpdateHours>1</ns0:nextUpdateHours><ns0:policiesNotChanged xsi:nil="true" /><ns0:policies xsi:nil="true" /></ns0:response><ns0:cAs xsi:nil="true" /><ns0:oIDs xsi:nil="true" /></ns0:GetPoliciesResponse>'  # noqa: E501

# GetPoliciesResponse with empty CAs list (cAs present but no cA children)
GET_POLICIES_EMPTY_CAS_XML = b'<ns0:GetPoliciesResponse xmlns:ns0="http://schemas.microsoft.com/windows/pki/2009/01/enrollmentpolicy" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"><ns0:response><ns0:policyID>{F803BF1A-EB36-42A4-973C-AF4555EB8782}</ns0:policyID><ns0:policyFriendlyName>My PKI</ns0:policyFriendlyName><ns0:nextUpdateHours>1</ns0:nextUpdateHours><ns0:policiesNotChanged xsi:nil="true" /><ns0:policies xsi:nil="true" /></ns0:response><ns0:cAs></ns0:cAs><ns0:oIDs xsi:nil="true" /></ns0:GetPoliciesResponse>'  # noqa: E501


class TestBase(unittest.TestCase):
    """Tests the Base class"""

    def test_default_logger(self):
        """Test with default logger"""
        base = Base()

        self.assertIsNotNone(base._logger)

    def test_supplied_logger(self):
        """Test with supplied logger"""
        logger = logging.getLogger("Test")
        base = Base(logger=logger)

        self.assertIsNotNone(base._logger)
        self.assertIs(base._logger, logger)


def test_service_templates_with_nil_policies():
    """Tests that Service.templates handles nil policies gracefully.

    When the AD CS server returns a GetPoliciesResponse with
    '<ns0:policies xsi:nil="true" />', accessing Service.templates
    should return None instead of raising TypeError.
    """
    # Parse the XML response with nil policies
    element = ElementTree.fromstring(GET_POLICIES_NIL_POLICIES_XML)
    policies_response = GetPoliciesResponse(element)

    # Create a mock Service that has the nil policies response
    mock_config = Mock()
    mock_config.endpoint_type = "Policy"
    mock_config.endpoint = "https://example.com/CEP"
    mock_config.auth = Mock()
    mock_config.cas = None
    mock_config.openssl_ciphers = None

    # We need to patch the XCEPService to avoid actual network calls
    # and return our nil policies response
    with (
        patch("cepces.core.XCEPService") as mock_xcep_class,
        patch("cepces.core.create_session"),
    ):
        mock_xcep = Mock()
        mock_xcep.get_policies.return_value = policies_response
        mock_xcep_class.return_value = mock_xcep

        service = Service(mock_config)

        # This should return None, but currently raises TypeError
        # because it tries to iterate over None
        templates = service.templates

        assert templates is None


def test_service_endpoints_with_nil_cas():
    """Tests that Service.endpoints handles nil CAs gracefully.

    When the AD CS server returns a GetPoliciesResponse with
    '<ns0:cAs xsi:nil="true" />', accessing Service.endpoints
    should return None instead of raising TypeError.
    """
    # Parse the XML response with nil CAs
    element = ElementTree.fromstring(GET_POLICIES_NIL_POLICIES_XML)
    policies_response = GetPoliciesResponse(element)

    # Create a mock Service that has the nil CAs response
    mock_config = Mock()
    mock_config.endpoint_type = "Policy"
    mock_config.endpoint = "https://example.com/CEP"
    mock_config.auth = Mock()
    mock_config.cas = None
    mock_config.openssl_ciphers = None

    with (
        patch("cepces.core.XCEPService") as mock_xcep_class,
        patch("cepces.core.create_session"),
    ):
        mock_xcep = Mock()
        mock_xcep.get_policies.return_value = policies_response
        mock_xcep_class.return_value = mock_xcep

        service = Service(mock_config)

        # This should return None, but currently raises TypeError
        # because it tries to iterate over None
        endpoints = service.endpoints

        assert endpoints is None


def test_service_endpoints_with_empty_cas():
    """Tests that Service.endpoints handles an empty CAs list gracefully.

    When the AD CS server returns a GetPoliciesResponse with an empty
    '<ns0:cAs>' element (no <cA> children), accessing Service.endpoints
    should return None instead of raising IndexError.
    """
    element = ElementTree.fromstring(GET_POLICIES_EMPTY_CAS_XML)
    policies_response = GetPoliciesResponse(element)

    mock_config = Mock()
    mock_config.endpoint_type = "Policy"
    mock_config.endpoint = "https://example.com/CEP"
    mock_config.auth = Mock()
    mock_config.cas = None
    mock_config.openssl_ciphers = None

    with (
        patch("cepces.core.XCEPService") as mock_xcep_class,
        patch("cepces.core.create_session"),
    ):
        mock_xcep = Mock()
        mock_xcep.get_policies.return_value = policies_response
        mock_xcep_class.return_value = mock_xcep

        service = Service(mock_config)

        endpoints = service.endpoints

        assert endpoints is None


def _make_ca_uri(uri: str, priority: int = 1) -> Mock:
    """Build a mock CertificateAuthorityURI advertising Kerberos auth."""
    ca_uri = Mock()
    ca_uri.id = "Kerberos"
    ca_uri.uri = uri
    ca_uri.priority = priority
    ca_uri.renewal_only = False
    return ca_uri


def _make_ca(uris: list[Mock]) -> Mock:
    """Build a mock CertificateAuthority with the given CES URIs."""
    ca = Mock()
    ca.uris = uris
    return ca


def _make_service_with_cas(cep_endpoint: str, cas: list[Mock]) -> Service:
    """Return a Policy-mode Service whose policy response has the given CAs."""
    mock_config = Mock()
    mock_config.endpoint_type = "Policy"
    mock_config.endpoint = cep_endpoint
    mock_config.auth = Mock(spec=SOAPAuth.TransportGSSAPIAuthentication)
    mock_config.cas = None
    mock_config.openssl_ciphers = None

    with (
        patch("cepces.core.XCEPService") as mock_xcep_class,
        patch("cepces.core.create_session"),
    ):
        mock_xcep = Mock()
        mock_policies = Mock()
        mock_policies.cas = cas
        mock_xcep.get_policies.return_value = mock_policies
        mock_xcep_class.return_value = mock_xcep

        service = Service(mock_config)

    return service


def test_service_endpoints_prefers_same_host_as_cep():
    """When multiple CAs are advertised, endpoints on the same host as the
    configured CEP endpoint are sorted first, preserving the administrator's
    CA affinity (see GitHub issue openSUSE/cepces#111), while endpoints on
    other hosts remain available as fallback.
    """
    ca1 = _make_ca([_make_ca_uri("https://sca-02.local/Sub-CA-02_CES/svc")])
    ca2 = _make_ca([_make_ca_uri("https://sca-01.local/Sub-CA-01_CES/svc")])

    service = _make_service_with_cas(
        "https://sca-01.local/ADPolicyProvider_CEP_Kerberos/service.svc/CEP",
        [ca1, ca2],
    )

    endpoints = service.endpoints

    assert endpoints is not None
    assert [e.url for e in endpoints] == [
        "https://sca-01.local/Sub-CA-01_CES/svc",
        "https://sca-02.local/Sub-CA-02_CES/svc",
    ]


def test_service_endpoints_falls_back_when_no_host_matches():
    """When no CES endpoint shares a host with the CEP endpoint, all
    endpoints are returned, preserving the pre-fix behaviour.
    """
    ca1 = _make_ca(
        [_make_ca_uri("https://sca-02.local/Sub-CA-02_CES/svc", priority=2)]
    )
    ca2 = _make_ca(
        [_make_ca_uri("https://sca-01.local/Sub-CA-01_CES/svc", priority=1)]
    )

    service = _make_service_with_cas(
        "https://cep.local/ADPolicyProvider_CEP_Kerberos/service.svc/CEP",
        [ca1, ca2],
    )

    endpoints = service.endpoints

    assert endpoints is not None
    assert [e.url for e in endpoints] == [
        "https://sca-01.local/Sub-CA-01_CES/svc",
        "https://sca-02.local/Sub-CA-02_CES/svc",
    ]


def test_service_endpoints_single_ca_unchanged():
    """A single CA on a different host than CEP is still returned."""
    ca = _make_ca([_make_ca_uri("https://sca-02.local/Sub-CA-02_CES/svc")])

    service = _make_service_with_cas(
        "https://sca-01.local/ADPolicyProvider_CEP_Kerberos/service.svc/CEP",
        [ca],
    )

    endpoints = service.endpoints

    assert endpoints is not None
    assert [e.url for e in endpoints] == [
        "https://sca-02.local/Sub-CA-02_CES/svc"
    ]


def test_service_endpoints_same_host_sorted_by_priority():
    """Same-host endpoints are sorted by priority after host preference."""
    ca1 = _make_ca(
        [_make_ca_uri("https://sca-01.local/CA-High/svc", priority=5)]
    )
    ca2 = _make_ca(
        [_make_ca_uri("https://sca-01.local/CA-Low/svc", priority=1)]
    )

    service = _make_service_with_cas(
        "https://sca-01.local/CEP_Kerberos/service.svc/CEP",
        [ca1, ca2],
    )

    endpoints = service.endpoints

    assert endpoints is not None
    assert [e.url for e in endpoints] == [
        "https://sca-01.local/CA-Low/svc",
        "https://sca-01.local/CA-High/svc",
    ]


def test_service_endpoints_unparseable_cep_falls_back():
    """When the CEP endpoint has no parseable hostname, all endpoints are
    returned sorted by priority alone.
    """
    ca1 = _make_ca(
        [_make_ca_uri("https://sca-02.local/CA-02/svc", priority=2)]
    )
    ca2 = _make_ca(
        [_make_ca_uri("https://sca-01.local/CA-01/svc", priority=1)]
    )

    service = _make_service_with_cas("/local/path/to/CEP", [ca1, ca2])

    endpoints = service.endpoints

    assert endpoints is not None
    assert [e.url for e in endpoints] == [
        "https://sca-01.local/CA-01/svc",
        "https://sca-02.local/CA-02/svc",
    ]


def test_service_certificate_chain_with_empty_cas():
    """Tests that Service.certificate_chain handles an empty CAs list.

    When the AD CS server returns a GetPoliciesResponse with an empty
    '<ns0:cAs>' element (no <cA> children), accessing Service.certificate_chain
    should return None instead of raising IndexError.  This is the crash
    reported in https://github.com/openSUSE/cepces/issues/8 for multi-forest
    AD setups.
    """
    element = ElementTree.fromstring(GET_POLICIES_EMPTY_CAS_XML)
    policies_response = GetPoliciesResponse(element)

    mock_config = Mock()
    mock_config.endpoint_type = "Policy"
    mock_config.endpoint = "https://example.com/CEP"
    mock_config.auth = Mock()
    mock_config.cas = None
    mock_config.openssl_ciphers = None

    with (
        patch("cepces.core.XCEPService") as mock_xcep_class,
        patch("cepces.core.create_session"),
    ):
        mock_xcep = Mock()
        mock_xcep.get_policies.return_value = policies_response
        mock_xcep_class.return_value = mock_xcep

        service = Service(mock_config)

        chain = service.certificate_chain

        assert chain is None


# ---------------------------------------------------------------------------
# Helper for _resolve_chain tests
# ---------------------------------------------------------------------------

_AIA_URI = "http://ca.example.com/root.crt"


def _make_test_chain():
    """Generate a root CA + leaf cert pair for _resolve_chain tests.

    Returns (root_cert, root_pem, root_der, leaf_cert, leaf_pem, leaf_der).
    The leaf has an AIA extension pointing to _AIA_URI.
    """
    now = datetime.datetime.now(datetime.timezone.utc)
    later = now + datetime.timedelta(days=365)

    root_key = rsa.generate_private_key(
        public_exponent=65537,
        key_size=2048,
        backend=default_backend(),
    )
    root_name = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "Test Root CA")]
    )
    root_cert = (
        x509.CertificateBuilder()
        .subject_name(root_name)
        .issuer_name(root_name)
        .public_key(root_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(later)
        .add_extension(
            x509.BasicConstraints(ca=True, path_length=None),
            critical=True,
        )
        .sign(root_key, hashes.SHA256(), default_backend())
    )
    root_pem = root_cert.public_bytes(serialization.Encoding.PEM)
    root_der = root_cert.public_bytes(serialization.Encoding.DER)

    leaf_key = rsa.generate_private_key(
        public_exponent=65537,
        key_size=2048,
        backend=default_backend(),
    )
    leaf_name = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "Test Leaf")]
    )
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(leaf_name)
        .issuer_name(root_name)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(later)
        .add_extension(
            x509.AuthorityInformationAccess(
                [
                    x509.AccessDescription(
                        AuthorityInformationAccessOID.CA_ISSUERS,
                        x509.UniformResourceIdentifier(_AIA_URI),
                    ),
                ]
            ),
            critical=False,
        )
        .sign(root_key, hashes.SHA256(), default_backend())
    )
    leaf_pem = leaf_cert.public_bytes(serialization.Encoding.PEM)
    leaf_der = leaf_cert.public_bytes(serialization.Encoding.DER)

    return root_cert, root_pem, root_der, leaf_cert, leaf_pem, leaf_der


def _make_service_with_mock_session():
    """Return (service, mock_session) with XCEPService and session patched."""
    mock_config = Mock()
    mock_config.endpoint_type = "Policy"
    mock_config.endpoint = "https://example.com/CEP"
    mock_config.auth = Mock()
    mock_config.cas = None
    mock_config.openssl_ciphers = None

    mock_session = Mock()

    with (
        patch("cepces.core.XCEPService") as mock_xcep_class,
        patch("cepces.core.create_session", return_value=mock_session),
    ):
        mock_xcep = Mock()
        mock_xcep.get_policies.return_value = Mock()
        mock_xcep_class.return_value = mock_xcep

        service = Service(mock_config)

    return service, mock_session


# ---------------------------------------------------------------------------
# _resolve_chain tests
# ---------------------------------------------------------------------------


def test_resolve_chain_pem_string_self_signed():
    """_resolve_chain accepts a PEM string (the line-202 call-site format)."""
    root_cert, root_pem, _root_der, *_ = _make_test_chain()
    service, _ = _make_service_with_mock_session()

    result = service._resolve_chain(root_pem.decode())

    assert len(result) == 1
    assert result[0].subject == root_cert.subject


def test_resolve_chain_pem_bytes_self_signed():
    """_resolve_chain accepts PEM bytes."""
    root_cert, root_pem, _root_der, *_ = _make_test_chain()
    service, _ = _make_service_with_mock_session()

    result = service._resolve_chain(root_pem)

    assert len(result) == 1
    assert result[0].subject == root_cert.subject


def test_resolve_chain_der_bytes_self_signed():
    """_resolve_chain accepts raw DER bytes for a self-signed cert."""
    root_cert, _root_pem, root_der, *_ = _make_test_chain()
    service, _ = _make_service_with_mock_session()

    result = service._resolve_chain(root_der)

    assert len(result) == 1
    assert result[0].subject == root_cert.subject


def test_resolve_chain_self_signed_stops_recursion():
    """_resolve_chain stops at a self-signed cert without any HTTP call."""
    _root_cert, root_pem, _root_der, *_ = _make_test_chain()
    service, mock_session = _make_service_with_mock_session()

    service._resolve_chain(root_pem)

    mock_session.get.assert_not_called()


def test_resolve_chain_aia_with_pem_response():
    """_resolve_chain follows AIA and handles a PEM-encoded intermediate."""
    root_cert, root_pem, _root_der, leaf_cert, leaf_pem, _ = _make_test_chain()
    service, mock_session = _make_service_with_mock_session()

    mock_response = Mock()
    mock_response.content = root_pem
    mock_session.get.return_value = mock_response

    result = service._resolve_chain(leaf_pem)

    mock_session.get.assert_called_once_with(_AIA_URI)
    assert len(result) == 2
    assert result[0].subject == leaf_cert.subject
    assert result[1].subject == root_cert.subject


def test_resolve_chain_aia_with_der_response():
    """_resolve_chain follows AIA and handles a DER-encoded intermediate.

    This is the bug from https://github.com/openSUSE/cepces/issues/46:
    using r.content (bytes) instead of r.text (str) preserves binary DER.
    """
    root_cert, _root_pem, root_der, leaf_cert, leaf_pem, _ = _make_test_chain()
    service, mock_session = _make_service_with_mock_session()

    mock_response = Mock()
    mock_response.content = root_der
    mock_session.get.return_value = mock_response

    result = service._resolve_chain(leaf_pem)

    mock_session.get.assert_called_once_with(_AIA_URI)
    assert len(result) == 2
    assert result[0].subject == leaf_cert.subject
    assert result[1].subject == root_cert.subject


# ---------------------------------------------------------------------------
# _request_cep failover tests
# ---------------------------------------------------------------------------


def _make_service_for_failover():
    """Return a Service in Policy mode without mocking endpoints."""
    mock_config = Mock()
    mock_config.endpoint_type = "Policy"
    mock_config.endpoint = "https://example.com/CEP"
    mock_config.auth = Mock()
    mock_config.cas = None
    mock_config.openssl_ciphers = None

    with (
        patch("cepces.core.XCEPService") as mock_xcep_class,
        patch("cepces.core.create_session"),
    ):
        mock_xcep = Mock()
        mock_xcep.get_policies.return_value = Mock()
        mock_xcep_class.return_value = mock_xcep

        service = Service(mock_config)

    return service, mock_config


def _make_endpoint(url: str) -> Mock:
    ep = Mock()
    ep.url = url
    ep.renewal_only = False
    return ep


def test_request_cep_failover_to_second_endpoint():
    """_request_cep retries the next endpoint when the first fails."""
    service, _mock_config = _make_service_for_failover()

    ep1 = _make_endpoint("https://ces1.example.com/CES")
    ep2 = _make_endpoint("https://ces2.example.com/CES")
    mock_response = Mock()

    connection_error = requests.exceptions.ConnectionError("refused")

    with (
        patch.object(
            type(service), "endpoints", new_callable=PropertyMock
        ) as mock_endpoints,
        patch.object(service, "_request_ces") as mock_request_ces,
    ):
        mock_endpoints.return_value = [ep1, ep2]
        mock_request_ces.side_effect = [connection_error, mock_response]

        result = service._request_cep(Mock())

    assert result is mock_response
    assert mock_request_ces.call_count == 2


def test_request_cep_all_endpoints_fail():
    """_request_cep re-raises the last exception when all endpoints fail."""
    service, _mock_config = _make_service_for_failover()

    ep1 = _make_endpoint("https://ces1.example.com/CES")
    ep2 = _make_endpoint("https://ces2.example.com/CES")

    error1 = requests.exceptions.ConnectionError("refused ces1")
    error2 = requests.exceptions.ConnectionError("refused ces2")

    with (
        patch.object(
            type(service), "endpoints", new_callable=PropertyMock
        ) as mock_endpoints,
        patch.object(service, "_request_ces") as mock_request_ces,
    ):
        mock_endpoints.return_value = [ep1, ep2]
        mock_request_ces.side_effect = [error1, error2]

        raised = None
        try:
            service._request_cep(Mock())
        except requests.exceptions.ConnectionError as e:
            raised = e

    assert raised is error2
    assert mock_request_ces.call_count == 2


def test_request_cep_soap_fault_does_not_failover():
    """_request_cep propagates SOAPFault without trying next endpoint."""
    service, _mock_config = _make_service_for_failover()

    ep1 = _make_endpoint("https://ces1.example.com/CES")
    ep2 = _make_endpoint("https://ces2.example.com/CES")

    mock_fault = Mock()
    mock_fault.code.value = "env:Receiver"
    mock_fault.code.subcode = None
    mock_fault.reason.text = "Request denied"

    with (
        patch.object(
            type(service), "endpoints", new_callable=PropertyMock
        ) as mock_endpoints,
        patch.object(service, "_request_ces") as mock_request_ces,
    ):
        mock_endpoints.return_value = [ep1, ep2]
        mock_request_ces.side_effect = SOAPFault(mock_fault)

        raised = None
        try:
            service._request_cep(Mock())
        except SOAPFault as e:
            raised = e

    assert raised is not None
    assert mock_request_ces.call_count == 1


def test_request_cep_single_endpoint_success():
    """_request_cep returns the response when the single endpoint succeeds."""
    service, _mock_config = _make_service_for_failover()

    ep = _make_endpoint("https://ces1.example.com/CES")
    mock_response = Mock()

    with (
        patch.object(
            type(service), "endpoints", new_callable=PropertyMock
        ) as mock_endpoints,
        patch.object(service, "_request_ces") as mock_request_ces,
    ):
        mock_endpoints.return_value = [ep]
        mock_request_ces.return_value = mock_response

        result = service._request_cep(Mock())

    assert result is mock_response
    assert mock_request_ces.call_count == 1


def test_request_cep_no_endpoints_returns_none():
    """_request_cep returns None when no endpoints match."""
    service, _mock_config = _make_service_for_failover()

    with patch.object(
        type(service), "endpoints", new_callable=PropertyMock
    ) as mock_endpoints:
        mock_endpoints.return_value = []

        result = service._request_cep(Mock())

    assert result is None


def _renewal_material(
    tmp_path: Path,
) -> tuple[rsa.RSAPrivateKey, x509.Certificate, str]:
    """Return a key, a certificate for it, and the key's PEM file path."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "host.test")])
    start = datetime.datetime(2026, 1, 1)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(start)
        .not_valid_after(start + datetime.timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "key.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return key, certificate, str(path)


def _renewal_csr(key: rsa.RSAPrivateKey) -> x509.CertificateSigningRequest:
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "host.test")])
    return (
        x509.CertificateSigningRequestBuilder()
        .subject_name(name)
        .sign(key, hashes.SHA256())
    )


def _sent_renewal_request(
    renewal_key_file: str | None,
    csr: x509.CertificateSigningRequest,
    renewal_of: x509.Certificate | None,
) -> bytes | None:
    """Return the signed renewal request that Service.request sends."""
    service, mock_config = _make_service_for_failover()
    mock_config.renewal_key_file = renewal_key_file

    with patch.object(service, "_request_cep") as mock_request_cep:
        service.request(csr, renewal_of=renewal_of)

    # renewal_of implies renew, which keeps renewal-only endpoints eligible.
    assert mock_request_cep.call_args.args[1] is (renewal_of is not None)
    return mock_request_cep.call_args.kwargs["renewal_request"]


def test_request_signs_renewal_with_matching_key(tmp_path: Path):
    """A renewal is signed when the key matches the certificate and CSR."""
    key, certificate, path = _renewal_material(tmp_path)

    renewal_request = _sent_renewal_request(
        path, _renewal_csr(key), certificate
    )

    assert renewal_request is not None
    certificates = pkcs7.load_der_pkcs7_certificates(renewal_request)
    assert certificates == [certificate]


@pytest.mark.parametrize(
    ("configured", "renewal"),
    [(False, True), (True, False)],
    ids=["renewal_key_file unset", "new enrollment"],
)
def test_request_is_sent_as_before(
    tmp_path: Path, configured: bool, renewal: bool
):
    """Without renewal_key_file, or for a new enrollment, nothing changes."""
    key, certificate, path = _renewal_material(tmp_path)

    renewal_request = _sent_renewal_request(
        path if configured else None,
        _renewal_csr(key),
        certificate if renewal else None,
    )

    assert renewal_request is None


def test_request_with_key_of_another_certificate_is_new_request(
    tmp_path: Path,
):
    """A key that does not belong to the certificate is not used."""
    _key, certificate, _path = _renewal_material(tmp_path / "a")
    other_key, _other, other_path = _renewal_material(tmp_path / "b")

    renewal_request = _sent_renewal_request(
        other_path, _renewal_csr(other_key), certificate
    )

    assert renewal_request is None


def test_request_rekey_is_new_request(tmp_path: Path):
    """On rekey the CSR has a new key, so a new request is sent."""
    _key, certificate, path = _renewal_material(tmp_path)
    new_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    renewal_request = _sent_renewal_request(
        path, _renewal_csr(new_key), certificate
    )

    assert renewal_request is None


def test_request_with_unreadable_renewal_key_raises(tmp_path: Path):
    """An unusable renewal key is a configuration error."""
    key, certificate, _path = _renewal_material(tmp_path)

    with pytest.raises(RenewalConfigurationError):
        _sent_renewal_request(
            str(tmp_path / "missing.pem"), _renewal_csr(key), certificate
        )


def test_request_ces_sends_renewal_request_as_pkcs7_token():
    """A renewal request goes on the wire as a base64 PKCS#7 token."""
    mock_config = Mock()
    mock_config.endpoint_type = "Enrollment"
    mock_config.endpoint = "https://ces.example.com/CES"
    mock_config.cas = True
    mock_config.openssl_ciphers = None
    with patch("cepces.core.create_session"):
        service = Service(mock_config)

    sent: list[Envelope] = []

    def capture(_service: WSTEPService, envelope: Envelope) -> Envelope:
        sent.append(envelope)
        raise requests.exceptions.ConnectionError("not sent")

    with patch.object(WSTEPService, "send", autospec=True) as mock_send:
        mock_send.side_effect = capture
        with pytest.raises(requests.exceptions.ConnectionError):
            service._request_ces(Mock(), b"renewal request")

    assert sent[0].element is not None
    token = sent[0].element.find(f".//{{{NS_WST_SECEXT}}}BinarySecurityToken")
    assert token is not None
    assert token.get("ValueType") == PKCS7_VALUE_TYPE
    assert token.text is not None
    assert base64.b64decode(token.text) == b"renewal request"
