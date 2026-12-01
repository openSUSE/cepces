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
# pylint: disable=invalid-name,no-self-use
"""Module containing core classes and functionality."""

from urllib.parse import urlparse
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import dsa
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import AuthorityInformationAccessOID
import requests
from cepces import Base
from cepces.config import Configuration
from cepces.http import create_session
from cepces.xcep.service import Service as XCEPService
from cepces.wstep.service import Service as WSTEPService


class PartialChainError(RuntimeError):
    """Error raised when a complete certificate chain cannot be retrieved."""

    def __init__(self, msg: str | Exception, result: list[x509.Certificate]):
        super().__init__(msg)
        self._result = result

    @property
    def result(self) -> list[x509.Certificate]:
        """Return the result so far."""
        return self._result


class RenewalConfigurationError(RuntimeError):
    """Error raised when the configured renewal key cannot be used."""


class Service(Base):
    """Main service."""

    class Endpoint(Base):
        """Internal class representing potential endpoints."""

        def __init__(
            self, url: str, priority: int, renewal_only: bool
        ) -> None:
            super().__init__()

            self._url = url
            self._priority = priority
            self._renewal_only = renewal_only

        @property
        def url(self) -> str:
            """Get the URL."""
            return self._url

        @property
        def priority(self) -> int:
            """Get the priority."""
            return self._priority

        @property
        def renewal_only(self) -> bool:
            """Can this endpoint be used only for renewals?"""
            return self._renewal_only

        def __str__(self) -> str:
            return self.url

    def __init__(self, config: Configuration) -> None:
        super().__init__()

        self._config = config
        self._session = create_session(config.openssl_ciphers)
        self._xcep: XCEPService | None

        if config.endpoint is None:
            raise RuntimeError("Configuration endpoint is required")

        if config.endpoint_type == "Policy":
            self._xcep = XCEPService(
                endpoint=config.endpoint,
                auth=config.auth,
                capath=config.cas,
                openssl_ciphers=config.openssl_ciphers,
            )

            # Eagerly load the policy response.
            self._policies = self._xcep.get_policies()
        elif config.endpoint_type == "Enrollment":
            self._xcep = None
            self._ces = WSTEPService(
                endpoint=config.endpoint,
                auth=config.auth,
                capath=config.cas,
                openssl_ciphers=config.openssl_ciphers,
            )

    @property
    def templates(self) -> list[str] | None:
        """Retrieve a list of available templates.

        Returns None if no policy endpoint is used or if no policies are
        available (e.g., when the server returns xsi:nil="true" for policies).
        """
        if self._xcep is None:
            return None

        response = self._policies.response
        if response is None:
            return None

        policies = response.policies
        if policies is None:
            return None

        templates: list[str] = []

        for policy in policies:
            templates.append(policy.attributes.common_name)

        return templates

    @property
    def poll_interval(self) -> str | None:
        """Get the poll interval from configuration."""
        return self._config.poll_interval

    @property
    def endpoints(self) -> list["Service.Endpoint"] | None:
        """Retrieves a list of WSTEP suitable endpoints.

        Returns None if no policy endpoint is used or if no CAs are available
        (e.g., when the server returns xsi:nil="true" for cAs).

        When CEP advertises CES endpoints on multiple hosts, endpoints on the
        same host as the configured CEP endpoint are sorted first. This
        honours the administrator's CA choice (expressed via the CEP server)
        while keeping cross-host endpoints available as last-resort fallback
        for the failover loop in _request_cep.
        """
        if self._xcep is None:
            return None

        cas = self._policies.cas
        if not cas:
            return None

        config = self._config
        cep_host = urlparse(config.endpoint).hostname
        endpoints: list[Service.Endpoint] = []

        for ca in cas:
            for uri in [x for x in ca.uris if x.id in Configuration.AUTH_MAP]:
                if isinstance(config.auth, Configuration.AUTH_MAP[uri.id]):
                    if (
                        uri.uri is None
                        or uri.priority is None
                        or uri.renewal_only is None
                    ):
                        continue

                    uri_str: str = uri.uri
                    endpoint = Service.Endpoint(
                        uri_str,
                        uri.priority,
                        uri.renewal_only,
                    )
                    endpoints.append(endpoint)

        return sorted(
            endpoints,
            key=lambda ep: (
                urlparse(ep.url).hostname != cep_host,
                ep.priority,
            ),
        )

    @property
    def certificate_chain(
        self, index: int = 0
    ) -> list[x509.Certificate] | None:
        """Get the complete certification authority chain.

        This retrieves the certificate from the issuing endpoint service, and
        then uses the AIA information to retrieve the rest of the chain.

        This is only implemented for Policy endpoints. Returns None otherwise,
        or if no CAs are available (e.g., when the server returns
        xsi:nil="true" for cAs).

        :raise PartialChainError: if no AIA is found, or the complete chain
                                  cannot be retrieved. The exception contains
                                  the partial result.
        """
        if self._xcep is None:
            return None

        cas = self._policies.cas
        if not cas:
            return None

        # Get the first certificate. Since is (or at least always should) be
        # securely retrieved over a secure channel, only verify subsequent
        # certificates.
        data = cas[index].certificate

        return list(reversed(self._resolve_chain(data)))

    def _request_ces(
        self,
        csr: x509.CertificateSigningRequest,
        renewal_request: bytes | None = None,
    ) -> "WSTEPService.Response | None":
        """Request a certificate from a CES endpoint.

        The signed renewal request is sent instead of the CSR when given.
        """
        if renewal_request is not None:
            response = self._ces.request_renewal(renewal_request)
        else:
            csr_bytes = csr.public_bytes(serialization.Encoding.PEM)
            csr_raw = csr_bytes.decode("utf-8").strip()
            response = self._ces.request(csr_raw)

        # There should only be one response, as we only send one request.
        if response:
            # Convert to proper certificate, if possible.
            r = response[0]

            if r.token:
                pem = r.token.encode()
                cert = x509.load_pem_x509_certificate(pem, default_backend())
                r.token = cert

            return r
        return None

    def _request_cep(
        self,
        csr: x509.CertificateSigningRequest,
        renew: bool = False,
        renewal_request: bytes | None = None,
    ) -> "WSTEPService.Response | None":
        """Request a certificate with a CSR through a CEP endpoint.

        The signed renewal request is sent instead of the CSR when given.
        """
        candidates = [
            ep
            for ep in (self.endpoints or [])
            if renew and ep.renewal_only or not ep.renewal_only
        ]

        if not candidates:
            return None

        last_error: requests.exceptions.RequestException | None = None

        for endpoint in candidates:
            self._logger.debug("Trying CES endpoint: %s", endpoint.url)
            self._ces = WSTEPService(
                endpoint=str(endpoint),
                auth=self._config.auth,
                capath=self._config.cas,
                openssl_ciphers=self._config.openssl_ciphers,
            )
            try:
                return self._request_ces(csr, renewal_request)
            except requests.exceptions.RequestException as e:
                last_error = e
                self._logger.warning(
                    "CES endpoint %s failed: %s", endpoint.url, e
                )

        assert last_error is not None
        raise last_error

    def request(
        self,
        csr: x509.CertificateSigningRequest,
        renew: bool = False,
        renewal_of: x509.Certificate | None = None,
    ) -> "WSTEPService.Response | None":
        """Request a certificate with a CSR.

        ``renewal_of`` is the certificate being renewed, and implies ``renew``.
        When a renewal key is configured and belongs to both that certificate
        and the CSR, the request is sent as a renewal signed with that key.
        Otherwise it is sent as a new request, as before.

        :raise RenewalConfigurationError: if the renewal key cannot be used.
        """
        renewal_request = None
        if renewal_of is not None:
            renew = True
            renewal_request = self._signed_renewal(csr, renewal_of)

        if self._xcep:
            return self._request_cep(
                csr, renew, renewal_request=renewal_request
            )
        else:
            return self._request_ces(csr, renewal_request)

    def _signed_renewal(
        self,
        csr: x509.CertificateSigningRequest,
        certificate: x509.Certificate,
    ) -> bytes | None:
        """Return the renewal request, or None to send a new request."""
        path = self._config.renewal_key_file
        if path is None:
            return None

        try:
            from cepces import renewal
        except ImportError as error:
            raise RenewalConfigurationError(
                "renewal_key_file requires pyasn1 and cryptography >= 3.2: "
                f"{error}"
            ) from error

        try:
            key = renewal.load_renewal_key(path)
        except ValueError as error:
            raise RenewalConfigurationError(str(error)) from error

        if not renewal.same_public_key(key, certificate):
            self._logger.warning(
                "The renewal key %s does not belong to the certificate being "
                "renewed. Sending a new request instead.",
                path,
            )
            return None

        # On rekey, certmonger signs the CSR with a new key that cepces
        # cannot access, so the renewal attribute cannot be added to it.
        if not renewal.same_public_key(key, csr):
            self._logger.warning(
                "The request uses a new key. Sending a new request instead.",
            )
            return None

        return renewal.sign_renewal(csr, certificate, key)

    def poll(
        self, request_id: int, uri: str
    ) -> "WSTEPService.Response | None":
        """Poll the status of a previous request."""
        ces = WSTEPService(
            endpoint=uri,
            auth=self._config.auth,
            capath=self._config.cas,
            openssl_ciphers=self._config.openssl_ciphers,
        )

        response = ces.poll(request_id)

        # There should only be one response, as we only send one request.
        if response:
            # Convert to proper certificate, if possible.
            r = response[0]

            if r.token:
                pem = r.token.encode()
                cert = x509.load_pem_x509_certificate(pem, default_backend())
                r.token = cert

            return r
        return None

    def _verify_certificate_signature(
        self, cert: x509.Certificate, issuer: x509.Certificate
    ) -> bool:
        """Verify that the certificate is signed.

        :param cert: the certificate to verify
        :param issuer: the certificate's issuer certificate
        :raise InvalidSignature: if the signature cannot be verified
        :return: True on successful verification
        """
        sig_hash_alg = cert.signature_hash_algorithm
        sig_bytes = cert.signature
        sig_data = cert.tbs_certificate_bytes
        issuer_public_key = issuer.public_key()

        # signature_hash_algorithm is None for signatures without hash (e.g.
        # Ed25519), but we only support RSA and ECDSA which require a hash.
        assert sig_hash_alg is not None

        # Check the type of public key
        if isinstance(issuer_public_key, rsa.RSAPublicKey):
            issuer_public_key.verify(
                sig_bytes,
                sig_data,
                padding.PKCS1v15(),
                sig_hash_alg,
            )
        elif isinstance(issuer_public_key, ec.EllipticCurvePublicKey):
            issuer_public_key.verify(
                sig_bytes,
                sig_data,
                ec.ECDSA(sig_hash_alg),
            )
        elif isinstance(issuer_public_key, dsa.DSAPublicKey):
            issuer_public_key.verify(
                sig_bytes,
                sig_data,
                sig_hash_alg,
            )
        else:
            raise TypeError(
                f"Unsupported public key type: {type(issuer_public_key)}"
            )

        return True

    def _resolve_chain(
        self,
        data: str | bytes,
        child: x509.Certificate | None = None,
    ) -> list[x509.Certificate]:
        """Recursive method for resolving a certificate. This starts with the
        data for a certificate, and a possible child certificate that needs to
        be validated. This is a reversed approach as the process is to start
        with a issued certificate and validate it upwards, until the root
        CA is reached.

        :param data: PEM or DER encoded certificate. Accepts a PEM string,
                     PEM bytes, or raw DER bytes.
        :param child: Optional child to validate.
        :raise PartialChainError: if no AIA is found, or the complete chain
                                  cannot be retrieved. The exception contains
                                  the partial result.
        """
        result: list[x509.Certificate] = []
        extension = x509.AuthorityInformationAccess
        oid = AuthorityInformationAccessOID

        # Ensure we have bytes for the cryptography loaders.
        if isinstance(data, str):
            data_bytes = data.encode()
        else:
            data_bytes = data

        # Load the certificate.
        try:
            cert = x509.load_pem_x509_certificate(
                data_bytes,
                default_backend(),
            )
        except ValueError:
            # The cert may be DER encoded instead
            cert = x509.load_der_x509_certificate(
                data_bytes,
                default_backend(),
            )

        # If no child is present, this is the first cert and thus cannot be
        # verified yet.
        # If there is a child, verify the signature.
        if not child:
            result.append(cert)
        elif self._verify_certificate_signature(child, cert):
            result.append(cert)
        else:
            raise PartialChainError(
                "Could not verify certificate chain "
                "({} not signed by {})".format(
                    child.subject,
                    cert.subject,
                ),
                result,
            )

        # If the issuer and subject are the same, this is a root certificate.
        # break here.
        if cert.subject == cert.issuer:
            return result

        try:
            # Get all AIA extensions from the certificate.
            aias = cert.extensions.get_extension_for_class(extension)

            for aia in aias.value:
                # Ignore anything but issuers.
                if aia.access_method == oid.CA_ISSUERS:
                    uri = aia.access_location.value

                    # Try to fetch the certificate.
                    r = self._session.get(uri)
                    r.raise_for_status()

                    parent = self._resolve_chain(r.content, cert)

                    if parent:
                        result.extend(parent)
        except x509.ExtensionNotFound as e:
            raise PartialChainError("Missing AIA", result) from e
        except requests.exceptions.RequestException as e:
            raise PartialChainError(e, result) from e
        except InvalidSignature as e:
            raise PartialChainError(e, result) from e

        return result
